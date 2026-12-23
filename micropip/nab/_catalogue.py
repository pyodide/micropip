"""Request-scoped source lookups, optional metadata and wheel selection."""

from __future__ import annotations

import asyncio
import importlib.metadata
import logging
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import replace
from functools import cache, partial
from itertools import chain, islice
from typing import TYPE_CHECKING, NamedTuple, override

from .._compat import LockedPackage
from .._utils import check_compatible, parse_wheel_filename
from .._vendored.packaging.src.packaging.markers import default_environment
from .._vendored.packaging.src.packaging.requirements import Requirement
from .._vendored.packaging.src.packaging.specifiers import (
    InvalidSpecifier,
    SpecifierSet,
)
from .._vendored.packaging.src.packaging.utils import canonicalize_name
from .._vendored.packaging.src.packaging.version import InvalidVersion, Version
from ..metadata import UnknownExtra
from ..package_index import ProjectInfo, ProjectPage
from ..package_manager import InstalledPackages
from ..resolution import Resolution
from ..sources import LockFileSource, Source, ordered_sources
from ..wheelinfo import WheelInfo
from ._resolver import NabResolver, Roots, new_resolution

if TYPE_CHECKING:
    from .._vendored.packaging.src.packaging.ranges import VersionRange

    type Bounds = SpecifierSet | VersionRange

logger = logging.getLogger("micropip")

# After a rejection, add at most three sidecars to the current request.
# Wider windows gave little additional benefit on long runs of rejected releases.
_MAX_LOOKAHEAD = 3
_UNVERSIONED = Version("0.dev0+runtime")


class Package(NamedTuple):
    """A project or extra. With a release, choose a file within that release."""

    name: str
    extra: str = ""
    release: Version | None = None

    @override
    def __str__(self) -> str:
        label = f"{self.name}[{self.extra}]" if self.extra else self.name
        return label if self.release is None else f"{label}=={self.release} wheel"


# None means the installed version already satisfies the request.
type File = WheelInfo | LockedPackage | None


def packages(req: Requirement) -> list[Package]:
    name = canonicalize_name(req.name)
    return [
        Package(name, canonicalize_name(extra)) for extra in sorted(req.extras)
    ] or [Package(name)]


def _supports_python(python: str, requires: str | None) -> bool:
    """Check the Python requirement from a project page or a wheel."""
    if requires is None:
        return True

    try:
        specifier = SpecifierSet(requires)
    except InvalidSpecifier:
        logger.debug("Ignoring file with invalid Requires-Python %r", requires)
        return False

    return specifier.contains(python, prereleases=True)


class Index:
    """Only inspect the files of releases the solver actually considers."""

    def __init__(
        self,
        page: ProjectPage,
        name: str,
        supports_python: Callable[[str | None], bool],
    ) -> None:
        if canonicalize_name(page.name) != name:
            raise ValueError(f"Expected a listing for {name}, got {page.name}.")

        self.name = name
        self.supports_python = supports_python
        self.releases = ProjectInfo.from_project_page(replace(page, name=name)).releases
        self.files: dict[Version, list[WheelInfo]] = {}
        self.attempted: set[Version] = set()
        self.preferred: WheelInfo | None = None

    def select(self, allowed: Bounds, *, pre: bool) -> list[WheelInfo]:
        return next(self.candidates(allowed, pre=pre), [])

    def _compatible_files(self, version: Version) -> list[WheelInfo]:
        # The index supplies a generator for each release. Backtracking may
        # inspect the same release again under different constraints.
        if version not in self.files:
            files = [
                wheel
                for wheel in self.releases[version]
                if parse_wheel_filename(wheel.filename)[0] == self.name
                and self.supports_python(wheel.requires_python)
            ]
            files.sort(key=lambda wheel: (wheel.yanked, wheel.best_tag_index or 0))
            self.files[version] = files
        return self.files[version]

    def candidates(self, allowed: Bounds, *, pre: bool) -> Iterator[list[WheelInfo]]:
        # An incompatible stable release cannot displace a usable pre-release.
        versions = (
            version
            for version in reversed(self.releases)
            if version in allowed and self._compatible_files(version)
        )
        yanked: list[WheelInfo] = []
        for version in allowed.filter(versions, prereleases=pre or None):
            files = self.files[version]
            if not files[0].yanked:
                yield files
            elif not yanked:
                yanked = files

        if yanked:
            yield yanked


