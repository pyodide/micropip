# micropip

[![PyPI Latest Release](https://img.shields.io/pypi/v/micropip.svg)](https://pypi.org/project/micropip/)
![GHA](https://github.com/pyodide/micropip/actions/workflows/main.yml/badge.svg)

A lightweight Python package installer for the web

## Installation

In [Pyodide](https://pyodide.org), you can install micropip,
 - either implicitly by importing it in the REPL
 - or explicitly via `pyodide.loadPackage('micropip')`. You can also install by URL from PyPI for instance.

## Usage

```py
import micropip
await micropip.install(<list-of-packages>)
```
For more information see the
[documentation](https://pyodide.org/en/stable/usage/loading-packages.html#micropip).

## Development

Initialize the submodules and install the checkout with its test dependencies.

```sh
git submodule update --init
python -m pip install -e '.[test]'
```

The editable build copies the resolver into the same private package used by
wheels. Repeat the install after changing the nab submodule revision.

### Updating Pyodide wheel metadata

Pass all the unpacked Pyodide distributions to the update script together.
The example includes the [versions tested in CI](COMPATIBILITY.md) and
314.0.6 for the JupyterLite demo. Each directory must contain
`pyodide-lock.json` and its wheels. Use `--check` to verify one build
without changing files.

```sh
python -m tools.pyodide_metadata path/to/pyodide-0.29.5 path/to/pyodide-314.0.6 path/to/pyodide-314.0.8
python -m tools.pyodide_metadata --check path/to/pyodide-314.0.8
```

The script verifies wheel checksums and records missing requirements
and metadata for extras and version checks. Pyodide recipes can replace
dependencies. Test new entries in `EXTERNAL_DEPENDENCIES` in Pyodide
before adding them.

## License

micropip uses the [Mozilla Public License Version
2.0](https://choosealicense.com/licenses/mpl-2.0/).
