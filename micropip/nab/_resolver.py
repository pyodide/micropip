"""Backtracking resolution for micropip clients."""

from __future__ import annotations

from collections.abc import Iterable
from functools import cached_property
from typing import TYPE_CHECKING, override

from .._compat import CompatibilityLayer, LockedPackage, LockFile
from .._installed import InstalledPackages
from .._utils import check_compatible
from .._vendored.packaging.src.packaging.markers import prepare_environment
from .._vendored.packaging.src.packaging.requirements import Requirement
from .._vendored.packaging.src.packaging.specifiers import SpecifierSet
from .._vendored.packaging.src.packaging.utils import canonicalize_name
from .._vendored.packaging.src.packaging.version import InvalidVersion, Version
from ..metadata import UnknownExtra
from ..package import PackageMetadata
from ..resolution import Resolution, ResolveRequest
from ..resolver import BaseResolver, parse_requirement
from ..sources import LockFileSource, ordered_sources
from ..wheelinfo import WheelInfo

if TYPE_CHECKING:
    from ._catalogue import Catalogue, Lookup

    type Choice = tuple[Requirement, LockedCandidate | Lookup | None]

type Roots = list[tuple[str, Requirement]]

# Native versions such as libopenssl 1.1.1w can only satisfy bare names.
_UNVERSIONED = Version("0.dev0+runtime")


class LockedCandidate:
    """One lock entry, shared across all attempts in this request."""

    def __init__(
        self,
        name: str,
        entry: LockedPackage,
        lock: LockFile,
        installed: InstalledPackages | None,
    ) -> None:
        self.name = name
        self.version_text = entry.version
        self.requires = entry.requires
        self._lock = lock

        self.installed = installed is not None and installed.loaded_from_lock(
            name, entry.version
        )

        try:
            self.version = Version(entry.version)
        except InvalidVersion:
            self.version = _UNVERSIONED

    @property
    def unversioned(self) -> bool:
        return self.version is _UNVERSIONED

    def satisfies(self, specifier: SpecifierSet) -> bool:
        return not specifier or (
            not self.unversioned and specifier.contains(self.version, prereleases=True)
        )

    @property
    def base_wheel(self) -> WheelInfo | None:
        """Only empty pure Python entries need a wheel for base dependencies."""
        if self.requires:
            return None

        wheel = self.wheel
        return wheel if wheel is not None and wheel.platform_independent else None

    @cached_property
    def wheel(self) -> WheelInfo | None:
        wheel = self._lock.get_wheel(self.name)
        if wheel is not None and (
            wheel.name != self.name or self.unversioned or wheel.version != self.version
        ):
            raise ValueError(
                f"{wheel.filename} does not match {self.name}=={self.version_text} in the lock file."
            )

        return wheel

    def metadata(self) -> PackageMetadata:
        return PackageMetadata(
            name=self.name, version=self.version_text, source="pyodide"
        )


def new_resolution(request: ResolveRequest) -> Resolution:
    """Carry the caller's installation settings through every resolution path."""
    return Resolution(reinstall=request.reinstall, fetch_options=request.fetch_options)


