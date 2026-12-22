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

### Updating the tested Pyodide versions

A Pyodide lock can omit dependencies that its own wheels declare.
For example, pandas needs `tzdata` to use named time zones on Python 3.14.
Micropip records missing requirements that the runtime can satisfy.
For pure Python wheels with no listed dependencies, it also keeps the
dependency headers to avoid a second download. Both records are specific
to the wheel's filename and checksum.

To refresh both files, pass the unpacked distributions from the
[compatibility table](COMPATIBILITY.md) to the update script. Each directory
should contain `pyodide-lock.json` and the wheels.

```sh
python -m tools.pyodide_metadata path/to/pyodide-0.29.5 path/to/pyodide-314.0.8
```

## License

micropip uses the [Mozilla Public License Version
2.0](https://choosealicense.com/licenses/mpl-2.0/).
