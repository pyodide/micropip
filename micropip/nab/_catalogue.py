"""Request-scoped source lookups, optional metadata and wheel selection."""

from __future__ import annotations

import importlib.metadata
import logging
from collections.abc import Callable, Iterator
from dataclasses import replace
from functools import cache, partial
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
from ..package_index import ProjectInfo, ProjectPage
from ..package_manager import InstalledPackages
from ..resolver import BaseResolver
from ..sources import Source, ordered_sources
from ..wheelinfo import WheelInfo

if TYPE_CHECKING:
    from .._vendored.packaging.src.packaging.ranges import VersionRange

    type Bounds = SpecifierSet | VersionRange

logger = logging.getLogger("micropip")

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


class Catalogue:
    """Keep listings and wheel metadata available when the solver backtracks."""

    def __init__(self, resolver: BaseResolver) -> None:
        self.resolver = resolver
        self.request = resolver.request
        self.sources = ordered_sources(self.request.index_urls)
        self._pages: dict[tuple[str, int], Index | None] = {}
        self._prepared: set[int] = set()
        self.python = (
            resolver.ctx.get("python_full_version")
            or resolver.ctx.get("python_version")
            or default_environment()["python_full_version"]
        )

        # Listings and wheel headers often repeat the same interpreter bound.
        self.supports_python = cache(partial(_supports_python, self.python))
        self._locked: dict[str, tuple[Version, LockedPackage] | None] = {}
        self._direct: dict[str, WheelInfo] = {}
        self._lock_wheels: dict[str, WheelInfo | None] = {}
        self.verified: dict[str, list[Requirement]] = {}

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

    async def listing(
        self, name: str, position: int, sources: list[Source]
    ) -> Index | None:
        key = (name, position)
        if key not in self._pages:
            self._pages[key] = await self._read_source(name, sources)

        return self._pages[key]

    async def _read_source(self, name: str, sources: list[Source]) -> Index | None:
        page = await self.resolver.find_project(name, sources)
        if page is None:
            return None

        return Index(page, name, self.supports_python)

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

    def select(self, index: Index, allowed: VersionRange) -> list[WheelInfo]:
        files = index.select(allowed, pre=self.request.pre)
        if files and self._prefer_runtime(files[0], allowed):
            return []

        return files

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

    async def requirements(self, package: Package, file: File) -> list[Requirement]:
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
            elif not file.requires:
                # A runtime dependency can itself have unlisted dependencies.
                self.verified[package.name] = await self.lock_requirements(
                    package.name, file, set(), pure_only=True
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
        lock = self.resolver.compat_layer.lockfile
        if lock is None:
            return []

        if name not in self._lock_wheels:
            self._lock_wheels[name] = lock.get_wheel(name)

        wheel = self._lock_wheels[name]
        if wheel is None or (
            pure_only and not any(tag.platform == "any" for tag in wheel.tags)
        ):
            return []

        if wheel.name != name or wheel.version != Version(entry.version):
            raise ValueError(
                f"{wheel.filename} does not match {name}=={entry.version} in the lock file."
            )

        return await self.read_wheel(wheel, extras)

    async def read_wheel(self, wheel: WheelInfo, extras: set[str]) -> list[Requirement]:
        # Separate sources may give the same URL different checksums.
        if id(wheel) not in self._prepared:
            logger.info("Collecting %s", wheel.name)
            if not await self.resolver.try_metadata(wheel):
                await self.resolver.download_wheel(wheel)
                wheel.validate_checksum()

            self._prepared.add(id(wheel))

        return wheel.requires(extras, environment=self.request.environment)
