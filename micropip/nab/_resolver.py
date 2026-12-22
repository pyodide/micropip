"""Backtracking resolution for micropip clients."""

from collections.abc import Collection
from contextlib import aclosing
from typing import override

from .._compat import CompatibilityLayer, LockedPackage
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

        result = new_resolution(self.request)

        for _, req in roots:
            installed = self.installed_version(canonicalize_name(req.name))
            if installed is None:
                break
            if not req.specifier.contains(installed, prereleases=True):
                return None
        else:
            return result

        lock = self.compat_layer.lockfile
        if lock is None:
            return None

        sources = ordered_sources(self.request.index_urls)
        if not sources or not isinstance(sources[0], LockFileSource):
            return None

        requests: dict[str, tuple[str]] = {}
        requirements: dict[str, list[Requirement]] = {}
        for text, req in roots:
            root = canonicalize_name(req.name)
            requests[text] = (root,)
            requirements.setdefault(root, []).append(req)

        # A lock walk needs only the graph helpers, even on first import.
        from .._vendored.nab_resolver.result import (
            IncompleteSelectionError,
            dependency_origins,
            walk_selected,
        )

        # Read a shared package once, then propagate all original request labels.
        children: dict[str, Collection[str]] = {}
        try:
            selected = walk_selected(requirements, lock.get, self._children)
            for name, entry, dependencies in selected:
                for req in requirements.get(name, ()):
                    if req.specifier and not req.specifier.contains(
                        entry.version, prereleases=True
                    ):
                        return None

                if self._needs_metadata(name, entry):
                    return None

                result.lockfile_packages.append(
                    PackageMetadata(name=name, version=entry.version, source="pyodide")
                )
                children[name] = dependencies
        except IncompleteSelectionError:
            # Discard this partial plan before considering other sources.
            return None

        result.requested_by = dependency_origins(requests, children.__getitem__)
        return result

    def _needs_metadata(self, name: str, entry: LockedPackage) -> bool:
        if not self.request.deps or entry.requires:
            return False

        # A pure Python wheel can declare dependencies omitted by the lock.
        wheel = self.lock_wheel(name, entry)
        return wheel is not None and wheel.platform_independent

    def _children(self, name: str, entry: LockedPackage) -> list[str] | None:
        if self.installed_version(name) is not None:
            return None
        if not self.request.deps:
            return []

        try:
            return [canonicalize_name(dep, validate=True) for dep in entry.requires]
        except InvalidName:
            # Markers, specifiers, URLs and extras need the full resolver.
            return None
