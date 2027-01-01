import asyncio
import logging
import warnings
from abc import ABC, abstractmethod
from collections.abc import Iterable
from contextvars import ContextVar
from dataclasses import replace
from typing import cast, override
from urllib.parse import urlparse

from . import package_index
from ._compat import CompatibilityLayer, FetchResponse
from ._installed import InstalledPackages
from ._utils import (
    check_compatible,
    constrain_requirement,
    validate_constraints,
)
from ._vendored.packaging.src.packaging.markers import default_environment
from ._vendored.packaging.src.packaging.requirements import (
    InvalidRequirement,
    Requirement,
)
from ._vendored.packaging.src.packaging.utils import canonicalize_name
from ._vendored.packaging.src.packaging.version import Version
from .constants import FAQ_URLS, YANKED_WARNING_MESSAGE
from .package import PackageMetadata
from .package_index import IndexResponse, ProjectInfo, ProjectPage
from .resolution import Resolution, ResolveRequest, UnsatisfiedRequirement
from .sources import IndexSource, LockFileSource, Source, ordered_sources, to_source
from .wheelinfo import WheelInfo

logger = logging.getLogger("micropip")

_VCS_URL_PREFIXES = ("git+", "hg+", "svn+", "bzr+")


def parse_requirement(text: str) -> Requirement | None:
    """Parse a named requirement, returning None for a bare wheel URL."""
    if text.startswith(_VCS_URL_PREFIXES):
        raise ValueError(
            f"Cannot install {text!r}: micropip only installs prebuilt wheels "
            "and does not support installing from a VCS URL "
            "(git+, hg+, svn+, bzr+). Provide a URL pointing to a wheel "
            "or a package name available on a configured index."
        )

    try:
        req = Requirement(text)
    except InvalidRequirement:
        if urlparse(text).path.endswith(".whl"):
            return None

        raise

    # A relative wheel filename is also a valid project name.
    if req.name.endswith(".whl") and req.name == text.strip():
        return None

    return req


def _is_lockfile_entry(entry: "str | Source") -> bool:
    return entry == package_index.PYODIDE or isinstance(entry, LockFileSource)


# The top-level requirement (as passed to resolve()) that the requirement
# being resolved comes from. Set per top-level requirement in resolve(); the
# tasks spawned while resolving it inherit it.
_current_root: ContextVar[str | None] = ContextVar("_current_root", default=None)

# The package (canonicalized name) whose dependency is being resolved, or None
# for a top-level requirement. Set per dependency in gather_requirements().
_current_parent: ContextVar[str | None] = ContextVar("_current_parent", default=None)


