"""Translate requests into solver roots and selected files into a micropip plan."""

import logging
from collections import defaultdict

from .._vendored.nab_resolver.errors import ResolutionError, ResolutionTerminatedError
from .._vendored.nab_resolver.proofs import (
    DependencyCause,
    external_clauses,
    select_dependency_causes,
)
from .._vendored.nab_resolver.resolver import Resolver as Solver
from .._vendored.nab_resolver.resolver import Solution
from .._vendored.nab_resolver.result import dependency_origins
from .._vendored.packaging.src.packaging.ranges import VersionRange
from .._vendored.packaging.src.packaging.requirements import Requirement
from .._vendored.packaging.src.packaging.version import Version
from ..constants import YANKED_WARNING_MESSAGE
from ..resolution import Resolution
from ..wheelinfo import WheelInfo
from ._catalogue import Catalogue
from ._provider import Dependencies, Package, Provider
from ._resolver import LockedCandidate, Roots, new_resolution

logger = logging.getLogger("micropip")


async def resolve(
    catalogue: Catalogue, roots: Roots, impossible: set[str]
) -> Resolution:
    if impossible:
        return await _partial_result(catalogue, [roots], impossible)

    try:
        provider, solution = await _solve(catalogue, roots)
    except ResolutionError as error:
        if not catalogue.request.keep_going:
            raise ValueError(
                f"Can't find a pure Python 3 wheel or a runtime package satisfying all requirements.\n{error}"
            ) from error

        missing = await catalogue.unavailable_roots(roots)
        pending = [roots] if missing else _split(roots, error)
    else:
        return _result(provider, solution)

    return await _partial_result(catalogue, pending, missing)


def _pinned(req: Requirement) -> bool:
    return any(
        spec.operator == "==" and not spec.version.endswith(".*")
        for spec in req.specifier
    )


def _split(roots: Roots, error: ResolutionError) -> list[Roots]:
    """Retry the request in smaller groups, with the earliest group on top."""
    middle = len(roots) // 2
    if not middle:
        return [roots]

    # Isolate the last conflicting request if the earlier ones are pinned.
    # With flexible versions, a balanced split leaves room to reconsider
    # which earlier request failed. Always retry before rejecting a root.
    involved = {clause.origin for clause in external_clauses(error.incompatibility)}
    positions = [i for i, (text, _) in enumerate(roots) if text in involved]
    if positions:
        last = positions.pop()
        if last and all(_pinned(roots[i][1]) for i in positions):
            parts = [roots[last + 1 :], [roots[last]], roots[:last]]
            return [part for part in parts if part]

    return [roots[middle:], roots[:middle]]


async def _partial_result(
    catalogue: Catalogue, pending: list[Roots], missing: set[str]
) -> Resolution:
    # Keep the earliest jointly satisfiable roots. A failed root must not
    # contribute pins, direct URLs or extras to a later attempt.
    accepted: Roots = []
    failed: list[Requirement] = []
    selected = None

    while pending:
        batch = pending.pop()
        viable = [(text, req) for text, req in batch if text not in missing]
        if not viable:
            failed.extend(req for _, req in batch)
            continue

        diagnostics = failed if len(batch) == 1 else None
        try:
            selected = await _solve(catalogue, accepted + viable, diagnostics)
        except ResolutionError as error:
            if len(batch) == 1:
                failed.append(batch[0][1])
            else:
                pending.extend(_split(batch, error))
        else:
            accepted.extend(viable)
            failed.extend(req for text, req in batch if text in missing)

    result = (
        new_resolution(catalogue.request) if selected is None else _result(*selected)
    )
    result.failed = failed
    return result


async def _solve(
    catalogue: Catalogue, roots: Roots, failed: list[Requirement] | None = None
) -> tuple[Provider, Solution[Package, Version]]:
    # A rejected override must not constrain subsequent root subsets.
    # Reuse the downloaded metadata, but apply its bounds only to this solve.
    checked: dict[LockedCandidate, Dependencies] = {}
    while True:
        provider = Provider(catalogue, roots, checked)
        solution = await _search(provider, failed)

        if not await provider.refine_locks(solution):
            return provider, solution


async def _search(
    provider: Provider, failed: list[Requirement] | None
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
    try:
        return await solver.solve_async(
            provider.requirements, provider.constraints, prepare=provider.prepare
        )
    except ResolutionTerminatedError as error:
        # A limit or an internal error is not a proof of a conflict.
        raise RuntimeError(str(error)) from error
    except ResolutionError as error:
        if provider.request.keep_going and failed is None:
            raise

        # Ignore lookups from versions that the solver successfully replaced.
        causes = select_dependency_causes(external_clauses(error.incompatibility))
        if failed is not None:
            for name in _missing_dependencies(provider, causes):
                missing = Requirement(name)
                if missing not in failed:
                    failed.append(missing)
            raise

        involved = {cause.package.name for cause in causes}
        blocked = {
            name: value for name, value in provider.blocked.items() if name in involved
        }
        if blocked:
            installed = ", ".join(f"{name}=={value}" for name, value in blocked.items())
            raise ResolutionError(
                f"{error}\nThese packages are already installed: {installed}. "
                "Use reinstall=True to allow a version change."
            ) from error

        not_found = provider.not_found & involved
        if not_found:
            names_text = ", ".join(repr(name) for name in sorted(not_found))
            raise ResolutionError(
                f"{error}\nCan't fetch metadata for {names_text}."
            ) from error

        raise


def _missing_dependencies(
    provider: Provider, causes: list[DependencyCause[Package, Version]]
) -> list[str]:
    """Report missing dependencies of the last root in a diagnostic trial."""
    roots = {root.package.name for root in provider.requirements}
    missing = provider.missing - roots
    if not missing or len(provider.origins) == 1:
        return sorted(missing)

    # One missing dependency can prove a conflict. Include the other
    # missing dependencies of that exact candidate, even if an earlier
    # request could use a different version.
    involved = {cause.package.name for cause in causes}
    children: dict[Package, set[Package]] = defaultdict(set)
    for (parent, version), dependencies in provider.dependencies.items():
        children[parent].update(dependencies)
        if any(
            cause.parent == parent
            and cause.parent_range is not None
            and version in cause.parent_range
            for cause in causes
        ):
            involved.update(child.name for child in dependencies)

    # Other branches can also be missing dependencies. Report those
    # reached only from the new request, excluding unrelated backtracking.
    origins = dependency_origins(provider.origins, children.__getitem__)
    rejected = next(reversed(provider.origins))
    specific = {
        package.name for package, labels in origins.items() if labels == [rejected]
    }
    return sorted(missing & (involved | specific))


def _result(provider: Provider, solution: Solution[Package, Version]) -> Resolution:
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
    origins = dependency_origins(provider.origins, children.__getitem__)

    for package, version in solution.pins.items():
        if package.extra or package.release is not None or package.runtime is not None:
            continue

        name = package.name
        file = provider.selected_file(package, solution)
        if file is None or (isinstance(file, LockedCandidate) and file.installed):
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
            result.lockfile_packages.append(file.metadata())
        result.requested_by[name] = origins[package]

    return result
