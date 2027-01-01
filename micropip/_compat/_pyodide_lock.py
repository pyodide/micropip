"""
Read wheel metadata and freeze installed packages for a Pyodide lock file.
"""

import importlib.metadata
import json
from collections.abc import Iterator
from copy import deepcopy
from functools import cache
from importlib.metadata import Distribution
from pathlib import Path
from pkgutil import get_data
from typing import Any
from urllib.parse import quote, unquote, urljoin, urlparse, urlunsplit

from .._utils import get_dist_info
from .._vendored.packaging.src.packaging.requirements import Requirement
from .._vendored.packaging.src.packaging.utils import (
    InvalidWheelFilename,
    canonicalize_name,
)
from ..metadata import WheelHeaders
from ..wheelinfo import WheelInfo
from .compatibility_layer import LockedPackage


@cache
def runtime_data(resource: str) -> dict[str, list[str]]:
    """Map each wheel digest to its filename and dependency headers."""
    data = get_data(__name__.rpartition(".")[0], resource)
    if data is None:
        raise FileNotFoundError(resource)

    builds = json.loads(data)["wheels"]
    return {digest: record for record, digests in builds for digest in digests}


def _wheel_data(resource: str, filename: str, digest: str) -> list[str] | None:
    # A different build of the same release can have different dependencies.
    record = runtime_data(resource).get(digest)
    if record is not None and record[0] == filename:
        return record[1:]

    return None


def _custom_metadata(package: dict[str, Any], filename: str) -> bytes | None:
    """Only trust the lock's metadata for the exact build it describes."""
    tools = package.get("tool")
    record = tools.get("micropip") if isinstance(tools, dict) else None
    if not isinstance(record, dict):
        return None

    metadata = record.get("metadata")
    if (
        isinstance(metadata, str)
        and package.get("sha256")
        and record.get("sha256") == package["sha256"]
        and record.get("file_name") == filename
    ):
        return metadata.encode()

    return None


def locked_package(name: str, package: dict[str, Any]) -> LockedPackage:
    requires = list(package.get("depends", []))

    filename = package.get("file_name", "")
    if "/" in filename:
        # freeze() expands relative filenames into absolute URLs.
        filename = unquote(urlparse(filename).path.rsplit("/", 1)[-1])

    metadata = _custom_metadata(package, filename)
    if metadata is not None:
        requires.extend(WheelHeaders(metadata).requires_dist)
    else:
        # A runtime recipe can omit requirements from its wheel.
        missing = _wheel_data(
            "pyodide-dependencies.json", filename, package.get("sha256", "")
        )
        if missing is not None:
            requires.extend(missing)

    return LockedPackage(name=name, version=str(package["version"]), requires=requires)


def locked_wheel(package: dict[str, Any], base_url: str | None) -> WheelInfo | None:
    """Describe the wheel as served by this runtime, including any local metadata."""
    base = base_url or ""
    filename = package["file_name"]

    if (base or filename).startswith("/") and not urlparse(filename).scheme:
        # Quote the whole Node path so '#' and '?' stay in the directory name.
        # Path.as_uri() would load urllib.request on Python 3.14.
        path = Path(base) / filename
        url = urlunsplit(("file", "", quote(str(path)), "", ""))
    else:
        url = urljoin(base, filename)

    try:
        wheel = WheelInfo.from_url(url)
    except InvalidWheelFilename:
        # A runtime resource may use a URL without a wheel filename.
        return None

    wheel.sha256 = package["sha256"]

    metadata = _custom_metadata(package, wheel.filename)
    if metadata is not None:
        wheel.set_pep658_metadata(metadata)
    else:
        headers = _wheel_data(
            "pyodide-metadata.json", wheel.filename, package["sha256"]
        )
        if headers is not None:
            wheel.set_pep658_metadata("\n".join(headers).encode())

    return wheel


def freeze_lockfile(
    lockfile_packages: dict[str, dict[str, Any]],
    lockfile_info: dict[str, Any],
    lockfile_base_url: str | None = None,
) -> str:
    """
    Return a ``pyodide-lock.json`` that contains the packages of the given
    Pyodide lock file and the packages installed with micropip.
    """
    return json.dumps(freeze_data(lockfile_packages, lockfile_info, lockfile_base_url))


