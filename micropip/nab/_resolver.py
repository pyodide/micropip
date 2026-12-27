"""Backtracking resolution for micropip clients."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, override

from .._compat import CompatibilityLayer, LockedPackage
from .._vendored.packaging.src.packaging.requirements import Requirement
from .._vendored.packaging.src.packaging.utils import canonicalize_name
from .._vendored.packaging.src.packaging.version import Version
from ..metadata import UnknownExtra
from ..package import PackageMetadata
from ..resolution import Resolution, ResolveRequest
from ..resolver import BaseResolver, parse_requirement
from ..sources import LockFileSource, ordered_sources
from ..wheelinfo import WheelInfo

if TYPE_CHECKING:
    from ._catalogue import Catalogue, Lookup

type Roots = list[tuple[str, Requirement]]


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
        self._locked: dict[str, LockedPackage | None] = {}
        self._lock_wheels: dict[str, WheelInfo | None] = {}

    def locked(self, name: str) -> LockedPackage | None:
        """Read each lock entry once across the first choices and any retries."""
        lock = self.compat_layer.lockfile
        if lock is None:
            return None

        if name not in self._locked:
            self._locked[name] = lock.get(name)
        return self._locked[name]

    def active_requirements(
        self, declared: Iterable[str], extra: str
    ) -> list[Requirement]:
        """Apply the same markers to installed and locked dependencies on both paths."""
        context = {**self.ctx, "extra": extra}
        return [
            req
            for req in map(Requirement, declared)
            if not req.marker or req.marker.evaluate(context)
        ]

    def lock_wheel(self, name: str, entry: LockedPackage) -> WheelInfo | None:
        """Share the runtime wheel between the lock walk and any subsequent search."""
        if name in self._lock_wheels:
            return self._lock_wheels[name]

        lock = self.compat_layer.lockfile
        wheel = lock.get_wheel(name) if lock is not None else None
        if wheel is not None and (
            wheel.name != name or wheel.version != Version(entry.version)
        ):
            raise ValueError(
                f"{wheel.filename} does not match {name}=={entry.version} in the lock file."
            )

        self._lock_wheels[name] = wheel
        return wheel

    @override
    async def resolve(self) -> Resolution:
        """Choose compatible packages before installation.

        With ``keep_going=True``, return a partial plan and list the rejected
        requirements in :py:attr:`~micropip.resolution.Resolution.failed`.
        Otherwise raise ``ValueError`` if the requirements conflict.
        """
        roots: Roots = []
        for text in self.request.requirements:
            req = parse_requirement(text)
            if req is None:
                name = WheelInfo.from_url(text).name
                req = Requirement(f"{name} @ {text}")

            if not req.marker or req.marker.evaluate(self.ctx):
                roots.append((text, req))

        if not self.constrained_reqs and all(
            not req.extras and req.url is None and self._installed(req)
            for _, req in roots
        ):
            return new_resolution(self.request)

        plan = _Plan(self, roots)
        try:
            if not self.constrained_reqs:
                result = await plan.preferred()
                if result is not None:
                    return result

            from ._search import resolve

            return await resolve(plan.catalogue(), roots)
        finally:
            if plan.index is not None:
                await plan.index.aclose()

    def _installed(self, req: Requirement) -> bool:
        current = self.installed_version(canonicalize_name(req.name))
        return current is not None and req.specifier.contains(current, prereleases=True)


class _Plan:
    """Try the preferred source for each name, keeping any reads for backtracking."""

    def __init__(self, resolver: NabResolver, roots: Roots) -> None:
        self.resolver = resolver
        self.roots = roots
        self.lock_first = bool(
            resolver.sources and isinstance(resolver.sources[0], LockFileSource)
        )
        self.index: Catalogue | None = None
        self.pending: list[tuple[str, Requirement, LockedPackage | Lookup]] = []
        self.seen: dict[str, LockedPackage | Lookup] = {}

    def catalogue(self) -> Catalogue:
        # A complete runtime plan needs neither the index nor the solver.
        if self.index is None:
            from ._catalogue import Catalogue

            self.index = Catalogue(self.resolver, self.roots)
        return self.index

    def _enqueue(self, name: str, req: Requirement, *, from_lock: bool = False) -> bool:
        # Native libraries can have non-Python versions and satisfy bare names.
        entry = (
            self.resolver.locked(name) if self.lock_first and req.url is None else None
        )
        if entry is not None and (
            not req.specifier or req.specifier.contains(entry.version, prereleases=True)
        ):
            if req.extras or self.resolver.installed_version(name) is not None:
                return False
            if name in self.seen:
                return self.seen[name] is entry

            choice: LockedPackage | Lookup = entry
        else:
            # Repeated wheel choices and overrides of bare lock dependencies
            # may need different files or extra version bounds.
            if from_lock or name in self.seen:
                return False

            catalogue = self.catalogue()

            # A later root can pin this name or supply its wheel directly.
            # Combine repeated roots before starting any index requests.
            if len(catalogue.roots) != len(self.roots):
                return False
            if req.url is None and len(catalogue.index_groups) != 1:
                return False

            lookup = catalogue.start_lookup(name, req.specifier, req.url)
            if lookup is None:
                return False

            choice = lookup

        self.seen[name] = choice
        self.pending.append((name, req, choice))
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
        for name, req, choice in self.pending:
            if isinstance(choice, LockedPackage):
                try:
                    requirements = self._locked_dependencies(name, choice)
                except ValueError:
                    # A later bound may eliminate this dependency. The search
                    # validates the lock again if it actually needs the entry.
                    return None

                result.lockfile_packages.append(
                    PackageMetadata(name=name, version=choice.version, source="pyodide")
                )
            else:
                wheel = await self.catalogue().preferred_wheel(choice)
                if wheel is None:
                    if not await self._missing_root(name, req):
                        return None

                    result.failed.append(req)
                    continue

                result.wheels.append(wheel)
                requirements = await self._wheel_dependencies(wheel, req.extras)

            if requirements is None:
                return None

            children[name] = []
            for dep in requirements:
                child = canonicalize_name(dep.name)
                if dep.url is not None or not self._enqueue(
                    child, dep, from_lock=isinstance(choice, LockedPackage)
                ):
                    return None

                children[name].append(child)

        # Only the completed graph can attribute a shared child to every root.
        from .._vendored.nab_resolver.result import dependency_origins

        if result.failed:
            requests = {
                text: start for text, start in requests.items() if start[0] in children
            }

        result.requested_by = dependency_origins(requests, children.__getitem__)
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
        self, name: str, entry: LockedPackage
    ) -> list[Requirement] | None:
        if not self.resolver.request.deps:
            return []

        if entry.requires:
            return self.resolver.active_requirements(entry.requires, "")

        wheel = self.resolver.lock_wheel(name, entry)
        if wheel is None or not wheel.platform_independent:
            return []
        if not wheel.has_metadata or wheel.downloaded:
            return None

        return wheel.requires(set(), environment=self.resolver.request.environment)