class BaseResolver(ABC):
    """Request settings and download hooks shared by micropip's resolvers."""

    def __init__(
        self,
        compat_layer: CompatibilityLayer,
        request: ResolveRequest | None = None,
    ) -> None:
        if request is None:
            request = ResolveRequest()

        self.compat_layer = compat_layer
        self.request = request

        self.installed = (
            InstalledPackages(compat_layer)
            if request.installed is None
            else request.installed
        )

        # Packaging returns a fresh, string-valued TypedDict. The legacy
        # resolver can add an extra without mutating the caller's environment.
        self.ctx = (
            cast(dict[str, str], default_environment())
            if request.environment is None
            else request.environment.copy()
        )
        self.constrained_reqs, messages = validate_constraints(
            self.request.constraints, self.ctx
        )

        if self.request.verbose and messages:
            for constraint, msg in messages.items():
                logger.info("Resolver: constraint %s discarded: %s", constraint, msg)

    @abstractmethod
    async def resolve(self) -> Resolution:
        """Build an installation plan for this request."""

    def installed_version(self, name: str) -> str | None:
        """The installed version of ``name`` (a canonicalized name), if any."""
        return self.installed.get(name)

    async def find_project(
        self, name: str, sources: Iterable[Source]
    ) -> ProjectPage | IndexResponse | None:
        """Use the first source in a group that lists the project."""
        page: ProjectPage | IndexResponse | None
        for source in sources:
            # Only the standard index can defer parsing until the resolver
            # knows which files it needs. Subclasses can supply their own pages.
            if type(source) is IndexSource:
                page = await source.fetch_project(name, self.fetch)
            else:
                page = await source.get_project(name, self.fetch)

            if page is not None:
                return page

            logger.debug(
                "Package %r not found in %r, trying the next source.", name, source
            )

        return None

    async def fetch(
        self, url: str, headers: dict[str, str] | None = None
    ) -> FetchResponse:
        """
        Fetch ``url`` through the compatibility layer with ``request.fetch_options``.

        Headers in ``request.fetch_options`` take precedence over ``headers``.
        Passed to :py:meth:`~micropip.sources.Source.get_project`.
        """
        options = replace(
            self.request.fetch_options,
            headers={**(headers or {}), **self.request.fetch_options.headers},
        )
        return await self.compat_layer.fetch(url, options)

    async def download_wheel(self, wheel: WheelInfo) -> None:
        """Download ``wheel`` (and its metadata, if not downloaded yet)."""
        if wheel.downloaded:
            return

        logger.info("  Downloading %s", wheel.filename)
        try:
            data = await self.fetch_bytes(wheel.url, wheel)
        except FileNotFoundError:
            if wheel.fallback_url is None:
                raise

            data = await self.fetch_bytes(wheel.fallback_url, wheel)

        wheel.set_data(data)

    async def download_wheel_metadata(self, wheel: WheelInfo) -> None:
        """Download the metadata of ``wheel`` separately (PEP 658), if the index provides it."""
        if not wheel.pep658_metadata_available():
            return

        wheel.set_pep658_metadata(await self.fetch_bytes(wheel.metadata_url, wheel))

    async def try_metadata(self, wheel: WheelInfo) -> bool:
        """Try separate metadata before downloading a wheel. Checksum errors propagate."""
        if not wheel.pep658_metadata_available():
            return False

        try:
            await self.download_wheel_metadata(wheel)
        except (OSError, ValueError) as error:
            # The compatibility layer reports CORS failures as ValueError.
            logger.debug("Could not fetch metadata for %s: %r", wheel.filename, error)
            return False

        return True

    async def fetch_bytes(self, url: str, wheel: WheelInfo) -> bytes:
        """Fetch ``url``, a file that belongs to ``wheel``."""
        response = await self.compat_layer.fetch(url, self.request.fetch_options)
        return response.content


