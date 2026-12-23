"""Backtracking resolution for micropip clients."""

from collections.abc import Collection
from contextlib import aclosing
from itertools import chain
from typing import override

from .._compat import CompatibilityLayer, LockedPackage, LockFile
from .._vendored.packaging.src.packaging.requirements import Requirement
from .._vendored.packaging.src.packaging.utils import InvalidName, canonicalize_name
from .._vendored.packaging.src.packaging.version import Version
from ..package import PackageMetadata
from ..resolution import Resolution, ResolveRequest
from ..resolver import BaseResolver, parse_requirement
from ..sources import LockFileSource, ordered_sources
from ..wheelinfo import WheelInfo

type Roots = list[tuple[str, Requirement]]


def new_resolution(request: ResolveRequest) -> Resolution:
    """Carry the caller's installation settings through every resolution path."""
    return Resolution(reinstall=request.reinstall, fetch_options=request.fetch_options)


def _satisfies(entry: LockedPackage | None, req: Requirement) -> bool:
    # Native runtime libraries can have versions outside the Python version scheme.
    return entry is not None and (
        not req.specifier or req.specifier.contains(entry.version, prereleases=True)
    )


class NabResolver(BaseResolver):
    """Resolve one installation request using the bundled nab resolver."""

    def __init__(
        self,
        compat_layer: CompatibilityLayer,
        request: ResolveRequest | None = None,
    ) -> None:
        super().__init__(compat_layer, request)
        self._lock_wheels: dict[str, WheelInfo | None] = {}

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

        fixed = self._fixed_plan(roots)
        if fixed is not None:
            return fixed

        # Defer index and search imports until the request needs more choices.
        from ._catalogue import Catalogue

        async with aclosing(Catalogue(self, roots)) as catalogue:
            independent = await catalogue.independent_plan(roots)
            if independent is not None:
                return independent

            # Keep the same listings and metadata if requirements overlap.
            from ._search import resolve

            return await resolve(catalogue, roots)

    def _fixed_plan(self, roots: Roots) -> Resolution | None:
        """Use a complete installed or runtime selection without starting a search."""
        if self.constrained_reqs or any(req.extras or req.url for _, req in roots):
            return None

        for _, req in roots:
            installed = self.installed_version(canonicalize_name(req.name))
            if installed is None:
                break
            if not req.specifier.contains(installed, prereleases=True):
                return None
        else:
            return new_resolution(self.request)

        lock = self.compat_layer.lockfile
        if lock is None:
            return None

        sources = ordered_sources(self.request.index_urls)
        if not sources or not isinstance(sources[0], LockFileSource):
            return None

        return self._lock_plan(lock, roots)

    def _lock_plan(self, lock: LockFile, roots: Roots) -> Resolution | None:
        requests: dict[str, tuple[str]] = {}
        bounds: list[tuple[str, Requirement]] = []
        for text, req in roots:
            root = canonicalize_name(req.name)
            requests[text] = (root,)
            if req.specifier:
                bounds.append((root, req))

        # A lock walk needs only the graph helpers, even on first import.
        from .._vendored.nab_resolver.result import (
            IncompleteSelectionError,
            dependency_origins,
            walk_selected,
        )

        entries: dict[str, LockedPackage] = {}
        children: dict[str, Collection[str]] = {}
        names = chain.from_iterable(requests.values())
        selected = walk_selected(
            names, lock.get, lambda name, entry: self._children(name, entry, bounds)
        )

        try:
            for name, entry, dependencies in selected:
                entries[name] = entry
                children[name] = dependencies
        except IncompleteSelectionError:
            return None

        # A later parent can constrain a previously visited child. Check all
        # bounds before inspecting the wheels of this proposed selection.
        for name, req in bounds:
            if not _satisfies(entries[name], req):
                return None

        result = new_resolution(self.request)
        for name, entry in entries.items():
            if self.request.deps and not entry.requires:
                wheel_children = self._wheel_children(name, entries)
                if wheel_children is None:
                    return None

                children[name] = wheel_children

            result.lockfile_packages.append(
                PackageMetadata(name=name, version=entry.version, source="pyodide")
            )

        result.requested_by = dependency_origins(requests, children.__getitem__)
        return result

    def _wheel_children(
        self, name: str, entries: dict[str, LockedPackage]
    ) -> list[str] | None:
        """Restore omitted dependencies when the plan already satisfies them."""
        wheel = self.lock_wheel(name, entries[name])
        if wheel is None or not wheel.platform_independent:
            return []
        if not wheel.has_metadata or wheel.downloaded:
            return None

        children: list[str] = []
        for req in wheel.requires(set(), environment=self.request.environment):
            child = canonicalize_name(req.name)
            if req.url or req.extras or not _satisfies(entries.get(child), req):
                return None

            children.append(child)

        return children

    def _children(
        self, name: str, entry: LockedPackage, bounds: list[tuple[str, Requirement]]
    ) -> list[str] | None:
        if self.installed_version(name) is not None:
            return None
        if not self.request.deps:
            return []

        children: list[str] = []
        for dep in entry.requires:
            try:
                child = canonicalize_name(dep, validate=True)
            except InvalidName:
                req = Requirement(dep)
                if req.marker and not req.marker.evaluate({**self.ctx, "extra": ""}):
                    continue
                if req.url or req.extras:
                    return None

                child = canonicalize_name(req.name)
                if req.specifier:
                    bounds.append((child, req))

            children.append(child)

        return children
