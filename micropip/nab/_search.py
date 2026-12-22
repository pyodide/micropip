"""Translate requests into solver roots and selected files into a micropip plan."""

import logging
from collections import defaultdict

from .._vendored.nab_resolver.errors import ResolutionError, ResolutionTerminatedError
from .._vendored.nab_resolver.resolver import Resolver as Solver
from .._vendored.nab_resolver.resolver import Solution
from .._vendored.nab_resolver.result import dependency_origins
from .._vendored.nab_resolver.types import RootRequirement
from .._vendored.packaging.src.packaging.ranges import VersionRange
from .._vendored.packaging.src.packaging.requirements import Requirement
from .._vendored.packaging.src.packaging.utils import canonicalize_name
from .._vendored.packaging.src.packaging.version import Version
from ..constants import YANKED_WARNING_MESSAGE
from ..package import PackageMetadata
from ..resolution import Resolution
from ..wheelinfo import WheelInfo
from ._catalogue import Catalogue, Package, packages
from ._provider import Provider
from ._resolver import Roots, new_resolution

logger = logging.getLogger("micropip")


async def resolve(catalogue: Catalogue, roots: Roots) -> Resolution:
    try:
        provider, solution = await _solve(catalogue, roots)
    except ResolutionError as error:
        if not catalogue.request.keep_going:
            raise ValueError(
                f"Can't find a pure Python 3 wheel or a runtime package satisfying all requirements.\n{error}"
            ) from error
    else:
        return _result(provider, solution, roots)

    return await _partial_result(catalogue, roots)


def _split(roots: Roots) -> list[Roots]:
    """Put earlier requests on top of the stack. Retry a lone root for diagnostics."""
    middle = len(roots) // 2
    return [roots[middle:], roots[:middle]] if middle else [roots]


async def _partial_result(catalogue: Catalogue, roots: Roots) -> Resolution:
    # Keep the earliest jointly satisfiable roots. A failed root must not
    # contribute pins, direct URLs or extras to a later attempt.
    accepted: Roots = []
    failed: list[Requirement] = []
    selected = None

    # Retry all viable roots together when the first pass found definite
    # misses. Otherwise start with the two halves of the failed request.
    missing = await catalogue.unavailable_roots(roots)
    pending = [roots] if missing else _split(roots)
    while pending:
        batch = pending.pop()
        viable = [(text, req) for text, req in batch if text not in missing]
        if not viable:
            failed.extend(req for _, req in batch)
            continue

        diagnostics = failed if len(batch) == 1 else None
        try:
            selected = await _solve(catalogue, accepted + viable, diagnostics)
        except ResolutionError:
            if len(batch) == 1:
                failed.append(batch[0][1])
            else:
                pending.extend(_split(batch))
        else:
            accepted.extend(viable)
            failed.extend(req for text, req in batch if text in missing)

    result = (
        new_resolution(catalogue.request)
        if selected is None
        else _result(*selected, accepted)
    )
    result.failed = failed
    return result


async def _solve(
    catalogue: Catalogue, roots: Roots, failed: list[Requirement] | None = None
) -> tuple[Provider, Solution[Package, Version]]:
    # A new search is needed only after learning previously unavailable
    # lock metadata. Each such pass verifies at least one new package.
    while True:
        provider = Provider(catalogue, roots)
        solution = await _search(provider, roots, failed)
        if not await provider.refine_locks(solution):
            return provider, solution


async def _search(
    provider: Provider, roots: Roots, failed: list[Requirement] | None
) -> Solution[Package, Version]:
    solver = Solver(
        provider,
        range_type=VersionRange,
        root_version=Version("0"),
        format_range=provider.format_range,
        # Visit siblings before reporting missing wheels in diagnostic trials.
        # The sources are fixed, so a miss needs no other decisions as evidence.
        availability_generation=(lambda: 0) if failed is not None else None,
        availability_support=lambda _package, _decisions: (),
    )
    requirements: list[RootRequirement[Package, Version]] = [
        RootRequirement(package, provider.catalogue.allowed(req), text)
        for text, req in roots
        for package in packages(req)
    ]

    try:
        return await solver.solve_async(
            requirements, provider.constraints, prepare=provider.prepare
        )
    except ResolutionTerminatedError as error:
        # A limit or an internal error is not a proof of a conflict.
        raise RuntimeError(str(error)) from error
    except ResolutionError as error:
        if failed is not None:
            names = {canonicalize_name(req.name) for _, req in roots}
            for name in sorted(provider.missing - names):
                missing = Requirement(name)
                if missing not in failed:
                    failed.append(missing)

        if provider.request.keep_going:
            raise

        if provider.blocked:
            installed = ", ".join(
                f"{name}=={value}" for name, value in provider.blocked.items()
            )
            raise ResolutionError(
                f"{error}\nThese packages are already installed: {installed}. "
                "Use reinstall=True to allow a version change."
            ) from error

        if provider.not_found:
            names_text = ", ".join(repr(name) for name in sorted(provider.not_found))
            raise ResolutionError(
                f"{error}\nCan't fetch metadata for {names_text}."
            ) from error

        raise


def _result(
    provider: Provider, solution: Solution[Package, Version], roots: Roots
) -> Resolution:
    result = new_resolution(provider.request)

    # A rejected version may have been read with different extras. Only
    # record the requirements of extras reachable in the final graph.
    extras: dict[str, set[str]] = defaultdict(set)
    for package in solution.pins:
        if package.extra:
            extras[package.name].add(package.extra)

    # Keep extras and same-release files separate until each request has
    # reached its own dependencies. Every extra also reaches its base package.
    children: dict[Package, list[Package]] = defaultdict(list)
    for parent, child in solution.edges:
        children[parent].append(child)
    origins = dependency_origins(
        {text: packages(req) for text, req in roots}, children.__getitem__
    )

    for package, version in solution.pins.items():
        if package.extra or package.release is not None:
            continue

        name = package.name
        files = provider.files[name, version]
        index = solution.pins.get(Package(name, release=version))
        file = files[index.release[0] if index is not None else 0]
        if file is None:
            continue

        if isinstance(file, WheelInfo):
            if provider.request.deps:
                file.requires(extras[name], environment=provider.request.environment)
            if file.yanked:
                logger.info(
                    YANKED_WARNING_MESSAGE,
                    name,
                    str(version),
                    file.url,
                    file.yanked_reason or "None",
                )
            result.wheels.append(file)
        else:
            result.lockfile_packages.append(
                PackageMetadata(name=name, version=file.version, source="pyodide")
            )
        result.requested_by[name] = origins[package]

    return result