class Resolver(BaseResolver):
    """
    The earlier resolver keeps the first version it selects for each package.
    It warns about conflicting requirements and records them in
    :py:attr:`~micropip.resolution.Resolution.unsatisfied`. The default
    :py:class:`~micropip.nab.NabResolver` tries other versions instead.

    A resolver is created for each request, and :meth:`resolve` is called once::

        resolution = await Resolver(compat_layer, request).resolve()

    To use a different resolver, set :py:attr:`micropip.Client.resolver` to a
    factory with the same arguments as the constructor, returning an object
    with :meth:`resolve`: a subclass, or e.g. ``functools.partial(MyResolver,
    setting=...)`` to pass settings to a subclass's ``__init__``.

    All access to the network goes through ``compat_layer``. Subclasses can
    override methods such as :meth:`query_package`, :meth:`find_wheel`,
    :meth:`~micropip.resolver.BaseResolver.download_wheel` or
    :meth:`~micropip.resolver.BaseResolver.fetch_bytes` to customize how
    packages are found and fetched.
    """

    def __init__(
        self,
        compat_layer: CompatibilityLayer,
        request: ResolveRequest | None = None,
    ) -> None:
        super().__init__(compat_layer, request)

        self.ctx_extras: list[dict[str, str]] = []
        self.locked: dict[str, PackageMetadata] = {}
        self.wheels: list[WheelInfo] = []
        self.pyodide_packages: list[PackageMetadata] = []
        self.failed: list[Requirement] = []
        self.requested_by: dict[str, list[str]] = {}
        self.unsatisfied: list[UnsatisfiedRequirement] = []

    @override
    async def resolve(self) -> Resolution:
        """
        Resolve the requirements of the request.

        With ``keep_going=False`` (the default), raises ``ValueError`` for the
        first requirement that can't be resolved. With ``keep_going=True``, such
        requirements are listed in :py:attr:`Resolution.failed
        <micropip.resolution.Resolution.failed>`.
        """

        async def resolve_root(requirement: str) -> None:
            _current_root.set(requirement)
            await self.add_requirement(requirement)

        await asyncio.gather(*(resolve_root(r) for r in self.request.requirements))

        names = {canonicalize_name(w.name) for w in self.wheels} | {
            canonicalize_name(p.name) for p in self.pyodide_packages
        }
        return Resolution(
            wheels=self.wheels,
            lockfile_packages=self.pyodide_packages,
            failed=self.failed,
            reinstall=self.request.reinstall,
            fetch_options=self.request.fetch_options,
            unsatisfied=self.unsatisfied,
            requested_by={
                name: roots
                for name, roots in self.requested_by.items()
                if name in names
            },
        )

    def _record_requested_by(self, name: str) -> None:
        """Record that ``name`` is needed by the current top-level requirement."""
        root = _current_root.get()
        if root is None:
            return
        roots = self.requested_by.setdefault(canonicalize_name(name), [])
        if root not in roots:
            roots.append(root)

    async def gather_requirements(
        self,
        requirements: list[str] | list[Requirement],
        parent: str | None = None,
    ) -> None:
        """Add ``requirements``, the dependencies of the package ``parent``."""

        async def add_dependency(requirement: str | Requirement) -> None:
            # Each gathered coroutine runs in its own task, with a copy of the context
            _current_parent.set(parent)
            await self.add_requirement(requirement)

        await asyncio.gather(*(add_dependency(r) for r in requirements))

    async def add_requirement(self, req: str | Requirement) -> None:
        if isinstance(req, Requirement):
            return await self.add_requirement_inner(req)

        parsed = parse_requirement(req)
        if parsed is None:
            return await self.add_requirement_from_url(req)

        await self.add_requirement_inner(
            constrain_requirement(parsed, self.constrained_reqs)
        )

    async def add_requirement_from_url(
        self, req: str, extras: set[str] | None = None
    ) -> None:
        wheel = WheelInfo.from_url(req)
        check_compatible(wheel.filename)
        if wheel.name in self.locked:
            self._record_requested_by(wheel.name)
            selected = self.locked[wheel.name].version
            if wheel.version != Version(selected):
                self._record_unsatisfied(
                    Requirement(f"{wheel.name}=={wheel.version}"), selected
                )
            return
        return await self.add_wheel(wheel, extras=extras or set(), specifier="")

    def check_version_satisfied(
        self, req: Requirement, *, allow_reinstall: bool = False
    ) -> tuple[bool, str]:
        """
        Check if a version of the package that satisfies the requirement is
        already selected in this resolution, or installed.
        Returns True if the requirement is satisfied, False otherwise.

        Parameters
        ----------
        req
            The requirement to check.

        allow_reinstall
            If False, this function will raise exception if the package is already installed
            and the installed version does not satisfy the requirement.

        If another version of the package is already selected in this
        resolution, it is kept (with a warning), whatever ``allow_reinstall``
        is: one resolution never installs two versions of a package.
        """
        if req.name in self.locked:
            ver = self.locked[req.name].version
            # A named direct reference has an empty specifier. Its wheel
            # filename supplies the requested version.
            if req.url:
                matches = WheelInfo.from_url(req.url).version == Version(ver)
            else:
                matches = req.specifier.contains(ver, prereleases=True)
            if not matches:
                self._record_unsatisfied(req, ver)
            return True, ver

        installed = self.installed_version(req.name)

        if not installed:
            return False, ""

        if req.specifier.contains(installed, prereleases=True):
            # installed version matches, nothing to do
            return True, installed

        if allow_reinstall:
            return False, ""
        else:
            raise ValueError(
                f"Requested '{req}', "
                f"but {req.name}=={installed} is already installed. "
                "If you want to reinstall the package with a different version, "
                "use micropip.install(..., reinstall=True) to force reinstall, "
                "or micropip.uninstall(...) to uninstall the package first."
            )

    def _record_unsatisfied(self, req: Requirement, selected: str) -> None:
        # The resolver doesn't backtrack. Keep the first version and report
        # the conflict both in the log and in Resolution.unsatisfied.
        parent = _current_parent.get()
        root = _current_root.get()
        needed_by = parent or root
        logger.warning(
            "'%s'%s is not satisfied by %s==%s, which was selected for "
            "another requirement; keeping %s==%s. If this causes problems, "
            "pin a version of %s that satisfies all requirements.",
            req,
            f" (needed by '{needed_by}')" if needed_by else "",
            req.name,
            selected,
            req.name,
            selected,
            req.name,
        )
        conflict = UnsatisfiedRequirement(
            # A copy: the requirement objects are modified while resolving
            requirement=Requirement(str(req)),
            selected=selected,
            required_by=parent,
            root=root,
        )
        if conflict not in self.unsatisfied:
            self.unsatisfied.append(conflict)

    async def add_requirement_inner(
        self,
        req: Requirement,
    ) -> None:
        """Add a requirement to the resolution.

        See PEP 508 for a description of the requirements.
        https://www.python.org/dev/peps/pep-0508
        """
        # add [extras] first, as constraints will never add them
        for e in req.extras:
            self.ctx_extras.append({"extra": e})

        req = constrain_requirement(req, self.constrained_reqs)

        if self.request.pre:
            req.specifier.prereleases = True

        if req.marker:
            # handle environment markers
            # https://www.python.org/dev/peps/pep-0508/#environment-markers

            # For a requirement being installed as part of an optional feature
            # via the extra specifier, the evaluation of the marker requires
            # the extra key in self.ctx to have the value specified in the
            # primary requirement.

            # The req.extras attribute is only set for the primary requirement
            # and hence has to be available during the evaluation of the
            # dependencies. Thus, we use the self.ctx_extras attribute above to
            # store all the extra values we come across during the resolution and
            # attempt the marker evaluation for all of these values. If any of the
            # evaluations return true we include the dependency.

            def eval_marker(e: dict[str, str]) -> bool:
                self.ctx.update(e)
                return req.marker.evaluate(self.ctx)

            self.ctx.update({"extra": ""})
            # The current package may have been brought into the resolution
            # without any of the optional requirement specification, but has
            # another marker, such as implementation_name. In this scenario,
            # self.ctx_extras is empty and hence the eval_marker() function
            # will not be called at all.
            if not req.marker.evaluate(self.ctx) and not any(
                eval_marker(e) for e in self.ctx_extras
            ):
                return

        # Is some version of this package is already installed?
        req.name = canonicalize_name(req.name)
        self._record_requested_by(req.name)

        satisfied, ver = self.check_version_satisfied(
            req, allow_reinstall=self.request.reinstall
        )

        if satisfied:
            logger.info("Requirement already satisfied: %s (%s)", req, ver)
            return

        if req.url:
            # custom download location, for instance, micropip.install("pkg @ https://example.com/pkg-1.0.0-py3-none-any.whl")
            # in this case, we don't need to search the index_urls or pyodide lock file.
            return await self.add_requirement_from_url(req.url, extras=req.extras)

        try:
            await self._add_requirement_from_sources(req)
        except ValueError:
            self.failed.append(req)
            if not self.request.keep_going:
                raise

    async def _add_requirement_from_sources(self, req: Requirement) -> None:
        """
        Search the sources from :py:func:`~micropip.sources.ordered_sources` in
        order and add the requirement from the first one that has a matching
        package. Raise ``ValueError`` if none of them has it.
        """
        error: ValueError | None = None
        for item in ordered_sources(self.request.index_urls):
            if isinstance(item, LockFileSource):
                if await self._add_requirement_from_pyodide_lock(req):
                    logger.debug("Resolver: package found in lock file: %r", req)
                    return
                logger.debug("Resolver: package %r not found in lock file", req)
                continue

            try:
                await self._add_requirement_from_package_index(req, list(item))
                return
            except ValueError as e:
                logger.debug("Resolver: package %r not found in %r", req, item)
                error = e

        if error is not None:
            raise error

        raise ValueError(
            f"Can't find a package that satisfies '{req}' in the Pyodide lock file. "
            "Add a package index to index_urls to look for it there as well."
        )

    async def _add_requirement_from_pyodide_lock(self, req: Requirement) -> bool:
        """
        Find requirement from pyodide-lock.json. If the requirement is found,
        add it to the package list and return True. Otherwise, return False.
        """
        lockfile = self.compat_layer.lockfile
        if lockfile is None:
            return False

        locked_package = lockfile.get(req.name)
        if locked_package and req.specifier.contains(
            locked_package.version, prereleases=True
        ):
            # Another branch may have selected the package in the meantime
            satisfied, _ = self.check_version_satisfied(
                req, allow_reinstall=self.request.reinstall
            )
            if satisfied:
                return True

            metadata = PackageMetadata(
                name=req.name, version=locked_package.version, source="pyodide"
            )
            # Record the selection, so other requirements for the same package
            # see it (it used to be added again for each one)
            self.locked[req.name] = metadata
            self.pyodide_packages.append(metadata)
            if self.request.constraints and locked_package.requires:
                await self.gather_requirements(locked_package.requires, req.name)
            return True

        return False

    async def _add_requirement_from_package_index(
        self, req: Requirement, index_urls: "list[str | Source] | None" = None
    ):
        """Find requirement from package index.

        If the requirement is found, add it to the package list.
        """
        metadata = await self.query_package(req.name, index_urls)

        logger.debug("Resolver: got metadata %r for requirement %r", metadata, req)

        wheel = self.find_wheel(metadata, req)

        logger.debug("Resolver: Selected wheel: %r", wheel)

        if wheel.yanked:
            yanked_reason = wheel.yanked_reason if wheel.yanked_reason else "None"
            logger.info(
                YANKED_WARNING_MESSAGE,
                wheel.name,
                str(wheel.version),
                wheel.url,
                yanked_reason,
            )

        # Maybe while we were querying the index some other branch
        # added the wheel?
        satisfied, ver = self.check_version_satisfied(
            req, allow_reinstall=self.request.reinstall
        )
        if satisfied:
            logger.info("Requirement already satisfied: %s (%s)", req, ver)
            return

        await self.add_wheel(wheel, req.extras, specifier=str(req.specifier))

    async def add_wheel(
        self,
        wheel: WheelInfo,
        extras: set[str],
        *,
        specifier: str = "",
    ) -> None:
        """
        Add a wheel and its dependencies to the resolution.

        Only the wheel's metadata is fetched (PEP 658) when the index provides
        it. Otherwise the wheel itself is downloaded to read its metadata, and
        kept, so it isn't downloaded again when it is installed. With
        ``deps=False``, nothing is downloaded here.

        Parameters
        ----------
        wheel
            The wheel to add.

        extras
            Markers for optional dependencies.
            For example, `micropip.install("pkg[test]")`
            will pass `{"test"}` as the extras argument.

        specifier
            Requirement specifier, used only for logging.
            For example, `micropip.install("pkg>=1.0.0,!=2.0.0")`
            will pass `>=1.0.0,!=2.0.0` as the specifier argument.
        """
        normalized_name = canonicalize_name(wheel.name)
        self._record_requested_by(normalized_name)
        self.locked[normalized_name] = PackageMetadata(
            name=wheel.name,
            version=str(wheel.version),
        )

        logger.info("Collecting %s%s", wheel.name, specifier)

        if self.request.deps:
            if not await self.try_metadata(wheel):
                await self.download_wheel(wheel)

            await self.gather_requirements(wheel.requires(extras), normalized_name)

        self.wheels.append(wheel)

    async def query_package(
        self, name: str, index_urls: "list[str | Source] | str | None" = None
    ) -> ProjectInfo:
        """
        Look up the package ``name`` in the sources in ``index_urls``.

        The sources are tried in order, and the first one that has the package
        is used. Raises ``ValueError`` if no source has the package.
        If ``index_urls`` is not given, ``request.index_urls`` is used.
        The lock file (``"PYODIDE"``) is skipped.
        """
        if index_urls is None:
            index_urls = self.request.index_urls
        if isinstance(index_urls, str):
            index_urls = [index_urls]

        sources = (
            to_source(entry) for entry in index_urls if not _is_lockfile_entry(entry)
        )
        page = await self.find_project(name, sources)
        if isinstance(page, IndexResponse):
            page = page.project_page()
        if page is not None:
            return ProjectInfo.from_project_page(page)

        raise ValueError(
            f"Can't fetch metadata for '{name}'. "
            "Please make sure you have entered a correct package name "
            "and correctly specified index_urls (if you changed them)."
        )

    def find_wheel(self, metadata: ProjectInfo, req: Requirement) -> WheelInfo:
        """Select the wheel to install for ``req`` from the project ``metadata``."""
        return find_wheel(metadata, req)


