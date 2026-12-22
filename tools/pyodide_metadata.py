"""Collect dependency headers from the Pyodide distributions tested by micropip."""

import argparse
import hashlib
import json
from io import BytesIO
from pathlib import Path
from typing import Any
from zipfile import ZipFile

from micropip._vendored.nab_resolver.result import walk_selected
from micropip._vendored.packaging.src.packaging.utils import canonicalize_name
from micropip.metadata import Metadata, wheel_dist_info_dir

OUTPUT = Path("micropip/_compat/pyodide-metadata.json")
DEPENDENCIES = OUTPUT.with_name("pyodide-dependencies.json")
FIELDS = ("requires-dist:", "provides-extra:", "requires-python:")

type Records = dict[str, list[str]]


def missing_dependencies(
    packages: dict[str, dict[str, Any]],
    name: str,
    metadata: Metadata,
    environment: dict[str, str],
) -> list[str]:
    """Find requirements the runtime supplies but does not load."""
    selected = walk_selected(
        [name],
        packages.get,
        lambda _, entry: [canonicalize_name(dep) for dep in entry["depends"]],
    )
    reachable = {key for key, _, _ in selected}
    missing = []
    for req in metadata.requires(environment=environment):
        if req.extras or req.url:
            continue

        child = canonicalize_name(req.name)
        if child not in packages or child in reachable:
            continue
        if req.specifier.contains(packages[child]["version"], prereleases=True):
            # Keep the original bound and marker for a different request environment.
            missing.append(str(req))

    return missing


def runtime_environment(info: dict[str, str]) -> dict[str, str]:
    """Evaluate base requirements for the Pyodide release, not the build host."""
    python = info["python"]
    return {
        "implementation_name": "cpython",
        "implementation_version": python,
        "os_name": "posix",
        "platform_machine": info["arch"],
        "platform_python_implementation": "CPython",
        "platform_system": "Emscripten",
        "python_full_version": python,
        "python_version": python.rsplit(".", 1)[0],
        "sys_platform": "emscripten",
    }


def collect(directory: Path) -> tuple[Records, Records]:
    lock = json.loads((directory / "pyodide-lock.json").read_bytes())
    packages = lock["packages"]
    environment = runtime_environment(lock["info"])
    headers: Records = {}
    additions: Records = {}
    for name, package in packages.items():
        filename = package["file_name"]
        if not filename.endswith(".whl"):
            continue

        data = (directory / filename).read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if digest != package["sha256"]:
            raise ValueError(f"Unexpected checksum for {filename}")

        with ZipFile(BytesIO(data)) as archive:
            info = wheel_dist_info_dir(archive, name)
            metadata = Metadata(archive.read(f"{info}/METADATA"))

        if not package["depends"] and filename.endswith("-any.whl"):
            # An empty pure Python entry needs the full set of dependency headers.
            lines = [
                line for line in metadata.metadata if line.lower().startswith(FIELDS)
            ]
            headers[digest] = [filename, *lines]
        else:
            missing = missing_dependencies(packages, name, metadata, environment)
            if missing:
                additions[digest] = [filename, *missing]

    return headers, additions


def write_records(path: Path, records: Records) -> None:
    # Keep each wheel on one line so a release update has a small diff.
    lines = [
        f"  {json.dumps(digest)}: {json.dumps(record)}"
        for digest, record in sorted(records.items())
    ]
    path.write_text("{\n" + ",\n".join(lines) + "\n}\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("distributions", nargs="+", type=Path)
    args = parser.parse_args()

    headers: Records = {}
    additions: Records = {}
    for directory in args.distributions:
        records, missing = collect(directory)
        headers.update(records)
        additions.update(missing)

    write_records(OUTPUT, headers)
    write_records(DEPENDENCIES, additions)


if __name__ == "__main__":
    main()
