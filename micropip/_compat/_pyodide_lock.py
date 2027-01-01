"""
Read wheel metadata and freeze installed packages for a Pyodide lock file.
"""

import importlib.metadata
import json
from functools import cache
from pathlib import Path
from pkgutil import get_data
from typing import Any
from urllib.parse import quote, unquote, urljoin, urlparse, urlunsplit

from .._installed import DEFAULT_CHANNEL, installed_metadata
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


def _additional_requirements(
    package: dict[str, Any], installed_requires: list[str] | None = None
) -> list[str]:
    filename = package.get("file_name", "")
    if "/" in filename:
        # freeze() expands relative filenames into absolute URLs.
        filename = unquote(urlparse(filename).path.rsplit("/", 1)[-1])

    metadata = _custom_metadata(package, filename)
    if metadata is not None:
        return WheelHeaders(metadata).requires_dist

    # For a pure Python wheel with no listed dependencies the resolver reads
    # the wheel itself. At freeze time its headers are already installed.
    if (
        installed_requires is not None
        and not package.get("depends")
        and filename.endswith("-any.whl")
    ):
        return installed_requires

    return (
        _wheel_data("pyodide-dependencies.json", filename, package.get("sha256", ""))
        or []
    )


def locked_package(name: str, package: dict[str, Any]) -> LockedPackage:
    requires = [*package.get("depends", []), *_additional_requirements(package)]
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
    lockfile_base_url: str | None,
    loaded_packages: dict[str, str],
) -> str:
    """Include the installed wheels and their dependencies in a Pyodide lock."""
    # Freezing changes file URLs and dependency lists on the copy.
    packages = {
        name: {**entry, "depends": list(entry.get("depends", []))}
        for name, entry in lockfile_packages.items()
    }
    loaded = {
        canonicalize_name(name): source for name, source in loaded_packages.items()
    }
    runtime: dict[str, list[str]] = {}
    wheels: dict[str, list[str]] = {}

    for dist in importlib.metadata.distributions():
        project, version, declared = installed_metadata(dist)
        name = canonicalize_name(project)
        url = dist.read_text("PYODIDE_URL")
        if url is None:
            if name in lockfile_packages and loaded.get(name) == DEFAULT_CHANNEL:
                runtime[name] = _additional_requirements(packages[name], declared)
            continue

        if declared:
            wheels[name] = declared

        packages[name] = dict(
            name=project,
            version=version,
            file_name=url,
            install_dir="site",
            sha256=dist.read_text("PYODIDE_SHA256"),
            imports=(dist.read_text("top_level.txt") or "").split(),
            depends=json.loads(dist.read_text("PYODIDE_REQUIRES") or "[]"),
        )

    _complete_wheel_dependencies(packages, wheels)

    # On replay loadPackage follows only the names in depends. Add an edge
    # only when the dependency was loaded and has a file in the new lock.
    for parent, requirements in runtime.items():
        depends = packages[parent]["depends"]
        for req in map(Requirement, requirements):
            if req.marker and not req.marker.evaluate():
                continue

            child = canonicalize_name(req.name)
            if child in loaded and child in packages and child not in depends:
                depends.append(child)

    if lockfile_base_url is not None:
        override_base_url(packages, lockfile_base_url)

    return json.dumps(
        {"info": lockfile_info, "packages": dict(sorted(packages.items()))}
    )


def _complete_wheel_dependencies(
    packages: dict[str, dict[str, Any]], wheels: dict[str, list[str]]
) -> None:
    """Supply missing dependencies for wheels installed with deps=False."""
    # Each wheel has its base dependencies recorded or queued here.
    # Only extras can add work, even when dependencies form a cycle.
    pending = [(name, "") for name in wheels if not packages[name]["depends"]]
    seen = set()
    for name, extra in pending:
        if (name, extra) in seen:
            continue

        seen.add((name, extra))
        depends = set(packages[name]["depends"])
        for req in map(Requirement, wheels[name]):
            if req.marker and not req.marker.evaluate({"extra": extra}):
                continue

            child = canonicalize_name(req.name)
            depends.add(child)
            if child in wheels:
                pending.extend((child, key) for key in req.extras)

        packages[name]["depends"] = sorted(depends)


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