def find_wheel(metadata: ProjectInfo, req: Requirement) -> WheelInfo:
    """Parse metadata to find the latest version of pure python wheel.
    Parameters
    ----------
    metadata : ProjectInfo
    req : Requirement

    Returns
    -------
    wheel : WheelInfo
    """

    releases = metadata.releases

    candidate_versions = sorted(
        req.specifier.filter(releases),
        reverse=True,
    )

    yanked_versions: list[list[WheelInfo]] = []

    for ver in candidate_versions:
        if ver not in releases:
            warnings.warn(
                f"The package '{metadata.name}' contains an invalid version: '{ver}'. This version will be skipped",
                stacklevel=1,
            )
            continue

        wheels = list(releases[ver])

        # If the version is yanked, put it in the end of the candidate list.
        # If we can't find a wheel that satisfies the requirement,
        # install the yanked version as a last resort.
        # when the version is yanked, all wheels are yanked, so we can check only the first wheel.
        yanked = wheels and wheels[0].yanked
        if yanked:
            yanked_versions.append(wheels)
            continue

        best_wheel = _find_best_wheel(wheels)

        if best_wheel is not None:
            return best_wheel

    for wheels in yanked_versions:
        best_wheel = _find_best_wheel(wheels)

        if best_wheel is not None:
            return best_wheel

    raise ValueError(
        f"Can't find a pure Python 3 wheel for '{req}'.\n"
        f"See: {FAQ_URLS['cant_find_wheel']}\n"
        "You can use `await micropip.install(..., keep_going=True)` "
        "to get a list of all packages with missing wheels."
    )


def _find_best_wheel(wheels: Iterable[WheelInfo]) -> WheelInfo | None:
    best_wheel = None
    best_tag_index = float("infinity")
    for wheel in wheels:
        tag_index = wheel.best_tag_index
        if tag_index is not None and tag_index < best_tag_index:
            best_wheel = wheel
            best_tag_index = tag_index

    return best_wheel
