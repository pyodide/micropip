"""
This is a stripped down version of pip._vendor.pkg_resources.DistInfoDistribution
"""

import re
import zipfile
from collections.abc import Iterable
from pathlib import Path

from ._vendored.packaging.src.packaging.markers import Marker, prepare_environment
from ._vendored.packaging.src.packaging.requirements import (
    InvalidRequirement,
    Requirement,
)
from ._vendored.packaging.src.packaging.utils import canonicalize_name


def safe_name(name):
    """Convert an arbitrary string to a standard distribution name

    Any runs of non-alphanumeric/. characters are replaced with a single '-'.
    """
    return re.sub("[^A-Za-z0-9.]+", "-", name)


# Vendored from pip
class UnsupportedWheel(Exception):
    """Unsupported wheel."""


def wheel_dist_info_dir(source: zipfile.ZipFile, name: str) -> str:
    """Returns the name of the contained .dist-info directory.
    Raises UnsupportedWheel if not found, >1 found, or it doesn't match the
    provided name.
    """
    # Zip file path separators must be /
    subdirs = {p.split("/", 1)[0] for p in source.namelist()}

    info_dirs = [s for s in subdirs if s.endswith(".dist-info")]

    if not info_dirs:
        raise UnsupportedWheel(f".dist-info directory not found in wheel {name!r}")

    if len(info_dirs) > 1:
        raise UnsupportedWheel(
            "multiple .dist-info directories found in wheel {!r}: {}".format(
                name, ", ".join(info_dirs)
            )
        )

    info_dir = info_dirs[0]

    info_dir_name = canonicalize_name(info_dir)
    canonical_name = canonicalize_name(name)
    if not info_dir_name.startswith(canonical_name):
        raise UnsupportedWheel(
            f".dist-info directory {info_dir!r} does not start with {canonical_name!r}"
        )

    return info_dir


class UnknownExtra(KeyError):
    """A wheel does not provide the requested extra."""


class WheelHeaders:
    """Read core metadata without parsing requirements for a version lookup."""

    def __init__(self, data: bytes) -> None:
        # The description can be large and include examples of dependency headers.
        end = re.search(rb"\n\r?\n", data)
        headers = data[: end.start()] if end else data

        if b"\n " in headers or b"\n\t" in headers:
            headers = re.sub(rb"\r?\n[ \t]+", b" ", headers)

        self.metadata = headers.decode("utf-8").splitlines()

        self.name: str | None = None
        self.version: str | None = None
        self.requires_python: str | None = None
        self.requires_dist: list[str] = []
        self._extras: set[str] = set()
        for line in self.metadata:
            key, separator, value = line.partition(":")
            if not separator:
                continue

            key = key.lower()
            if key == "version":
                self.version = value.strip()
            elif key == "requires-python":
                self.requires_python = value.strip()
            elif key == "requires-dist":
                self.requires_dist.append(value.partition(" #")[0].strip())
            elif key == "provides-extra":
                self._extras.add(canonicalize_name(value.strip()))
            elif key == "name":
                self.name = value.strip()


def _parse_dependency(text: str, markers: dict[str, Marker]) -> Requirement:
    """Reuse a marker within one wheel, keeping each requirement independent."""
    dependency, separator, condition = text.partition(";")
    if not separator or "@" in dependency:
        # A semicolon can belong to a direct URL.
        return Requirement(text)

    marker = markers.get(condition)
    if marker is None:
        req = Requirement(text)
        if req.marker is not None:
            markers[condition] = req.marker
        return req

    try:
        req = Requirement(dependency)
    except InvalidRequirement:
        # Keep the original input and location in the parser's diagnostic.
        return Requirement(text)
    req.marker = marker
    return req


class Metadata(WheelHeaders):
    """Evaluate a wheel's dependencies for the requested extras."""

    PKG_INFO = "METADATA"

    def __init__(self, metadata: Path | zipfile.Path | bytes):
        super().__init__(
            metadata if isinstance(metadata, bytes) else metadata.read_bytes()
        )
        markers: dict[str, Marker] = {}
        self._requirements = [
            _parse_dependency(text, markers) for text in self.requires_dist
        ]
        self._active: dict[str, tuple[Requirement, ...]] = {}

    def _matching_requirements(
        self, extra: str, environment: dict[str, str] | None
    ) -> tuple[Requirement, ...]:
        if not self._requirements:
            return ()

        # Requests can override the target environment independently.
        if environment is None and extra in self._active:
            return self._active[extra]

        context = prepare_environment({**(environment or {}), "extra": extra})
        matches = tuple(
            req
            for req in self._requirements
            if req.marker is None or req.marker.evaluate_prepared(context)
        )
        if environment is None:
            self._active[extra] = matches

        return matches

    @property
    def deps(self) -> dict[str | None, frozenset[Requirement]]:
        """Base and optional dependencies for the current interpreter."""
        base = frozenset(self._matching_requirements("", None))
        deps: dict[str | None, frozenset[Requirement]] = {None: base}
        for extra in self._extras:
            deps[extra] = frozenset(self._matching_requirements(extra, None)) - base

        return deps

    def requires(
        self, extras: Iterable[str] = (), *, environment: dict[str, str] | None = None
    ) -> list[Requirement]:
        """Return base requirements followed by those of the requested extras."""
        active = list(self._matching_requirements("", environment))
        for key in sorted(extras):
            extra = canonicalize_name(key)
            if extra not in self._extras:
                raise UnknownExtra(f"Unknown extra {key!r}")

            active.extend(self._matching_requirements(extra, environment))

        # One marker can match several extras. Preserve declaration order within each.
        return list(dict.fromkeys(active))