type Lookup = WheelInfo | asyncio.Task[Index | None]


async def _preview[T](task: asyncio.Task[T]) -> T | None:
    # A later constraint may rule out the file or its parent. The full search
    # awaits the same cached task and propagates the error if it needs the file.
    try:
        return await task
    except Exception:
        return None


class Catalogue:
    """Keep listings and wheel metadata available when the solver backtracks."""

    def __init__(self, resolver: NabResolver, roots: Roots) -> None:
        self.roots = {canonicalize_name(req.name) for _, req in roots}
        self.resolver = resolver
        self.request = resolver.request
        self._pages: dict[tuple[str, int], asyncio.Task[Index | None]] = {}
        self._metadata: dict[int, asyncio.Task[bool]] = {}
        self._alternatives: dict[int, Iterable[list[WheelInfo]]] = {}
        self._misses: Counter[str] = Counter()
        self._new_misses: list[Package] = []
        self._waiting: dict[str, tuple[Index, Bounds]] = {}
        self.sources = ordered_sources(self.request.index_urls)
        self._index_groups = [
            (position, group)
            for position, group in enumerate(self.sources)
            if not isinstance(group, LockFileSource)
        ]
        self.python = (
            resolver.ctx.get("python_full_version")
            or resolver.ctx.get("python_version")
            or default_environment()["python_full_version"]
        )

        # Listings and wheel headers often repeat the same interpreter bound.
        self.supports_python = cache(partial(_supports_python, self.python))
        self._locked: dict[str, tuple[Version, LockedPackage] | None] = {}
        self._direct: dict[str, WheelInfo] = {}
        self.verified: dict[str, list[Requirement]] = {}

    async def aclose(self) -> None:
        """Cancel unused requests and collect any unobserved errors."""
        # A listing can start a metadata request. Drain them in that order.
        for tasks in (self._pages.values(), self._metadata.values()):
            pending = []
            for task in tasks:
                if task.cancel():
                    pending.append(task)
                elif not task.cancelled():
                    task.exception()

            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    def needs_lookup(self, name: str, allowed: Bounds) -> bool:
        """Return whether a missing or incompatible installation needs a lookup."""
        current = self.resolver.installed_version(name)
        return current is None or (
            self.request.reinstall and not allowed.contains(current, prereleases=True)
        )

    def lock_satisfies(self, name: str, allowed: Bounds) -> bool:
        entry = self.lock_entry(name)
        return entry is not None and allowed.contains(entry[0], prereleases=True)

    def start_lookup(
        self, name: str, allowed: Bounds, url: str | None
    ) -> Lookup | None:
        """Start the first eligible lookup while the solver ranks packages."""
        if not self.needs_lookup(name, allowed):
            return None

        if url is not None:
            wheel = self.direct_wheel(name, url)
            if self.request.deps and wheel.version in allowed:
                self.prefetch(wheel, allow_wheel=True)
            return wheel

        for position, source in enumerate(self.sources):
            if isinstance(source, LockFileSource):
                if self.lock_satisfies(name, allowed):
                    break
            else:
                return self.listing(name, position, source, allowed)

        return None

    def _independent_lookup(self, name: str, req: Requirement) -> Lookup | None:
        if req.url is None and (
            len(self._index_groups) != 1 or self.lock_satisfies(name, req.specifier)
        ):
            return None

        return self.start_lookup(name, req.specifier, req.url)

    async def _preferred_wheel(self, lookup: Lookup) -> WheelInfo | None:
        if isinstance(lookup, WheelInfo):
            return lookup

        index = await _preview(lookup)
        if index is None or (self._new_misses and not self.request.keep_going):
            return None

        wheel = index.preferred
        if wheel is None or wheel.yanked:
            return None

        if wheel.name not in self.roots:
            # Another dependency can rule out this file. Only use reads
            # already started when the listing arrived.
            metadata = self._metadata.get(id(wheel))
            if metadata is None or await _preview(metadata) is not True:
                return None

        return wheel

    async def independent_plan(self, roots: Roots) -> Resolution | None:
        """Follow disjoint dependencies before loading the solver."""
        if len(self.roots) != len(roots) or self.resolver.constrained_reqs:
            return None

        pending: list[tuple[str, Requirement, Lookup]] = []
        for text, req in roots:
            lookup = self._independent_lookup(canonicalize_name(req.name), req)
            if lookup is None:
                return None

            pending.append((text, req, lookup))

        # Append new dependencies to the queue. Repeated names need the
        # solver to combine bounds and trace all requests for that package.
        names = self.roots.copy()
        result = new_resolution(self.request)
        for text, requirement, lookup in pending:
            wheel = await self._preferred_wheel(lookup)
            if wheel is None:
                # A missing root can be reported directly. A missing dependency
                # may still have a solution with another version of its parent.
                name = canonicalize_name(requirement.name)
                if (
                    not self.request.keep_going
                    or name not in self.roots
                    or await self._can_supply(name, requirement)
                ):
                    return None

                result.failed.append(requirement)
                continue

            result.wheels.append(wheel)
            result.requested_by[wheel.name] = [text]
            if not self.request.deps:
                continue

            try:
                requirements = await self.read_wheel(wheel, requirement.extras)
            except UnknownExtra:
                # An older version may still provide the requested extra.
                return None

            if not self.supports_python(wheel.requires_python):
                return None

            for req in requirements:
                name = canonicalize_name(req.name)
                if name in names or req.url is not None:
                    return None

                child = self._independent_lookup(name, req)
                if child is None:
                    return None

                names.add(name)
                pending.append((text, req, child))

        return result

    def lock_entry(self, name: str) -> tuple[Version, LockedPackage] | None:
        """Keep the original lock version alongside its solver representation."""
        if name in self._locked:
            return self._locked[name]

        lock = self.resolver.compat_layer.lockfile
        entry = lock.get(name) if lock is not None else None
        if entry is None:
            self._locked[name] = None
            return None

        try:
            version = Version(entry.version)
        except InvalidVersion:
            # A native label such as libopenssl 1.1.1w only satisfies a bare name.
            version = _UNVERSIONED

        self._locked[name] = version, entry
        return self._locked[name]

    def allowed(self, req: Requirement) -> VersionRange:
        """Translate a specifier without comparing it to a native library label."""
        allowed = req.specifier.to_range()
        if req.specifier:
            locked = self.lock_entry(canonicalize_name(req.name))
            if locked is not None and locked[0] is _UNVERSIONED:
                allowed -= allowed.singleton(_UNVERSIONED)
        return allowed

    def listing(
        self, name: str, position: int, sources: list[Source], hint: Bounds
    ) -> asyncio.Task[Index | None]:
        """Start a project lookup once across backtracking and partial retries."""
        key = (name, position)
        if key not in self._pages:
            self._pages[key] = asyncio.create_task(
                self._read_source(name, sources, hint)
            )
        elif name in self._waiting:
            index, earlier = self._waiting[name]
            if not index.attempted and earlier != hint:
                del self._waiting[name]
                self.select(index, hint, preview=True)

        return self._pages[key]

    def unlisted(self, name: str) -> bool:
        """Exclude a name only when every index group has missed it."""
        return (
            self._misses.get(name) == len(self._index_groups)
            and self.lock_entry(name) is None
            and self.resolver.installed_version(name) is None
        )

    def take_missing(self) -> list[Package] | None:
        """Tell the solver which cached priorities may have changed during a wait."""
        if not self._new_misses:
            return None

        missing = self._new_misses
        self._new_misses = []
        return missing

    def direct_urls(self, roots: Roots) -> Iterator[tuple[str, str]]:
        constraints = self.resolver.constrained_reqs.values()
        for req in chain(constraints, (req for _, req in roots)):
            if req.url is not None:
                yield canonicalize_name(req.name), req.url

    async def unavailable_roots(self, roots: Roots) -> set[str]:
        """Exclude only requests whose sources have all ruled them out."""
        # One direct URL can also satisfy a second request for the same project.
        direct = {name for name, _ in self.direct_urls(roots)}
        unavailable = set()
        for text, req in roots:
            name = canonicalize_name(req.name)
            if name not in direct and not await self._can_supply(name, req):
                unavailable.add(text)

        return unavailable

    async def _can_supply(self, name: str, req: Requirement) -> bool:
        installed = self.resolver.installed_version(name)
        if installed is not None:
            if req.specifier.contains(installed, prereleases=True):
                return True
            if not self.request.reinstall:
                return False

        if self.lock_satisfies(name, req.specifier):
            return True

        # Check each root's own bound. A failed search may have combined
        # several bounds, or stopped before reaching another source.
        for position, _ in self._index_groups:
            page = self._pages.get((name, position))
            if page is None:
                return True

            index = await page
            if index is not None and index.select(req.specifier, pre=self.request.pre):
                return True

        return False

    async def _read_source(
        self, name: str, sources: list[Source], hint: Bounds
    ) -> Index | None:
        page = await self.resolver.find_project(name, sources)
        if page is None:
            self._misses[name] += 1
            if self.unlisted(name):
                self._new_misses.append(Package(name))
            return None

        index = Index(page, name, self.supports_python)
        files = self.select(index, hint, preview=True)
        if files:
            index.preferred = files[0]

        return index

    def _prefer_runtime(self, wheel: WheelInfo, allowed: Bounds) -> bool:
        """Check last-resort index choices against the known runtime version."""
        if not wheel.yanked and (self.request.pre or not wheel.version.is_prerelease):
            return False

        entry = self.lock_entry(wheel.name)
        if entry is None:
            return False

        version, _ = entry
        if wheel.yanked:
            return version in allowed

        # The wheel passed this filter on the index alone. A compatible stable
        # release filters it out only when pre-releases were a fallback.
        return next(allowed.filter((wheel.version, version))) != wheel.version

    def select(
        self, index: Index, allowed: Bounds, *, preview: bool = False
    ) -> list[WheelInfo]:
        candidates = index.candidates(allowed, pre=self.request.pre)
        files = next(candidates, None)
        if files is None or self._prefer_runtime(files[0], allowed):
            return []

        wheel = files[0]
        if not self.request.deps:
            return files

        if preview:
            # A parent may still narrow the range. Start a full wheel only if
            # there is no other compatible file, release or runtime package.
            sole_source = (
                len(self._index_groups) == 1
                and len(files) == 1
                and not self.lock_satisfies(index.name, allowed)
                and self.needs_lookup(index.name, allowed)
            )
            if sole_source and len(index.releases) > 1:
                self._waiting[index.name] = index, allowed

            if sole_source or wheel.pep658_metadata_available():
                self.prefetch(wheel, allow_wheel=sole_source, alternatives=candidates)
        else:
            index.attempted.add(wheel.version)
            ahead = min(len(index.attempted) - 1, _MAX_LOOKAHEAD)
            for other in islice(candidates, ahead):
                if not other[0].yanked and other[0].pep658_metadata_available():
                    self.prefetch(other[0], allow_wheel=False)

        return files

    def prefetch(
        self,
        wheel: WheelInfo,
        *,
        allow_wheel: bool,
        alternatives: Iterable[list[WheelInfo]] = (),
    ) -> asyncio.Task[bool]:
        """Fetch separate metadata and defer any full download until necessary."""
        # The catalogue retains each wheel until cleanup. Two sources may
        # return the same URL with different checksums.
        key = id(wheel)
        task = self._metadata.get(key)
        if task is None:
            task = asyncio.create_task(self._fetch_metadata(wheel))
            self._metadata[key] = task

        if not allow_wheel:
            return task

        # A parent can narrow the range before or after a failed metadata read.
        if not task.done():
            self._alternatives[key] = alternatives
        elif not task.cancelled() and task.exception() is None:
            if not task.result() and not any(alternatives):
                task = asyncio.create_task(self._download(wheel))
                self._metadata[key] = task

        return task

    async def _fetch_metadata(self, wheel: WheelInfo) -> bool:
        found = await self.resolver.try_metadata(wheel)
        alternatives = self._alternatives.pop(id(wheel), None)
        if found:
            return True

        # Scanning the rest of the listing can cost more than a metadata read.
        if alternatives is None or any(alternatives):
            return False

        return await self._download(wheel)

    async def _download(self, wheel: WheelInfo) -> bool:
        await self.resolver.download_wheel(wheel)
        wheel.validate_checksum()
        return True

    def direct_wheel(self, name: str, url: str) -> WheelInfo:
        """Check a requested wheel against the project and running interpreter."""
        if url not in self._direct:
            wheel = WheelInfo.from_url(url)
            check_compatible(wheel.filename)
            self._direct[url] = wheel

        wheel = self._direct[url]
        if wheel.name != name:
            raise ValueError(f"Expected a wheel for {name}, got {wheel.filename}.")

        return wheel

    async def requirements(
        self, package: Package, file: File, overrides: set[str]
    ) -> list[Requirement]:
        """Read the dependencies active for a single base or extra decision."""
        extras = {package.extra} if package.extra else set()
        if isinstance(file, WheelInfo):
            return await self.read_wheel(file, extras)

        if file is None:
            # An explicit version snapshot carries no installed metadata.
            installed = self.request.installed
            if not package.extra or (
                installed is not None and not isinstance(installed, InstalledPackages)
            ):
                return []

            declared = importlib.metadata.requires(package.name) or []
        else:
            declared = file.requires

        context = {**self.resolver.ctx, "extra": package.extra}
        requirements = [Requirement(text) for text in declared]
        active = [
            req
            for req in requirements
            if not req.marker or req.marker.evaluate(context)
        ]

        if isinstance(file, LockedPackage):
            if package.extra:
                active.extend(await self.lock_requirements(package.name, file, extras))
            elif package.name in self.verified:
                active.extend(self.verified[package.name])
            elif not file.requires or (
                overrides
                and any(canonicalize_name(req.name) in overrides for req in active)
            ):
                # An explicit override can rule out the parent before the
                # solver needs to inspect any of its other dependencies.
                self.verified[package.name] = await self.lock_requirements(
                    package.name, file, set(), pure_only=not file.requires
                )
                active.extend(self.verified[package.name])

        return active

    async def lock_requirements(
        self,
        name: str,
        entry: LockedPackage,
        extras: set[str],
        *,
        pure_only: bool = False,
    ) -> list[Requirement]:
        """Use the runtime wheel, since Pyodide can patch release metadata."""
        wheel = self.resolver.lock_wheel(name, entry)
        if wheel is None or (pure_only and not wheel.platform_independent):
            return []

        if wheel.has_metadata and not wheel.downloaded:
            return wheel.requires(extras, environment=self.request.environment)

        return await self.read_wheel(wheel, extras)

    async def read_wheel(self, wheel: WheelInfo, extras: set[str]) -> list[Requirement]:
        logger.info("Collecting %s", wheel.name)
        await self.prefetch(wheel, allow_wheel=True)
        return wheel.requires(extras, environment=self.request.environment)
