"""Collect dependency headers from verified Pyodide release wheels."""

import argparse
import hashlib
import json
from io import BytesIO
from pathlib import Path
from typing import Any
from zipfile import ZipFile

from micropip._compat._pyodide_lock import runtime_data
from micropip._vendored.nab_resolver.result import walk_selected
from micropip._vendored.packaging.src.packaging.requirements import Requirement
from micropip._vendored.packaging.src.packaging.utils import canonicalize_name
from micropip.metadata import Metadata, wheel_dist_info_dir

OUTPUT = Path("micropip/_compat/pyodide-metadata.json")
DEPENDENCIES = OUTPUT.with_name("pyodide-dependencies.json")
FIELDS = ("requires-dist:", "provides-extra:", "requires-python:")

# Some recipes replace dependencies. For example, GeoPandas uses Fiona
# instead of Pyogrio. Verify outside wheels in Pyodide before adding them.
EXTERNAL_DEPENDENCIES = {
    "ipython": {"ipython-pygments-lexers"},
    "mypy": {"mypy-extensions", "pathspec"},
}

type Records = dict[str, list[str]]


def runtime_dependencies(
    packages: dict[str, dict[str, Any]],
    name: str,
    metadata: Metadata,
    environment: dict[str, str],
) -> tuple[list[str], set[Requirement]]:
    """Separate missing dependencies from those outside the Pyodide recipe."""
    selected = walk_selected(
        [name],
        packages.get,
        lambda _, entry: [canonicalize_name(dep) for dep in entry["depends"]],
    )
    reachable = {key for key, _, _ in selected}
    missing = []
    omitted = set()
    for req in metadata.requires(environment=environment):
        if req.extras or req.url is not None:
            continue

        child = canonicalize_name(req.name)
        if child in reachable:
            continue
        if child not in packages:
            if child not in EXTERNAL_DEPENDENCIES.get(name, ()):
                omitted.add(req)
                continue
        elif not req.specifier.contains(packages[child]["version"], prereleases=True):
            omitted.add(req)
            continue

        # Keep the original bound and marker for a different request environment.
        missing.append(str(req))

    return missing, omitted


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

        # Extras and overrides can require checking even a native wheel.
        lines = [line for line in metadata.metadata if line.lower().startswith(FIELDS)]
        if package["depends"] or not filename.endswith("-any.whl"):
            missing, omitted = runtime_dependencies(
                packages, name, metadata, environment
            )
            if missing:
                additions[digest] = [filename, *missing]

            # A version override must not restore a dependency that the
            # runtime replaced. Keep optional dependencies and version bounds.
            if omitted:
                lines = [
                    line
                    for line in lines
                    if not line.lower().startswith("requires-dist:")
                    or Requirement(line.partition(":")[2].strip()) not in omitted
                ]

        headers[digest] = [filename, *lines]

    return headers, additions


def write_records(path: Path, records: Records) -> None:
    # Rebuilt wheels often have identical headers but different digests.
    builds: dict[tuple[str, ...], list[str]] = {}
    for digest, record in records.items():
        builds.setdefault(tuple(record), []).append(digest)

    lines = [
        f"    {json.dumps((record, sorted(digests)))}"
        for record, digests in sorted(builds.items())
    ]
    path.write_text(
        '{\n  "@generated": "python -m tools.pyodide_metadata (see README.md)",\n'
        '  "wheels": [\n' + ",\n".join(lines) + "\n  ]\n}\n",
        encoding="utf-8",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check the supplied builds without writing files.",
    )
    parser.add_argument("distributions", nargs="+", type=Path)
    args = parser.parse_args()

    headers: Records = {}
    additions: Records = {}
    for directory in args.distributions:
        records, missing = collect(directory)
        headers.update(records)
        additions.update(missing)

    if args.check:
        # Other supported releases can share this file. Check only the
        # supplied wheels, including those with no extra dependencies.
        bundled = runtime_data(OUTPUT.name)
        dependencies = runtime_data(DEPENDENCIES.name)
        stale = [
            record[0]
            for digest, record in headers.items()
            if record != bundled.get(digest)
            or additions.get(digest) != dependencies.get(digest)
        ]
        if stale:
            parser.error(
                "Refresh the Pyodide wheel metadata as described in README.md for "
                + ", ".join(stale)
            )
        return

    write_records(OUTPUT, headers)
    write_records(DEPENDENCIES, additions)


if __name__ == "__main__":
    main()
