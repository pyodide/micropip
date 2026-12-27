import json
import logging
from collections.abc import Iterator
from functools import cache
from importlib.resources import files
from pathlib import Path
from typing import Any, override
from urllib.parse import quote, unquote, urljoin, urlparse, urlunsplit

from pyodide.ffi import JsException, create_proxy, to_js
from pyodide.http import pyfetch

from .._vendored.packaging.src.packaging.utils import (
    InvalidWheelFilename,
    canonicalize_name,
)
from ..wheelinfo import WheelInfo
from ._pyodide_lock import freeze_lockfile
from .compatibility_layer import (
    CompatibilityLayer,
    FetchOptions,
    FetchResponse,
    LockedPackage,
    LockFile,
)

try:
    import pyodide_js
    from pyodide_js import loadedPackages, loadPackage, lockfileBaseUrl
    from pyodide_js._api import (
        install,
        loadBinaryFile,
    )
except ImportError as e:
    raise ImportError(
        "Failed to import pyodide modules, please report this issue to Pyodide team."
    ) from e

logger = logging.getLogger("micropip")

# Send pyodide.loadPackage messages to micropip's logger. These proxies are
# never destroyed, since loadPackage may restore them as its default callbacks
# when calls overlap.
_message_callback = create_proxy(logger.info)
_error_callback = create_proxy(logger.warning)


@cache
def _runtime_data(resource: str) -> dict[str, list[str]]:
    return json.loads(files(__package__).joinpath(resource).read_bytes())


def _wheel_data(resource: str, filename: str, digest: str) -> list[str] | None:
    # A different build of the same release can have different dependencies.
    record = _runtime_data(resource).get(digest)
    if record and record[0] == filename:
        return record[1:]

    return None


class PyodideLockFile(LockFile):
    """
    The ``pyodide-lock.json`` that Pyodide was loaded with.

    Packages are loaded with ``pyodide.loadPackage``.
    """

    def __init__(self) -> None:
        self.info: dict[str, Any] = pyodide_js._api.lockfile_info.to_py()
        self.packages: dict[str, dict[str, Any]] = (
            pyodide_js._api.lockfile_packages.to_py()
        )
        self.base_url: str | None = lockfileBaseUrl

    def __iter__(self) -> Iterator[LockedPackage]:
        for name, package in self.packages.items():
            yield self._locked_package(name, package)

    def get(self, name: str) -> LockedPackage | None:
        package = self.packages.get(name)
        if package is None:
            return None
        return self._locked_package(name, package)

    @staticmethod
    def _locked_package(name: str, package: dict[str, Any]) -> LockedPackage:
        requires = list(package.get("depends", []))

        filename = package.get("file_name", "")
        if "/" in filename:
            # freeze() expands relative filenames into absolute URLs.
            filename = unquote(urlparse(filename).path.rsplit("/", 1)[-1])

        # Pyodide can supply a dependency without listing it under this package.
        missing = _wheel_data(
            "pyodide-dependencies.json",
            filename,
            package.get("sha256", ""),
        )
        if missing is not None:
            requires.extend(missing)

        return LockedPackage(
            name=name, version=str(package["version"]), requires=requires
        )

    @override
    def get_wheel(self, name: str) -> WheelInfo | None:
        package = self.packages.get(name)
        if package is None:
            return None

        base = self.base_url or ""
        filename = package["file_name"]

        if (base or filename).startswith("/") and not urlparse(filename).scheme:
            # Quote the whole Node path so '#' and '?' stay in the directory name.
            # Path.as_uri() would load urllib.request on Python 3.14.
            path = Path(base) / filename
            url = urlunsplit(("file", "", quote(str(path)), "", ""))
        else:
            url = urljoin(base, filename)

        try:
            wheel = WheelInfo.from_url(url)
        except InvalidWheelFilename:
            # A runtime resource may use a URL without a wheel filename.
            return None

        wheel.sha256 = package["sha256"]

        # In Node, loadPackage checks the local package cache before the CDN.
        if wheel.parsed_url.scheme == "file" and filename == wheel.filename:
            cdn = pyodide_js._api.config.cdnUrl
            if cdn:
                wheel.fallback_url = urljoin(cdn, wheel.filename)

        # A self-hosted runtime can provide metadata for its own patched wheels.
        tools = package.get("tool")
        record = tools.get("micropip") if isinstance(tools, dict) else None
        if (
            isinstance(record, dict)
            and isinstance(record.get("metadata"), str)
            and bool(wheel.sha256)
            and record.get("sha256") == wheel.sha256
            and record.get("file_name") == wheel.filename
        ):
            wheel.set_pep658_metadata(record["metadata"].encode())
        elif wheel.platform_independent and not package.get("depends"):
            headers = _wheel_data(
                "pyodide-metadata.json", wheel.filename, package["sha256"]
            )
            if headers is not None:
                wheel.set_pep658_metadata("\n".join(headers).encode())

        return wheel

    async def load(self, names: list[str]) -> list[str]:
        # What is loaded is decided by checking pyodide.loadedPackages after
        # the call, so this works whichever way loadPackage reports failures:
        # - Pyodide currently doesn't raise when a package fails to load (it
        #   only calls errorCallback), and
        # - its return value only lists packages loaded by this call, not the
        #   ones that were already loaded.
        # If a later Pyodide raises instead, the error is logged and the
        # packages that did load are still reported as loaded.
        error: Exception | None = None
        try:
            await loadPackage(
                to_js(names),
                to_js(
                    {
                        "messageCallback": _message_callback,
                        "errorCallback": _error_callback,
                    }
                ),
            )
        except Exception as e:
            error = e

        loaded_names = {canonicalize_name(name) for name in loadedPackages.to_py()}
        loaded = [name for name in names if canonicalize_name(name) in loaded_names]

        if error is not None:
            if len(loaded) == len(names):
                # Every requested package is loaded, so the error is about
                # something else (e.g. a dependency): don't hide it.
                raise error
            logger.warning("Error while loading packages from the lock file: %s", error)

        return loaded

    def freeze(self) -> str:
        return freeze_lockfile(self.packages, self.info, self.base_url)


