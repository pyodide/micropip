(basic-usage)=

# Basic Usage

(installing-packages-with-micropip)=

## Installing packages with micropip

micropip can install following types of packages:

1. Pure Python packages

Pure Python packages are packages that do not have any compiled code.
Most pure Python packages can be installed directly from PyPI with {any}`micropip.install`
if they have a pure Python wheel. Check if this is the case by trying `micropip.install("package-name")`.

2. Python packages that contain C-extensions

Packages with compiled code need a compatible WebAssembly wheel. Pyodide
provides many of these packages in its runtime lock. Some projects also
publish compatible wheels on package indexes. If a dependency has no
compatible wheel, micropip can try another release of the package that
requires it.

```{note}
You can find a list of packages with pre-built wheels in the
[Pyodide documentation](https://pyodide.org/en/stable/usage/packages-in-pyodide.html).
If your package is not in the list, you can build a wheel for it yourself.
See the [Building packages](https://pyodide.org/en/stable/development/new-packages.html) section of the Pyodide documentation for more information.
```


### Examples

```python
import micropip

# snoballstemmer is a pure Python package
# and has a pure Python wheel on PyPI
# so it can be installed directly
await micropip.install("snowballstemmer")

# numpy is a package that has C-extensions
# and does not have a pure Python wheel on PyPI
# but it is provided by Pyodide
await micropip.install("numpy")

# It is also possible to install from
# - arbitrary URLs
await micropip.install("https://.../package.whl")
# - local files inside the Pyodide virtual file system
await micropip.install("emfs://.../package.whl")
```


## Advanced usage

Pass related requirements in one call. If the first choices conflict,
micropip tries other compatible wheels and versions. If no combination
works, it raises `ValueError` before installing anything.

```python
await micropip.install(["pkg1", "pkg2"])
```

Micropip also checks the dependencies of installed packages in the request.
For example, if a notebook preloads `ipywidgets` without its dependencies,
`await micropip.install("ipywidgets")` can install the missing packages.
Installed versions stay fixed unless you pass `reinstall=True`.

Use [PEP 508][pep-508] to request a version, URL or extra.

[pep-508]: https://peps.python.org/pep-0508

```python
await micropip.install("snowballstemmer==2.2.0")
await micropip.install("snowballstemmer>=2.2.0")
await micropip.install("snowballstemmer @ https://.../snowballstemmer.*.whl")
await micropip.install("snowballstemmer[all]")
```

(choosing-package-indexes)=

### Choosing package indexes

By default, micropip looks for a package in the Pyodide lock file
(the packages that come with Pyodide) first, and then on PyPI.
You can use other package indexes with the `index_urls` argument of
{any}`micropip.install`, or set them for all subsequent calls with
{any}`micropip.set_index_urls`. The indexes are tried in order.
Each index must support the [Simple repository API][simple-api],
and must send CORS headers when used in a web browser.

[simple-api]: https://packaging.python.org/en/latest/specifications/simple-repository-api/

```python
micropip.set_index_urls(["https://example.com/simple", "https://pypi.org/simple"])
await micropip.install("pkg")
```

Two special values can be used in the list of index URLs:

- `"PYPI"` is replaced with `https://pypi.org/simple`.
- `"PYODIDE"` stands for the Pyodide lock file. micropip looks for the package
  in the lock file at that position, and moves on to the next index if the lock
  file does not have a version that satisfies the requirement.

```python
# The packages that come with Pyodide, then a custom index, then PyPI
micropip.set_index_urls(["PYODIDE", "https://example.com/simple", "PYPI"])

# A custom index first, then the packages that come with Pyodide
micropip.set_index_urls(["https://example.com/simple", "PYODIDE"])
```

If `"PYODIDE"` is not in the list, the lock file is searched first when the index
URLs are left at the default, and after the given index URLs otherwise.
To request a newer version than Pyodide supplies, specify a lower bound
in the requirement or a constraint.

If a custom index has only withdrawn releases or pre-releases, micropip
prefers a compatible stable version from the lock. Use `pre=True` or name
a pre-release explicitly to allow it alongside stable versions.

### Disabling dependency resolution

Pass `deps=False` to install only the requested packages. This can be useful
if a dependency has no compatible wheel and you can use the package without it.

```python
await micropip.install("pkg", deps=False)
```

### Installing a wheel by URL

For both a bare wheel URL and `name @ URL`, the default resolver checks
the version in the filename against other requirements and the installed
package, even with `deps=False`. It keeps a matching installation.
To replace a different version, pass `reinstall=True`.

If a wheel declares a dependency by URL, include that URL explicitly in
a requirement or constraint.

### Constraining indirect dependencies

Use `constraints` to restrict direct and indirect dependencies without
adding packages.

As described in the [`pip` documentation][pip-constraints], each constraint:

[pip-constraints]: https://pip.pypa.io/en/stable/user_guide/#constraints-files

  - _must_ provide a name
  - _must_ provide exactly one of
    - a set of version specifiers
    - a URL
  - _must not_  request any `[extras]`

Multiple constraints of the same canonical name are merged.

Invalid constraints will be silently discarded, or logged if `verbose` is provided.

```python
await micropip.install(
    "pkg",
    constraints=[
        "other-pkg==0.1.1",
        "some-other-pkg<2",
        "some-other-pkg<3",                           # merged with the above
        "yet-another-pkg@https://example.com/yet_another_pkg-0.1.2-py3-none-any.whl",
        # silently discarded                          # why?
        "yet-another-pkg >=1",                        # previously defined by URL
        "yet_another_pkg-0.1.2-py3-none-any.whl",     # missing name
        "something-completely[different] ==0.1.1",    # extras
        "package-with-no-version",                    # missing version or URL
        "other-pkg ==0.0.1 ; python_version < '3'",   # not applicable
    ]
)
```

Over-constrained requirements will fail to resolve, leaving the environment unmodified.

```python
await micropip.install("pkg ==1", constraints=["pkg ==2"])
```

### Setting default constraints

`micropip.set_constraints` replaces any default constraints for all subsequent
calls to `micropip.install` that don't specify `constraints`:

```python
micropip.set_constraints(["other-pkg ==0.1.1"])
await micropip.install("pkg")                         # uses defaults, if needed
await micropip.install("another-pkg", constraints=[]) # ignores defaults
```
