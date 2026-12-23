"""
This is a stripped down version of pip._vendor.pkg_resources.DistInfoDistribution
"""

import re
import zipfile
from collections.abc import Iterable
from pathlib import Path

from ._vendored.packaging.src.packaging.markers import prepare_environment
from ._vendored.packaging.src.packaging.requirements import Requirement
from ._vendored.packaging.src.packaging.utils import canonicalize_name


def safe_name(name):
    """Convert an arbitrary string to a standard distribution name

    Any runs of non-alphanumeric/. characters are replaced with a single '-'.
    """
    return re.sub("[^A-Za-z0-9.]+", "-", name)


def safe_extra(extra: str) -> str:
    """Allow legacy separators and compare extras by their normalized name."""
    return canonicalize_name(safe_name(extra))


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


class Metadata:
    """
    Represents a metadata file in a wheel
    """

    PKG_INFO = "METADATA"

    def __init__(self, metadata: Path | zipfile.Path | bytes):
        data = metadata if isinstance(metadata, bytes) else metadata.read_bytes()

        # The description can be large and include examples of dependency headers.
        end = re.search(rb"\r?\n\r?\n", data)
        headers = data[: end.start()] if end else data
        unfolded = re.sub(rb"\r?\n[ \t]+", b" ", headers)
        self.metadata = unfolded.decode("utf-8").splitlines()

        self.requires_python: str | None = None
        self._requirements: list[Requirement] = []
        self._extras: set[str] = set()
        for line in self.metadata:
            key, separator, value = line.partition(":")
            if not separator:
                continue

            key = key.lower()
            if key == "requires-python":
                self.requires_python = value.strip()
            elif key == "requires-dist":
                self._requirements.append(Requirement(value.partition(" #")[0].strip()))
            elif key == "provides-extra":
                self._extras.add(safe_extra(value.strip()))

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
            extra = safe_extra(key)
            if extra not in self._extras:
                raise UnknownExtra(f"Unknown extra {key!r}")

            active.extend(self._matching_requirements(extra, environment))

        # One marker can match several extras. Preserve declaration order within each.
        return list(dict.fromkeys(active))
