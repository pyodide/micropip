"""
PEP 751 (``pylock.toml``) lock file parsing and package selection.
"""

import logging
import tomllib
from collections.abc import Mapping, Sequence
from typing import cast
from urllib.parse import urlparse

from ._compat import FetchOptions
from ._utils import parse_wheel_filename, sys_tags
from ._vendored.packaging.src.packaging.markers import Environment, default_environment
from ._vendored.packaging.src.packaging.pylock import (
    Package,
    PackageSdist,
    PackageWheel,
    Pylock,
)
from ._vendored.packaging.src.packaging.tags import Tag
from ._vendored.packaging.src.packaging.version import InvalidVersion, Version
from .resolution import Resolution
from .wheelinfo import WheelInfo

logger = logging.getLogger("micropip")


def _versions_equal(installed_version: str, target_version: Version) -> bool:
    try:
        return Version(installed_version) == target_version
    except InvalidVersion:
        return installed_version == str(target_version)


def _wheel_from_pylock(package: Package, artifact: object) -> WheelInfo:
    if isinstance(artifact, PackageSdist):
        raise ValueError(
            f"No compatible wheel found for '{package.name}' in lock file "
            "(only a source distribution is available; micropip cannot build from source)."
        )
    if not isinstance(artifact, PackageWheel):
        raise ValueError(
            f"Unsupported package source for '{package.name}' in lock file: "
            "micropip only supports installing wheels."
        )
    if not artifact.url:
        raise ValueError(
            f"Wheel '{artifact.filename}' for package '{package.name}' has no 'url'; "
            "local 'path' entries are not supported by micropip."
        )

    filename = artifact.filename
    name, version, build, wheel_tags = parse_wheel_filename(filename)
    return WheelInfo(
        name=name,
        version=version,
        filename=filename,
        build=build,
        tags=wheel_tags,
        url=artifact.url,
        parsed_url=urlparse(artifact.url),
        sha256=artifact.hashes.get("sha256"),
        size=artifact.size,
        hashes=dict(artifact.hashes),
        _source=artifact.url,
    )


def resolve_pylock(
    content: str | bytes,
    *,
    environment: Mapping[str, str] | None = None,
    tags: Sequence[Tag] | None = None,
    installed: Mapping[str, str] | None = None,
    reinstall: bool = False,
    fetch_options: FetchOptions | None = None,
) -> Resolution:
    """Parse a PEP 751 ``pylock.toml`` document and select wheels to install.

    No dependency resolution is performed: the lock file is treated as the
    single source of truth, and only compatible wheels listed in it are
    selected.
    """
    text = content.decode("utf-8") if isinstance(content, bytes) else content
    data = tomllib.loads(text)
    pylock = Pylock.from_dict(data)

    env: Environment | None = None
    if environment is not None:
        env = cast(Environment, {**default_environment(), **environment})

    selected_tags = tags if tags is not None else sys_tags()

    wheels: list[WheelInfo] = []
    for package, artifact in pylock.select(environment=env, tags=selected_tags):
        wheel = _wheel_from_pylock(package, artifact)

        if installed is not None and (installed_ver := installed.get(package.name)):
            if _versions_equal(installed_ver, wheel.version):
                logger.info(
                    "Requirement already satisfied: %s==%s",
                    package.name,
                    installed_ver,
                )
                continue
            if not reinstall:
                raise ValueError(
                    f"Lock file requires {package.name}=={wheel.version}, "
                    f"but {package.name}=={installed_ver} is already installed. "
                    "If you want to reinstall the package with a different version, "
                    "use micropip.sync(..., reinstall=True) to force reinstall, "
                    "or micropip.uninstall(...) to uninstall the package first."
                )

        wheels.append(wheel)

    return Resolution(
        wheels=wheels,
        lockfile_packages=[],
        reinstall=reinstall,
        fetch_options=fetch_options or FetchOptions(),
    )