def freeze_data(
    lockfile_packages: dict[str, dict[str, Any]],
    lockfile_info: dict[str, Any],
    lockfile_base_url: str | None = None,
) -> dict[str, Any]:
    packages = deepcopy(lockfile_packages)
    packages.update(load_pip_packages(lockfile_packages))
    if lockfile_base_url is not None:
        # Override the base URL for the packages
        override_base_url(packages, lockfile_base_url)

    # Sort
    packages = dict(sorted(packages.items()))
    return {
        "info": lockfile_info,
        "packages": packages,
    }


def override_base_url(
    lockfile_packages: dict[str, dict[str, Any]],
    lockfile_base_url: str,
):
    """
    Updates the relative URLs in the lockfile packages to absolute URLs by appending the base URL.
    This assures that when the generated lockfile is deployed separately from the packages,
    the URLs will still point to the correct location.
    """
    for pkg in lockfile_packages.values():
        pkg["file_name"] = urljoin(lockfile_base_url, pkg["file_name"])


def load_pip_packages(
    lockfile_packages: dict[str, dict[str, Any]],
) -> Iterator[tuple[str, dict[str, Any]]]:
    distributions = importlib.metadata.distributions()
    pip_packages = [load_pip_package(dist, lockfile_packages) for dist in distributions]

    return (package_item(pkg) for pkg in pip_packages if is_valid(pkg))


def package_item(entry: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    return canonicalize_name(entry["name"]), entry


def is_valid(entry: dict[str, Any]) -> bool:
    return entry["file_name"] is not None


def load_pip_package(
    dist: importlib.metadata.Distribution,
    lockfile_packages: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    name = dist.name
    version = dist.version
    url = dist.read_text("PYODIDE_URL")
    sha256 = dist.read_text("PYODIDE_SHA256")
    imports = (dist.read_text("top_level.txt") or "").split()
    requires = dist.read_text("PYODIDE_REQUIRES")
    if not requires:
        fix_package_dependencies(name, lockfile_packages)
        requires = dist.read_text("PYODIDE_REQUIRES")
    depends = json.loads(requires or "[]")

    return dict(
        name=name,
        version=version,
        file_name=url,
        install_dir="site",
        sha256=sha256,
        imports=imports,
        depends=depends,
    )


def fix_package_dependencies(
    package_name: str,
    lockfile_packages: dict[str, dict[str, Any]] | None = None,
    *,
    extras: list[str | None] | None = None,
) -> None:
    """Check and fix the list of dependencies for this package

    If you have manually installed a package and dependencies from wheels,
    the dependencies will not be correctly setup in the package list
    or the pyodide lockfile generated by freezing. This method checks
    if the dependencies are correctly set in the package list and will
    add missing dependencies.

    Parameters
    ----------
    package_name (string):
        The name of the package to check.

    lockfile_packages (dict):
        The lockfile packages to check against.

    extras (list):
        List of extras for this package.

    """
    if lockfile_packages and package_name in lockfile_packages:
        # don't check things that are in original repository
        return

    try:
        dist = Distribution.from_name(package_name)
    except importlib.metadata.PackageNotFoundError:
        # The package is not installed (e.g. a dependency skipped with
        # deps=False), so there is nothing to fix.
        return

    package_requires = dist.requires
    if package_requires is None:
        # no dependencies - we're good to go
        return

    url = dist.read_text("PYODIDE_URL")

    # If it wasn't installed with micropip / pyodide, then we
    # can't do anything with it.
    if url is None:
        return

    # Get current list of pyodide requirements
    requires = dist.read_text("PYODIDE_REQUIRES")

    if requires:
        depends = json.loads(requires)
    else:
        depends = []

    if extras is None:
        extras = [None]
    else:
        extras = extras + [None]
    for r in package_requires:
        req = Requirement(r)
        req_extras = req.extras
        req_marker = req.marker
        req_name = canonicalize_name(req.name)
        needs_requirement = False
        if req_marker is not None:
            for e in extras:
                if req_marker.evaluate(None if e is None else {"extra": e}):
                    needs_requirement = True
                    break
        else:
            needs_requirement = True

        if needs_requirement:
            fix_package_dependencies(req_name, extras=list(req_extras))

            if req_name not in depends:
                depends.append(req_name)

    # write updated depends to PYODIDE_DEPENDS
    (get_dist_info(dist) / "PYODIDE_REQUIRES").write_text(
        json.dumps(sorted(x for x in depends))
    )
