"""Translate micropip candidates and their dependencies into solver decisions."""

import asyncio
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import NamedTuple, override

from .._vendored.nab_resolver.errors import ResolutionError
from .._vendored.nab_resolver.resolver import BaseProvider, Reschedule, Solution
from .._vendored.nab_resolver.types import (
    Incompatibility,
    IncompatibilityCause,
    RangeProtocol,
    RootRequirement,
    Term,
)
from .._vendored.packaging.src.packaging.ranges import VersionRange
from .._vendored.packaging.src.packaging.requirements import Requirement
from .._vendored.packaging.src.packaging.specifiers import (
    InvalidSpecifier,
    SpecifierSet,
)
from .._vendored.packaging.src.packaging.utils import canonicalize_name
from .._vendored.packaging.src.packaging.version import Version
from ..metadata import UnknownExtra
from ..sources import LockFileSource
from ..wheelinfo import WheelInfo
from ._catalogue import Catalogue, Listing
from ._resolver import LockedCandidate, Roots

_ANY_VERSION = VersionRange.full()


class Package(NamedTuple):
    """A project, an extra or a requirement on a particular build.

    A release key selects one of its files. A runtime key allows only
    the runtime build at that version, leaving other releases available.
    """

    name: str
    extra: str = ""
    release: Version | None = None
    runtime: LockedCandidate | None = None

    @override
    def __str__(self) -> str:
        if self.runtime is not None:
            return f"{self.name} (runtime build)"

        label = f"{self.name}[{self.extra}]" if self.extra else self.name
        return label if self.release is None else f"{label}=={self.release} wheel"


# None means the installed version already satisfies the request.
type File = WheelInfo | LockedCandidate | None


def _packages(req: Requirement) -> list[Package]:
    name = canonicalize_name(req.name)
    if not req.extras:
        return [Package(name)]

    extras = {canonicalize_name(extra) for extra in req.extras}
    keys = [Package(name, extra) for extra in sorted(extras)]
    # A restriction on an extra also narrows the base before either is chosen.
    if req.specifier:
        keys.append(Package(name))
    return keys


type Dependencies = dict[Package, VersionRange]


def _versions(allowed: RangeProtocol[Version]) -> VersionRange:
    if not isinstance(allowed, VersionRange):
        raise TypeError("Expected a packaging version range.")

    return allowed


