"""Translate micropip candidates and their dependencies into solver decisions."""

from collections import defaultdict
from collections.abc import Mapping, Sequence

from .._compat import LockedPackage
from .._vendored.nab_resolver.errors import ResolutionError
from .._vendored.nab_resolver.resolver import BaseProvider, Solution
from .._vendored.nab_resolver.types import RangeProtocol
from .._vendored.packaging.src.packaging.ranges import VersionRange
from .._vendored.packaging.src.packaging.specifiers import (
    InvalidSpecifier,
    SpecifierSet,
)
from .._vendored.packaging.src.packaging.utils import canonicalize_name
from .._vendored.packaging.src.packaging.version import Version
from ..metadata import UnknownExtra
from ..sources import LockFileSource
from ..wheelinfo import WheelInfo
from ._catalogue import Catalogue, File, Index, Package, packages
from ._resolver import Roots


def _versions(allowed: RangeProtocol[Version]) -> VersionRange:
    if not isinstance(allowed, VersionRange):
        raise TypeError("Expected a packaging version range.")

    return allowed


class Provider(BaseProvider[Package, Version]):
    """Supply stable dependency mappings for one search, including backjumps."""

    def __init__(self, catalogue: Catalogue, roots: Roots) -> None:
        self.catalogue = catalogue
        self.request = catalogue.request
        self.urls: dict[str, str] = {}
        self.files: dict[tuple[str, Version], Sequence[File]] = {}
        self.dependencies: dict[
            tuple[Package, Version], dict[Package, VersionRange]
        ] = {}
        self.blocked: dict[str, str] = {}
        self.choice: Version | None = None
        self.missing: set[str] = set()
        self.not_found: set[str] = set()
        self.available: dict[str, set[Version]] = defaultdict(set)
        self.indexes: dict[str, list[Index]] = defaultdict(list)

        # This diagnostic key cannot collide with a project name.
        self._interpreter = Package(f"Python (target {catalogue.python})")
        constraints = catalogue.resolver.constrained_reqs
        self.constraints = {
            Package(name): catalogue.allowed(req)
            for name, req in constraints.items()
            if req.specifier
        }

        for name, url in catalogue.direct_urls(roots):
            if self.urls.setdefault(name, url) != url:
                raise ResolutionError(f"Conflicting wheel URLs for {name}.")

        self.overrides: set[str] = set()
        for _, req in roots:
            if not req.specifier:
                continue

            name = canonicalize_name(req.name)
            entry = catalogue.lock_entry(name)
            if entry and not req.specifier.contains(entry[0], prereleases=True):
                self.overrides.add(name)

    def format_range(self, allowed: RangeProtocol[Version]) -> str:
        specifiers = _versions(allowed).to_specifier_set()
        if specifiers is not None:
            return str(specifiers) or "any version"

        # Exact solver decisions exclude local variants, unlike a public == pin.
        for _, version in self.files:
            exact = VersionRange.singleton(version)
            if allowed == exact:
                return f"version {version}"
            if allowed == ~exact:
                return f"except version {version}"
        return "in the remaining version range"

    def _bounds(self, name: str, allowed: RangeProtocol[Version]) -> VersionRange:
        bounds = _versions(allowed)
        constraint = self.constraints.get(Package(name)) if self.constraints else None
        return bounds if constraint is None else bounds & constraint

    async def prepare(
        self, package: Package, allowed: RangeProtocol[Version]
    ) -> list[Package] | None:
        if package == self._interpreter:
            # Only incompatible files add a requirement on the fixed interpreter.
            self.choice = None
            return None

        if package.release is None:
            bounds = (
                self._bounds(package.name, allowed)
                if package.extra
                else _versions(allowed)
            )
            version = await self._select(package.name, bounds)
        else:
            files = self.files[package.name, package.release]
            indices = (Version(str(i)) for i in range(len(files)))
            version = next((v for v in indices if v in allowed), None)

        # The solver calls choose_version with these same inputs after the wait.
        self.choice = version
        if version is not None and (package, version) not in self.dependencies:
            self.dependencies[package, version] = await self._dependencies(
                package, version
            )

        return self.catalogue.take_missing()

    async def _select(self, name: str, allowed: VersionRange) -> Version | None:
        direct = (
            self.catalogue.direct_wheel(name, self.urls[name])
            if name in self.urls
            else None
        )
        if direct is not None:
            allowed &= VersionRange.singleton(direct.version)

        installed = self.catalogue.resolver.installed_version(name)
        if installed is not None:
            current = Version(installed)
            if direct is None or direct.version == current:
                self.available[name].add(current)
            if current in allowed:
                self.files[name, current] = [None]
                return current
            if not self.request.reinstall:
                self.blocked[name] = installed
                return None

        if direct is not None:
            self.available[name].add(direct.version)
            if direct.version in allowed:
                self.files[name, direct.version] = [direct]
                return direct.version

            return None

        return await self._select_from_sources(name, allowed)

    async def _select_from_sources(
        self, name: str, allowed: VersionRange
    ) -> Version | None:
        self.indexes[name].clear()
        for position, source in enumerate(self.catalogue.sources):
            if isinstance(source, LockFileSource):
                entry = self.catalogue.lock_entry(name)
                if entry is not None:
                    version, locked = entry
                    self.available[name].add(version)
                    if version in allowed:
                        self.files.setdefault((name, version), [locked])
                        return version
                continue

            index = await self.catalogue.listing(name, position, source, allowed)
            if index is None:
                continue

            self.indexes[name].append(index)
            choices = self.catalogue.select(index, allowed)
            if choices:
                version = choices[0].version
                self.files.setdefault((name, version), choices)
                return version

        if not self.indexes[name] and not self.available[name]:
            self.not_found.add(name)

        if self.request.keep_going and not self.has_satisfying_version(
            Package(name), VersionRange.full()
        ):
            self.missing.add(name)

        return None

    async def _dependencies(
        self, package: Package, version: Version
    ) -> dict[Package, VersionRange]:
        name = package.name
        result: dict[Package, VersionRange] = {}
        if package.extra:
            result[Package(name, release=package.release)] = VersionRange.singleton(
                version
            )

        files = self.files[name, package.release or version]
        if package.release is None and len(files) > 1:
            # Equal releases can have different dependencies. Bind each extra
            # to the same file index as the base package.
            result[Package(name, package.extra, version)] = VersionRange.full()
            return result

        file = files[0 if package.release is None else version.release[0]]
        if not self.request.deps:
            return result

        try:
            requirements = await self.catalogue.requirements(
                package, file, self.overrides
            )
        except UnknownExtra:
            # An older wheel may still provide the requested extra.
            return {package: VersionRange.empty()}

        # A project page can omit Requires-Python. Keep the declared bound
        # in the proof and avoid fetching dependencies of an incompatible file.
        if isinstance(file, WheelInfo):
            required = file.requires_python
            if required is not None and not self.catalogue.supports_python(required):
                try:
                    specifier = SpecifierSet(required)
                except InvalidSpecifier:
                    return {package: VersionRange.empty()}

                return {self._interpreter: specifier.to_range()}

        for req in requirements:
            if (
                req.url is not None
                and self.urls.get(canonicalize_name(req.name)) != req.url
            ):
                raise ValueError(
                    f"Declare the direct dependency {req} explicitly in your requirements."
                )

            allowed = self.catalogue.allowed(req)
            for child in packages(req):
                previous = result.get(child)
                result[child] = allowed if previous is None else previous & allowed

        return result

    async def refine_locks(self, solution: Solution[Package, Version]) -> bool:
        """Check the bounds omitted by a runtime lock when a dependency changes."""
        changed = False
        for parent, child in solution.edges:
            if (
                parent.release is not None
                or parent.extra
                or parent.name in self.catalogue.verified
            ):
                continue

            file = self.files[parent.name, solution.pins[parent]][0]
            if not isinstance(file, LockedPackage):
                continue

            entry = self.catalogue.lock_entry(child.name)
            if entry is None or solution.pins[child] == entry[0]:
                continue

            # A bare lock dependency is not a pin. The installer loads wheels
            # first, so an explicit override can satisfy the runtime package.
            required = await self.catalogue.lock_requirements(parent.name, file, set())
            self.catalogue.verified[parent.name] = required
            changed |= bool(required)

        return changed

    def choose_version(
        self, package: Package, version_range: RangeProtocol[Version]
    ) -> Version | None:
        return self.choice

    def has_satisfying_version(
        self, package: Package, version_range: RangeProtocol[Version]
    ) -> bool:
        # After a miss the solver checks whether a user constraint was decisive.
        if any(version in version_range for version in self.available[package.name]):
            return True

        return any(
            index.select(_versions(version_range), pre=self.request.pre)
            for index in self.indexes[package.name]
        )

    def get_dependencies(
        self, package: Package, version: Version
    ) -> Mapping[Package, VersionRange]:
        return self.dependencies[package, version]

    def prioritize(
        self,
        package: Package,
        version_range: RangeProtocol[Version],
        conflict_counts: Mapping[Package, int],
        culprit_counts: Mapping[Package, int] | None = None,
    ) -> int:
        if package.release is not None or package == self._interpreter:
            return 0

        # Prefer confirmed misses, but never order usable files by arrival time.
        name = package.name
        if self.catalogue.unlisted(name):
            return 0

        self.catalogue.start_lookup(
            name, self._bounds(name, version_range), self.urls.get(name)
        )
        return 1

    def widen_decision(self, package: Package, version: Version) -> None:
        return None