class NabResolver(BaseResolver):
    """Resolve one installation request using the bundled nab resolver."""

    def __init__(
        self,
        compat_layer: CompatibilityLayer,
        request: ResolveRequest | None = None,
    ) -> None:
        super().__init__(compat_layer, request)
        self.sources = ordered_sources(self.request.index_urls)
        self._base_environment = prepare_environment({**self.ctx, "extra": ""})
        self._locked: dict[str, LockedCandidate | None] = {}
        self._direct: dict[str, WheelInfo] = {}

        # A caller's version snapshot need not describe this interpreter.
        self._local = (
            self.installed
            if self.request.deps and isinstance(self.installed, InstalledPackages)
            else None
        )

    def direct_wheel(self, url: str, name: str | None = None) -> WheelInfo:
        """Check a requested wheel against the interpreter and any declared name."""
        if url not in self._direct:
            wheel = WheelInfo.from_url(url)
            check_compatible(wheel.filename)
            self._direct[url] = wheel

        wheel = self._direct[url]
        if name is not None and wheel.name != name:
            raise ValueError(f"Expected a wheel for {name}, got {wheel.filename}.")

        return wheel

    def locked(self, name: str) -> LockedCandidate | None:
        """Read each lock entry once across the first choices and any retries."""
        lock = self.compat_layer.lockfile
        if lock is None:
            return None

        if name not in self._locked:
            entry = lock.get(name)
            self._locked[name] = (
                LockedCandidate(name, entry, lock, self._local)
                if entry is not None
                else None
            )
        return self._locked[name]

    def active_requirements(
        self, declared: Iterable[str], extra: str
    ) -> list[Requirement]:
        """Apply the same markers to installed and locked dependencies on both paths."""
        context = (
            prepare_environment({**self.ctx, "extra": extra})
            if extra
            else self._base_environment
        )
        return [
            req
            for req in map(Requirement, declared)
            if not req.marker or req.marker.evaluate_prepared(context)
        ]

    def installed_requirements(self, name: str, extra: str) -> list[Requirement]:
        if self._local is None:
            return []

        return self.active_requirements(self._local.requires(name), extra)

    def installed_lock(self, name: str) -> LockedCandidate | None:
        if self._local is None:
            return None

        candidate = self.locked(name)
        return candidate if candidate is not None and candidate.installed else None

    def lock_metadata(
        self, candidate: LockedCandidate, extra: str = ""
    ) -> list[Requirement] | WheelInfo:
        """Return local dependencies or the runtime wheel still needed to read them."""
        wheel = candidate.wheel
        # Bundled headers account for dependencies replaced by the runtime.
        if wheel is not None and wheel.has_metadata and not wheel.downloaded:
            extras = {extra} if extra else set()
            return wheel.requires(extras, environment=self.request.environment)

        if candidate.installed:
            return self.installed_requirements(candidate.name, extra)

        return wheel if wheel is not None else []

    def extra_requirements(self, active: list[Requirement]) -> list[Requirement]:
        # Keep stricter bounds on existing dependencies, e.g. a runtime
        # recipe needs storage but its fast extra needs storage>=2.
        return [
            req
            for req in active
            if req.marker and not req.marker.evaluate_prepared(self._base_environment)
        ]

    @override
    async def resolve(self) -> Resolution:
        """Choose compatible packages before installation.

        With ``keep_going=True``, return a partial plan and list the rejected
        requirements in :py:attr:`~micropip.resolution.Resolution.failed`.
        Otherwise raise ``ValueError`` if the requirements conflict.
        """
        roots: Roots = []
        impossible: set[str] = set()
        for text in self.request.requirements:
            req = parse_requirement(text)
            if req is None:
                name = self.direct_wheel(text).name
                req = Requirement(f"{name} @ {text}")

            if req.marker and not req.marker.evaluate(self.ctx):
                continue

            # Changing a parent cannot relax a root or its constraint.
            if self.constrained_reqs and req.specifier:
                constraint = self.constrained_reqs.get(canonicalize_name(req.name))
                if (
                    constraint is not None
                    and constraint.specifier
                    and (req.specifier & constraint.specifier).is_unsatisfiable()
                ):
                    if not self.request.keep_going:
                        raise ValueError(
                            "Can't find a pure Python 3 wheel or a runtime package "
                            f"for {text!r} with constraint {constraint}."
                        )

                    impossible.add(text)

            roots.append((text, req))

        plan = _Plan(self, roots)
        try:
            if not impossible:
                result = await plan.preferred()
                if result is not None:
                    return result

            from ._search import resolve

            return await resolve(plan.catalogue(), roots, impossible)
        finally:
            if plan.index is not None:
                await plan.index.aclose()


