"""Request-scoped source lookups, optional metadata and wheel selection."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Coroutine, Iterable, Iterator
from functools import cache, partial
from itertools import chain, islice
from typing import TYPE_CHECKING, Any

from .._vendored.packaging.src.packaging.markers import default_environment
from .._vendored.packaging.src.packaging.requirements import Requirement
from .._vendored.packaging.src.packaging.specifiers import (
    InvalidSpecifier,
    SpecifierSet,
)
from .._vendored.packaging.src.packaging.utils import canonicalize_name
from .._vendored.packaging.src.packaging.version import Version
from ..package_index import WheelCandidates
from ..sources import LockFileSource, Source
from ..wheelinfo import WheelInfo
from ._resolver import LockedCandidate, NabResolver, Roots

if TYPE_CHECKING:
    from .._vendored.packaging.src.packaging.ranges import VersionRange

    type Bounds = SpecifierSet | VersionRange

logger = logging.getLogger("micropip")

# After a rejection, add at most three sidecars to the current request.
# Wider windows gave little additional benefit on long runs of rejected releases.
_MAX_LOOKAHEAD = 3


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


def _observe_read(task: asyncio.Future[bool]) -> None:
    if not task.cancelled():
        task.exception()


def _start_read(read: Coroutine[Any, Any, bool]) -> asyncio.Task[bool]:
    # Pyodide reports a background error as soon as a task finishes
    # without a listener. Awaiting a needed read still raises the error.
    task = asyncio.create_task(read)
    task.add_done_callback(_observe_read)
    return task


class Listing:
    """One project in a source group, shared across all search attempts."""

    def __init__(
        self, catalogue: Catalogue, name: str, sources: list[Source], allowed: Bounds
    ) -> None:
        self.name = name
        self.supports_python = catalogue.supports_python
        self._pre = catalogue.request.pre
        self.wheels: WheelCandidates
        self.files: dict[Version, list[WheelInfo]] = {}
        self.attempted: set[Version] = set()

        self.allowed = allowed
        self.preferred: list[WheelInfo] = []
        self._waiting = False
        self.found = _start_read(self._read(catalogue, sources))

    async def _read(self, catalogue: Catalogue, sources: list[Source]) -> bool:
        page = await catalogue.resolver.find_project(self.name, sources)
        if page is None:
            catalogue.note_miss(self.name)
            return False

        self.wheels = WheelCandidates(self.name, page, catalogue.parse_version)
        self._preview(catalogue)
        return True

    def update(self, catalogue: Catalogue, allowed: Bounds) -> None:
        # Another parent can narrow the choice before the page arrives,
        # or turn a previously optional wheel download into a necessary one.
        if not self.found.done():
            self.allowed = allowed
        elif self._waiting and not self.attempted and self.allowed != allowed:
            self.allowed = allowed
            self._preview(catalogue)

    def _preview(self, catalogue: Catalogue) -> None:
        self._waiting = False
        self.preferred, others = catalogue.candidates(self, self.allowed)
        if not self.preferred or not catalogue.request.deps:
            return

        wheel = self.preferred[0]

        # A full download can start only if there is no other eligible
        # file, release, installed version or runtime package.
        sole_source = (
            len(catalogue.index_groups) == 1
            and len(self.preferred) == 1
            and not catalogue.lock_satisfies(self.name, self.allowed)
            and catalogue.needs_lookup(self.name, self.allowed)
        )
        self._waiting = sole_source and len(self.wheels.releases) > 1

        if sole_source or wheel.pep658_metadata_available():
            catalogue.prefetch(wheel, allow_wheel=sole_source, alternatives=others)

    def has_match(self, allowed: Bounds) -> bool:
        return next(self.candidates(allowed), None) is not None

    def _compatible_files(self, version: Version) -> list[WheelInfo]:
        if version not in self.files:
            files = [
                wheel
                for wheel in self.wheels.compatible_wheels(version)
                if self.supports_python(wheel.requires_python)
            ]
            files.sort(key=lambda wheel: (wheel.yanked, wheel.best_tag_index or 0))
            self.files[version] = files
        return self.files[version]

    def candidates(self, allowed: Bounds) -> Iterator[list[WheelInfo]]:
        # An incompatible stable release cannot displace a usable pre-release.
        matching = allowed.filter(self.wheels.versions, prereleases=True)
        versions = (version for version in matching if self._compatible_files(version))
        yanked: list[WheelInfo] = []
        for version in allowed.filter(versions, prereleases=self._pre or None):
            files = self.files[version]
            if not files[0].yanked:
                yield files
            elif not yanked:
                yanked = files

        if yanked:
            yield yanked


type Lookup = WheelInfo | Listing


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
        self._pages: dict[tuple[str, int], Listing] = {}
        self._metadata: dict[int, asyncio.Task[bool]] = {}
        self._alternatives: dict[int, Iterable[list[WheelInfo]]] = {}
        self._misses: Counter[str] = Counter()
        self._new_misses: list[str] = []
        self.sources = resolver.sources
        self.index_groups = [
            position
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
        self.parse_version = cache(Version)

    async def aclose(self) -> None:
        """Cancel unfinished requests and wait for their cleanup."""
        # A listing can start a metadata request. Drain them in that order.
        listings = (page.found for page in self._pages.values())
        for tasks in (listings, self._metadata.values()):
            pending = [task for task in tasks if task.cancel()]

            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    def needs_lookup(self, name: str, allowed: Bounds) -> bool:
        """Return whether a missing or incompatible installation needs a lookup."""
        current = self.resolver.installed_version(name)
        return current is None or (
            self.request.reinstall and not allowed.contains(current, prereleases=True)
        )

    def lock_satisfies(self, name: str, allowed: Bounds) -> bool:
        entry = self.resolver.locked(name)
        if entry is None:
            return False
        if isinstance(allowed, SpecifierSet):
            return entry.satisfies(allowed)

        return entry.version in allowed

    def start_lookup(
        self, name: str, allowed: Bounds, url: str | None
    ) -> Lookup | None:
        """Start the first eligible lookup while the solver ranks packages."""
        if not self.needs_lookup(name, allowed):
            return None

        if url is not None:
            wheel = self.resolver.direct_wheel(url, name)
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

    async def preferred_wheel(self, lookup: Lookup) -> WheelInfo | None:
        if isinstance(lookup, WheelInfo):
            return lookup

        if await _preview(lookup.found) is not True or (
            self._new_misses and not self.request.keep_going
        ):
            return None

        if not lookup.preferred or lookup.preferred[0].yanked:
            return None

        wheel = lookup.preferred[0]
        if wheel.name not in self.roots:
            # Another dependency can rule out this file. Only use reads
            # already started when the listing arrived.
            metadata = self._metadata.get(id(wheel))
            if metadata is None or await _preview(metadata) is not True:
                return None

        return wheel

    def listing(
        self, name: str, position: int, sources: list[Source], hint: Bounds
    ) -> Listing:
        """Share one project lookup across backtracking and partial retries."""
        key = (name, position)
        page = self._pages.get(key)
        if page is None:
            self._pages[key] = page = Listing(self, name, sources, hint)
        else:
            page.update(self, hint)
        return page

    def note_miss(self, name: str) -> None:
        self._misses[name] += 1
        if self.unlisted(name):
            self._new_misses.append(name)

    def unlisted(self, name: str) -> bool:
        """Exclude a name only when every index group has missed it."""
        return (
            self._misses.get(name) == len(self.index_groups)
            and self.resolver.locked(name) is None
            and self.resolver.installed_version(name) is None
        )

    def take_missing(self) -> list[str] | None:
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
            if name not in direct and not await self.can_supply(name, req):
                unavailable.add(text)

        return unavailable

    async def can_supply(self, name: str, req: Requirement) -> bool:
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
        for position in self.index_groups:
            page = self._pages.get((name, position))
            if page is None:
                return True

            if await page.found and page.has_match(req.specifier):
                return True

        return False

    def _prefer_runtime(self, wheel: WheelInfo, allowed: Bounds) -> bool:
        """Check last-resort index choices against the known runtime version."""
        if not wheel.yanked and (self.request.pre or not wheel.version.is_prerelease):
            return False

        entry = self.resolver.locked(wheel.name)
        if entry is None:
            return False

        version = entry.version
        if wheel.yanked:
            return version in allowed

        # The wheel passed this filter on the index alone. A compatible stable
        # release filters it out only when pre-releases were a fallback.
        return next(allowed.filter((wheel.version, version))) != wheel.version

    def candidates(
        self, index: Listing, allowed: Bounds
    ) -> tuple[list[WheelInfo], Iterator[list[WheelInfo]]]:
        """Return the preferred release and the remaining releases in order."""
        others = index.candidates(allowed)
        files = next(others, None)
        if files is None or self._prefer_runtime(files[0], allowed):
            return [], others

        return files, others

    def select(self, index: Listing, allowed: Bounds) -> list[WheelInfo]:
        # The listing and source order are fixed for this request. A retry
        # with unchanged bounds can reuse the release and its file order.
        others: Iterable[list[WheelInfo]] = ()
        if index.allowed != allowed:
            index.preferred, others = self.candidates(index, allowed)
            index.allowed = allowed

        files = index.preferred
        if files and self.request.deps:
            index.attempted.add(files[0].version)
            # Finish the current group of metadata reads before starting
            # another. The last file in the group might satisfy the request.
            if id(files[0]) in self._metadata:
                return files

            ahead = min(len(index.attempted) - 1, _MAX_LOOKAHEAD)
            for other in islice(others, ahead):
                if not other[0].yanked and other[0].pep658_metadata_available():
                    self.prefetch(other[0], allow_wheel=False)

        return files

    def start_retry(self, wheel: WheelInfo, indexes: list[Listing]) -> bool:
        """Start a fresh sidecar once the lookahead window reaches its limit."""
        if (
            not indexes
            or len(indexes[-1].attempted) <= _MAX_LOOKAHEAD
            or id(wheel) in self._metadata
            or not wheel.pep658_metadata_available()
        ):
            return False

        self.prefetch(wheel, allow_wheel=False)
        return True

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
            task = _start_read(self._fetch_metadata(wheel))
            self._metadata[key] = task

        if not allow_wheel:
            return task

        # A parent can narrow the range before or after a failed metadata read.
        if not task.done():
            self._alternatives[key] = alternatives
        elif not task.cancelled() and task.exception() is None:
            if not task.result() and not any(alternatives):
                task = _start_read(self._download(wheel))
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

    async def lock_requirements(
        self, candidate: LockedCandidate, extra: str = ""
    ) -> list[Requirement]:
        metadata = self.resolver.lock_metadata(candidate, extra)
        if isinstance(metadata, WheelInfo):
            return await self.read_wheel(metadata, {extra} if extra else set())

        return metadata

    async def read_wheel(self, wheel: WheelInfo, extras: set[str]) -> list[Requirement]:
        logger.info("Collecting %s", wheel.name)
        await self.prefetch(wheel, allow_wheel=True)
        return wheel.requires(extras, environment=self.request.environment)