class PyodideCompatibilityLayer(CompatibilityLayer):
    """
    The default compatibility layer, used in the Pyodide runtime.

    Subclass it to change part of the default behavior, e.g. ``fetch``.
    """

    def __init__(self) -> None:
        self.lockfile: LockFile | None = PyodideLockFile()

    async def fetch(self, url: str, options: FetchOptions) -> FetchResponse:
        parsed_url = urlparse(url)
        match parsed_url.scheme:
            case "emfs":
                # A path in the Emscripten file system
                return FetchResponse(Path(parsed_url.path).read_bytes())
            case "file":
                # A path in the native file system (Node.js only)
                path = unquote(parsed_url.path)
                try:
                    data = await loadBinaryFile(path)
                except JsException as error:
                    if getattr(error, "code", None) != "ENOENT":
                        raise

                    raise FileNotFoundError(path) from error

                return FetchResponse(data.to_bytes())
            case "http" | "https" | "":
                # An empty scheme is a URL relative to the page
                pass
            case _:
                # Not ValueError: ValueError is treated as "package not found"
                raise TypeError(
                    f"Unexpected URL scheme {parsed_url.scheme!r} in {url!r}. "
                    "Supported schemes are 'https', 'http', 'emfs' and 'file'."
                )

        kwargs: dict[str, Any] = dict(options.extra)
        if options.headers:
            kwargs["headers"] = options.headers
        if options.credentials:
            kwargs["credentials"] = options.credentials

        try:
            response = await pyfetch(url, **kwargs)
            response.raise_for_status()
            content = await response.bytes()
        except OSError as e:
            if not parsed_url.scheme or parsed_url.hostname in (
                "files.pythonhosted.org",
                "cdn.jsdelivr.net",
            ):
                # Relative URLs are same-origin, and these hosts are known to
                # send CORS headers, so CORS is not the problem.
                raise
            raise ValueError(
                f"Can't fetch {url!r}. "
                "One common reason for this is when the server blocks "
                "Cross-Origin Resource Sharing (CORS). "
                "Check if the server is sending the correct 'Access-Control-Allow-Origin' header."
            ) from e

        return FetchResponse(content, dict(response.headers), response.status)

    async def install(
        self,
        data: bytes,
        filename: str,
        install_dir: str,
        metadata: dict[str, str] | None = None,
    ) -> None:
        await install(to_js(data), filename, install_dir, metadata)

    # pyodide.loadedPackages is shared with the JS side (pyodide.loadPackage
    # consults it), so the Pyodide layer keeps it in sync instead of holding
    # its own state.
    def loaded_packages(self) -> dict[str, str]:
        return loadedPackages.to_py()

    def add_loaded_package(self, name: str, source: str) -> None:
        setattr(loadedPackages, name, source)

    def remove_loaded_package(self, name: str) -> bool:
        if not hasattr(loadedPackages, name):
            return False
        delattr(loadedPackages, name)
        return True