class _Plan:
    """Try the preferred source for each name, keeping any reads for backtracking."""

    def __init__(self, resolver: NabResolver, roots: Roots) -> None:
        self.resolver = resolver
        self.roots = roots
        self.lock_first = bool(
            resolver.sources and isinstance(resolver.sources[0], LockFileSource)
        )
        self.index: Catalogue | None = None
        self.pending: list[str] = []

        # None means already installed. Replace a completed lookup with its
        # wheel so later requirements can check the selected version.
        self.choices: dict[str, Choice] = {}

    def catalogue(self) -> Catalogue:
        # A complete runtime plan needs neither the index nor the solver.
        if self.index is None:
            from ._catalogue import Catalogue

            self.index = Catalogue(self.resolver, self.roots)
        return self.index

    def _enqueue(self, name: str, req: Requirement, *, from_lock: bool = False) -> bool:
        specifier = req.specifier
        constraint = self.resolver.constrained_reqs.get(name)
        if constraint is not None:
            # Direct references also require checking the file's identity.
            if constraint.url is not None or req.url is not None:
                return False

            specifier &= constraint.specifier

        current = self.resolver.installed_version(name)
        if current is not None:
            if (
                req.extras
                or req.url is not None
                or not specifier.contains(current, prereleases=True)
            ):
                return False

            candidate = self.resolver.installed_lock(name)
            if from_lock and candidate is not self.resolver.locked(name):
                return False
        else:
            candidate = (
                self.resolver.locked(name)
                if self.lock_first and req.url is None
                else None
            )
            if candidate is None or not candidate.satisfies(specifier):
                # Replacing a locked dependency can expose additional bounds.
                if from_lock and candidate is not None:
                    return False

                return self._enqueue_wheel(name, req, specifier)

            if req.extras:
                return False

        if name in self.choices:
            return self.choices[name][1] is candidate

        self.choices[name] = req, candidate
        self.pending.append(name)
        return True

    def _enqueue_wheel(
        self, name: str, req: Requirement, specifier: SpecifierSet
    ) -> bool:
        catalogue = self.catalogue()

        # Combine repeated roots before starting any index requests.
        if len(catalogue.roots) != len(self.roots):
            return False

        # Let the search combine constraints from other parents before
        # looking up a transitive dependency.
        if self.resolver.constrained_reqs and name not in catalogue.roots:
            return False
        if req.url is None and len(catalogue.index_groups) != 1:
            return False

        if name in self.choices:
            previous, choice = self.choices[name]
            if isinstance(choice, LockedCandidate) or previous.extras != req.extras:
                return False
            if not req.specifier or previous.specifier == req.specifier:
                return True

            # Narrowing cannot displace the preferred wheel if it still fits,
            # unless the new bound also opts in to pre-releases.
            return (
                isinstance(choice, WheelInfo)
                and req.specifier.prereleases is not True
                and req.specifier.contains(choice.version, prereleases=True)
            )

        lookup = catalogue.start_lookup(name, specifier, req.url)
        if lookup is None:
            return False

        self.choices[name] = req, lookup
        self.pending.append(name)
        return True

    async def preferred(self) -> Resolution | None:
        requests: dict[str, tuple[str]] = {}
        for text, req in self.roots:
            root = canonicalize_name(req.name)
            if not self._enqueue(root, req):
                return None

            requests[text] = (root,)

        # Start each group of siblings together. Consume answers in request order.
        result = new_resolution(self.resolver.request)
        children: dict[str, list[str]] = {}
        for name in self.pending:
            req, choice = self.choices[name]
            requirements: list[Requirement] | None
            if choice is None:
                requirements = self.resolver.installed_requirements(name, "")
            elif isinstance(choice, LockedCandidate):
                try:
                    requirements = self._locked_dependencies(choice)
                except ValueError:
                    # A later bound may eliminate this dependency. The search
                    # validates the lock again if it actually needs the entry.
                    return None

                if not choice.installed:
                    result.lockfile_packages.append(choice.metadata())
            else:
                wheel = await self.catalogue().preferred_wheel(choice)
                if wheel is None:
                    if not await self._missing_root(name, req):
                        return None

                    result.failed.append(req)
                    continue

                self.choices[name] = req, wheel
                result.wheels.append(wheel)
                requirements = await self._wheel_dependencies(wheel, req.extras)

            if requirements is None:
                return None

            children[name] = []
            for dep in requirements:
                child = canonicalize_name(dep.name)
                if dep.url is not None or not self._enqueue(
                    child, dep, from_lock=isinstance(choice, LockedCandidate)
                ):
                    return None

                children[name].append(child)

        return self._finish(result, requests, children)

    def _finish(
        self,
        result: Resolution,
        requests: dict[str, tuple[str]],
        children: dict[str, list[str]],
    ) -> Resolution | None:
        if result.failed:
            # A missing root might also be required by another package.
            if any(dep not in children for deps in children.values() for dep in deps):
                return None

            requests = {
                text: start for text, start in requests.items() if start[0] in children
            }

        # Follow paths through installed packages, then report only new installs.
        from .._vendored.nab_resolver.result import dependency_origins

        origins = dependency_origins(requests, children.__getitem__)
        result.requested_by = {
            name: labels
            for name, labels in origins.items()
            if name not in self.resolver.installed
        }
        return result

    async def _missing_root(self, name: str, req: Requirement) -> bool:
        catalogue = self.catalogue()
        return (
            self.resolver.request.keep_going
            and name in catalogue.roots
            and not await catalogue.can_supply(name, req)
        )

    async def _wheel_dependencies(
        self, wheel: WheelInfo, extras: set[str]
    ) -> list[Requirement] | None:
        if not self.resolver.request.deps:
            return []

        catalogue = self.catalogue()
        try:
            required = await catalogue.read_wheel(wheel, extras)
        except UnknownExtra:
            return None

        return required if catalogue.supports_python(wheel.requires_python) else None

    def _locked_dependencies(
        self, candidate: LockedCandidate
    ) -> list[Requirement] | None:
        if not self.resolver.request.deps:
            return []

        if candidate.base_wheel is None:
            return self.resolver.active_requirements(candidate.requires, "")

        requirements = self.resolver.lock_metadata(candidate)
        return None if isinstance(requirements, WheelInfo) else requirements