class Provider(BaseProvider[Package, Version]):
    """Supply stable dependency mappings for one search, including backjumps."""

    def __init__(
        self,
        catalogue: Catalogue,
        roots: Roots,
        checked: dict[LockedCandidate, Dependencies],
    ) -> None:
        self.checked = checked
        self.catalogue = catalogue
        self.deferred: set[Package] = set()
        self._ranges: Mapping[Package, RangeProtocol[Version]] = {}
        self._pending: list[Incompatibility[Package, Version]] = []
        self._reading: dict[Package, asyncio.Task[bool]] = {}
        self._retry_order: dict[Package, int] = {}
        self.request = catalogue.request
        self.urls: dict[str, str] = {}
        self._files: dict[tuple[str, Version], Sequence[File]] = {}
        self.dependencies: dict[tuple[Package, Version], Dependencies] = {}
        self.blocked: dict[str, str] = {}
        self.choice: Version | None = None
        self.missing: set[str] = set()
        self.not_found: set[str] = set()
        self.available: dict[str, set[Version]] = defaultdict(set)
        self.indexes: dict[str, list[Listing]] = defaultdict(list)

        # This diagnostic key cannot collide with a project name.
        self._interpreter = Package(f"Python (target {catalogue.python})")
        constraints = catalogue.resolver.constrained_reqs
        self.overrides: set[str] = set()
        self.constraints = {
            Package(name): self._allowed(req, explicit=True)
            for name, req in constraints.items()
            if req.specifier
        }

        for name, url in catalogue.direct_urls(roots):
            if self.urls.setdefault(name, url) != url:
                raise ResolutionError(f"Conflicting wheel URLs for {name}.")

        # Keep the caller's labels through backtracking and partial retries.
        self.origins: dict[str, list[Package]] = {}
        self.requirements: list[RootRequirement[Package, Version]] = []
        for text, req in roots:
            identifiers = _packages(req)
            self.origins[text] = identifiers
            allowed = self._allowed(req, explicit=True)
            for package in identifiers:
                self.requirements.append(RootRequirement(package, allowed, text))

        # Nab breaks ties between roots in the caller's order.
        self._order = {root.package: 0 for root in self.requirements}

    def _allowed(self, req: Requirement, *, explicit: bool = False) -> VersionRange:
        """Translate a requirement and record forced replacements from the caller."""
        if not req.specifier:
            return _ANY_VERSION

        allowed = req.specifier.to_range()
        entry = self.catalogue.resolver.locked(canonicalize_name(req.name))
        if entry is None:
            return allowed

        if explicit and not entry.satisfies(req.specifier):
            self.overrides.add(entry.name)

        # A native library label can satisfy only a bare name.
        if entry.unversioned:
            allowed -= VersionRange.singleton(entry.version)

        return allowed

    def selected_file(
        self, package: Package, solution: Solution[Package, Version]
    ) -> File:
        """Translate a version and, if needed, its file decision back to a wheel."""
        version = package.release or solution.pins[package]
        files = self._files[package.name, version]
        if len(files) == 1:
            return files[0]

        index = solution.pins[Package(package.name, release=version)]
        return files[index.release[0]]

    def format_range(self, allowed: RangeProtocol[Version]) -> str:
        specifiers = _versions(allowed).to_specifier_set()
        if specifiers is not None:
            return str(specifiers) or "any version"

        # Exact solver decisions exclude local variants, unlike a public == pin.
        for _, version in self._files:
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

    def receive_decision_scan_hint(
        self,
        positive_ranges: Mapping[Package, RangeProtocol[Version]],
        decisions: Mapping[Package, Version],
    ) -> None:
        self._ranges = positive_ranges

    def consume_pending_clauses(self) -> list[Incompatibility[Package, Version]]:
        clauses, self._pending = self._pending, []
        return clauses

    async def prepare(
        self, package: Package, allowed: RangeProtocol[Version]
    ) -> list[Package] | Reschedule[Package] | None:
        try:
            ready = await self._prepare(package, allowed)
        except (OSError, RuntimeError, ValueError):
            if self._order[package] == 0 or package in self.deferred:
                raise

            # Another choice may rule out the parent. A read error cannot
            # rule out a version, so surface it if the dependency survives.
            self.deferred.add(package)
            ready = False

        missing = self.catalogue.take_missing()
        changed = [Package(name) for name in missing] if missing is not None else None
        return changed if ready else Reschedule(changed or ())

    async def _prepare(self, package: Package, allowed: RangeProtocol[Version]) -> bool:
        """Return whether the solver can commit to this choice now."""
        self._retry_order.pop(package, None)
        if package == self._interpreter:
            # Only incompatible files add a requirement on the fixed interpreter.
            self.choice = None
            return True

        if package.extra or package.runtime is not None:
            base = Package(package.name, release=package.release)
            limit = self._ranges.get(base)
            if limit is not None and not allowed.is_subset(limit):
                # A backjump can widen the base again. Exclude these versions
                # only while this bound on the base holds.
                self._pending.append(
                    Incompatibility(
                        [Term(package, ~limit), Term(base, limit)],
                        cause=IncompatibilityCause.DEPENDENCY,
                    )
                )
                self.choice = None
                return True

            if limit is not None:
                # A base requirement can also opt in to pre-releases.
                allowed &= limit

        if package.release is None:
            bounds = (
                self._bounds(package.name, allowed)
                if package.extra or package.runtime is not None
                else _versions(allowed)
            )
            version = await self._select(package.name, bounds)
        else:
            files = self._files[package.name, package.release]
            indices = (Version(str(i)) for i in range(len(files)))
            version = next((v for v in indices if v in allowed), None)

        # The solver calls choose_version with these same inputs after the wait.
        self.choice = version
        if version is not None and (package, version) not in self.dependencies:
            requirements = await self._dependencies(package, version)
            if requirements is None:
                return False

            self.dependencies[package, version] = requirements

            # Process earlier siblings while their children's metadata
            # downloads. Newly discovered children share a rank.
            rank = len(self._order)
            for child in requirements:
                self._order.setdefault(child, rank)

        self._reading.pop(package, None)
        return True

    async def _select(self, name: str, allowed: VersionRange) -> Version | None:
        direct = (
            self.catalogue.resolver.direct_wheel(self.urls[name], name)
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
                self._files[name, current] = [
                    self.catalogue.resolver.installed_lock(name)
                ]
                return current
            if not self.request.reinstall:
                self.blocked[name] = installed
                return None

        if direct is not None:
            self.available[name].add(direct.version)
            if direct.version in allowed:
                self._files[name, direct.version] = [direct]
                return direct.version

            return None

        return await self._select_from_sources(name, allowed)

    async def _select_from_sources(
        self, name: str, allowed: VersionRange
    ) -> Version | None:
        self.indexes[name].clear()
        for position, source in enumerate(self.catalogue.sources):
            if isinstance(source, LockFileSource):
                entry = self.catalogue.resolver.locked(name)
                if entry is not None:
                    self.available[name].add(entry.version)
                    if entry.version in allowed:
                        self._files.setdefault((name, entry.version), [entry])
                        return entry.version
                continue

            index = self.catalogue.listing(name, position, source, allowed)
            if not await index.found:
                continue

            self.indexes[name].append(index)
            choices = self.catalogue.select(index, allowed)
            if choices:
                version = choices[0].version
                if (name, version) not in self._files:
                    # The index wins ties. If its build is incompatible,
                    # the runtime may still supply that same release.
                    locked = self.catalogue.resolver.locked(name)
                    self._files[name, version] = (
                        [*choices, locked]
                        if locked is not None and locked.version == version
                        else choices
                    )
                return version

        if not self.indexes[name] and not self.available[name]:
            self.not_found.add(name)

        if self.request.keep_going and not self.has_satisfying_version(
            Package(name), _ANY_VERSION
        ):
            self.missing.add(name)

        return None

    async def _locked_dependencies(
        self, package: Package, file: LockedCandidate, result: Dependencies
    ) -> Dependencies | None:
        if not package.extra and file in self.checked:
            return self.checked[file]

        resolver = self.catalogue.resolver
        active = resolver.active_requirements(file.requires, package.extra)
        if package.extra:
            required = await self.catalogue.lock_requirements(file, package.extra)
            active.extend(resolver.extra_requirements(required))
            self._add_requirements(result, active)
            return result

        self._add_requirements(result, active)

        # A direct override can rule out the parent before we read
        # metadata for the rest of its dependencies.
        if file.base_wheel is None and self.overrides.isdisjoint(
            child.name for child in result
        ):
            return result

        if await self._start_check(package, file):
            return None

        return await self._verify_lock(file, result)

    async def _verify_lock(
        self, file: LockedCandidate, recipe: Dependencies
    ) -> Dependencies:
        """Check replacements against the wheel while preserving the runtime pair."""
        additional: Dependencies = {}
        self._add_requirements(additional, await self.catalogue.lock_requirements(file))

        checked = recipe.copy()
        for child, bounds in additional.items():
            declared = recipe.get(child)
            if declared is None:
                checked[child] = bounds
                continue

            # A working runtime pair can lie outside the wheel's bound.
            # Only the runtime build gets the exception. Keep the recipe's
            # own bounds on the child in either case.
            locked = self.catalogue.resolver.locked(child.name)
            if locked and not locked.unversioned and locked.version not in bounds:
                bounds |= VersionRange.singleton(locked.version)
                checked[Package(child.name, runtime=locked)] = _ANY_VERSION

            checked[child] = bounds & declared

        self.checked[file] = checked
        return checked

    async def _dependencies(
        self, package: Package, version: Version
    ) -> Dependencies | None:
        name = package.name
        result: Dependencies = {}
        if package.extra or package.runtime is not None:
            result[Package(name, release=package.release)] = VersionRange.singleton(
                version
            )

        files = self._files[name, package.release or version]
        if package.runtime is not None:
            if version != package.runtime.version:
                return result

            # A direct URL or an installed wheel can rule out the runtime
            # build even when its version matches.
            if files[-1] is not package.runtime:
                return {package: VersionRange.empty()}

            if len(files) > 1:
                result[Package(name, release=version)] = VersionRange.singleton(
                    Version(str(len(files) - 1))
                )
            return result

        if package.release is None and len(files) > 1:
            # Equal releases can have different dependencies. Bind each extra
            # to the same file index as the base package.
            result[Package(name, package.extra, version)] = _ANY_VERSION
            return result

        file = files[0 if package.release is None else version.release[0]]
        if not self.request.deps:
            return result

        if file is None:
            installed = self.catalogue.resolver.installed_requirements(
                name, package.extra
            )
            self._add_requirements(result, installed)
            return result

        try:
            if isinstance(file, LockedCandidate):
                return await self._locked_dependencies(package, file, result)

            return await self._wheel_dependencies(package, file, result)
        except UnknownExtra:
            # An older wheel may still provide the requested extra.
            return {package: VersionRange.empty()}

    async def _wheel_dependencies(
        self, package: Package, wheel: WheelInfo, result: Dependencies
    ) -> Dependencies | None:
        # After repeated rejections, process known siblings during
        # the next transfer. Keep new children behind this retry.
        if (
            not package.extra
            and package.release is None
            and self._order[package]
            and self.catalogue.start_retry(wheel, self.indexes[package.name])
        ):
            self._retry_order[package] = len(self._order) + 1
            return None

        extras = {package.extra} if package.extra else set()
        requirements = await self.catalogue.read_wheel(wheel, extras)

        # A project page can omit Requires-Python. Keep the declared bound
        # in the proof and avoid fetching dependencies of an incompatible file.
        required = wheel.requires_python
        if required is not None and not self.catalogue.supports_python(required):
            try:
                specifier = SpecifierSet(required)
            except InvalidSpecifier:
                return {package: VersionRange.empty()}

            return {self._interpreter: specifier.to_range()}

        self._add_requirements(result, requirements)
        return result

    async def _start_check(self, package: Package, file: LockedCandidate) -> bool:
        """Let other decisions start their runtime reads before waiting."""
        wheel = file.wheel
        if file.installed or wheel is None or wheel.has_metadata:
            return False

        if package not in self._reading:
            self._reading[package] = self.catalogue.prefetch(wheel, allow_wheel=True)
            return True

        current = self._reading[package]
        pending = [task for task in self._reading.values() if not task.done()]
        if current.done() or len(pending) < 2:
            return False

        await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        return not current.done()

    def _add_requirements(
        self, result: Dependencies, requirements: list[Requirement]
    ) -> None:
        for req in requirements:
            if (
                req.url is not None
                and self.urls.get(canonicalize_name(req.name)) != req.url
            ):
                raise ValueError(
                    f"Declare the direct dependency {req} explicitly in your requirements."
                )

            allowed = self._allowed(req)
            for child in _packages(req):
                previous = result.get(child)
                result[child] = allowed if previous is None else previous & allowed

    async def refine_locks(self, solution: Solution[Package, Version]) -> bool:
        """Check the bounds omitted by a runtime lock when a dependency changes."""
        pending: dict[Package, LockedCandidate] = {}
        for parent, child in solution.edges:
            if parent.extra or parent.runtime is not None:
                continue

            # A version with several files declares its dependencies
            # through the file decision, not the version decision.
            if parent.release is None and child.release is not None:
                continue

            file = self.selected_file(parent, solution)
            if not isinstance(file, LockedCandidate) or file in self.checked:
                continue

            entry = self.catalogue.resolver.locked(child.name)
            if entry is not None and self.selected_file(child, solution) is not entry:
                pending[parent] = file

        if not pending:
            return False

        # Propagate a failed read immediately. The catalogue cancels any
        # outstanding downloads when the request ends.
        await asyncio.gather(
            *(
                self._verify_lock(
                    file, self.dependencies[parent, solution.pins[parent]]
                )
                for parent, file in pending.items()
            )
        )

        for parent, file in pending.items():
            # Tighter bounds may already hold. A new edge still needs a
            # search so its dependencies and requesting roots are recorded.
            version = solution.pins[parent]
            previous = self.dependencies[parent, version]
            checked = self.checked[file]
            if any(
                dep not in previous or solution.pins[dep] not in bounds
                for dep, bounds in checked.items()
            ):
                return True

        return False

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
            index.has_match(_versions(version_range))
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

        if package.extra or package.runtime is not None:
            if (limit := self._ranges.get(Package(name))) is not None:
                version_range &= limit

        self.catalogue.start_lookup(
            name, self._bounds(name, version_range), self.urls.get(name)
        )

        if package in self._retry_order:
            return self._retry_order[package]

        # Retry a rejected decision before replaying unrelated dependencies
        # discarded by the same backjump.
        return 1 if conflict_counts.get(package, 0) else 2 + self._order[package]

    def is_ready(self, package: Package) -> bool:
        if package in self.deferred:
            return False

        # Let a failed sibling surface immediately. Successful reads keep
        # their decision order regardless of which transfer finished first.
        task = self._reading.get(package)
        return task is None or (
            task.done() and (task.cancelled() or task.exception() is not None)
        )

    def widen_decision(self, package: Package, version: Version) -> None:
        return None
