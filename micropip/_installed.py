"""Lazy view of the distributions available to one resolution request."""

import importlib.metadata
from collections.abc import Iterator, Mapping
from functools import cached_property
from typing import override

from ._compat import CompatibilityLayer
from ._vendored.packaging.src.packaging.utils import canonicalize_name
from .metadata import WheelHeaders

# Pyodide uses this source for packages loaded through its lock file.
DEFAULT_CHANNEL = "default channel"


def _wheel_headers(dist: importlib.metadata.Distribution) -> WheelHeaders | None:
    # Custom finders can supply metadata without a wheel's METADATA file.
    if type(dist) is not importlib.metadata.PathDistribution:
        return None

    text = dist.read_text("METADATA")
    return WheelHeaders(text.encode()) if text is not None else None


def installed_metadata(
    dist: importlib.metadata.Distribution,
) -> tuple[str, str, list[str]]:
    """Read the name, version and requirements together when listing wheels."""
    headers = _wheel_headers(dist)
    if headers is not None and headers.name is not None and headers.version is not None:
        return headers.name, headers.version, headers.requires_dist

    return dist.name, dist.version, dist.requires or []


class InstalledPackages(Mapping[str, str]):
    """Look up wheel headers on demand. Only iteration scans the environment."""

    def __init__(self, compat: CompatibilityLayer | None = None) -> None:
        self._compat = compat
        self._versions: dict[str, str | None] = {}
        self._requires: dict[str, list[str]] = {}
        self._all: dict[str, str] | None = None

    @cached_property
    def _from_lockfile(self) -> set[str]:
        """Names loaded directly from the runtime lock."""
        if self._compat is None:
            return set()

        return {
            canonicalize_name(name)
            for name, source in self._compat.loaded_packages().items()
            if source == DEFAULT_CHANNEL
        }

    def loaded_from_lock(self, name: str, version: str) -> bool:
        # An index wheel can have the same version as a runtime build.
        return self.get(name) == version and name in self._from_lockfile

    def _read_version(self, name: str) -> str | None:
        try:
            dist = importlib.metadata.distribution(name)
        except importlib.metadata.PackageNotFoundError:
            return None

        headers = _wheel_headers(dist)
        if headers is not None and headers.version is not None:
            self._requires[name] = headers.requires_dist
            return headers.version

        return dist.version

    def requires(self, name: str) -> list[str]:
        if name not in self._requires:
            self._requires[name] = importlib.metadata.requires(name) or []
        return self._requires[name]

    @override
    def __getitem__(self, name: str) -> str:
        if self._all is not None:
            return self._all[name]

        if name not in self._versions:
            self._versions[name] = self._read_version(name)

        version = self._versions[name]
        if version is None:
            raise KeyError(name)

        return version

    @override
    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and self.get(name) is not None

    def _scan(self) -> dict[str, str]:
        if self._all is None:
            installed: dict[str, str] = {}
            for dist in importlib.metadata.distributions():
                name, version, _ = installed_metadata(dist)
                if name:
                    # Match importlib.metadata.version if several entries
                    # on sys.path provide the same distribution.
                    installed.setdefault(canonicalize_name(name), version)
            self._all = installed
        return self._all

    @override
    def __iter__(self) -> Iterator[str]:
        return iter(self._scan())

    @override
    def __len__(self) -> int:
        return len(self._scan())
