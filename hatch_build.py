"""Put the resolver in the editable checkout where a wheel would install it."""

from pathlib import Path
from shutil import copytree, ignore_patterns
from typing import Any, override

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class CustomBuildHook(BuildHookInterface):
    @override
    def initialize(self, version: str, build_data: dict[str, Any]) -> None:
        if version != "editable":
            return

        # Hatch only rewrites the source paths in regular wheels.
        vendored = Path(self.root) / "micropip/_vendored"
        source = vendored / "nab/nab-resolver/src/nab_resolver"
        copytree(
            source,
            vendored / source.name,
            dirs_exist_ok=True,
            ignore=ignore_patterns("__pycache__", "testing.py", "README.md"),
        )
