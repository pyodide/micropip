import asyncio
import hashlib
import io
import tomllib
import zipfile
from pathlib import Path

import pytest

import micropip
from micropip._compat import (
    CompatibilityLayer,
    FetchOptions,
    FetchResponse,
    LockedPackage,
    LockFile,
)
from micropip._vendored.packaging.src.packaging.tags import Tag
from micropip.pylock import resolve_pylock


def _make_wheel_bytes(name: str, version: str) -> bytes:
    buf = io.BytesIO()
    dist_name = name.replace("-", "_")
    dist_info = f"{dist_name}-{version}.dist-info"
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"{dist_name}/__init__.py", f"__version__ = {version!r}\n")
        zf.writestr(
            f"{dist_info}/METADATA",
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        )
        zf.writestr(
            f"{dist_info}/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
    return buf.getvalue()


class _FailIfUsedLockFile(LockFile):
    def __iter__(self):
        raise AssertionError("pyodide lockfile should not be consulted by sync()")

    def get(self, name: str) -> LockedPackage | None:
        raise AssertionError("pyodide lockfile should not be consulted by sync()")

    async def load(self, names: list[str]) -> list[str]:
        raise AssertionError("pyodide lockfile should not be consulted by sync()")

    def freeze(self) -> str:
        raise AssertionError("pyodide lockfile should not be consulted by sync()")


class _MemoryCompatLayer(CompatibilityLayer):
    def __init__(
        self, files: dict[str, bytes], *, lockfile: LockFile | None = None
    ) -> None:
        self.files = files
        self.lockfile = lockfile
        self.fetch_calls: list[tuple[str, FetchOptions]] = []
        self.installed: list[tuple[str, dict[str, str] | None]] = []
        self._loaded: dict[str, str] = {}

    async def fetch(self, url: str, options: FetchOptions) -> FetchResponse:
        self.fetch_calls.append((url, options))
        if url not in self.files:
            raise ValueError(f"Not found: {url}")
        return FetchResponse(self.files[url])

    async def install(
        self,
        data: bytes,
        filename: str,
        install_dir: str,
        metadata: dict[str, str] | None = None,
    ) -> None:
        self.installed.append((filename, metadata))

    def loaded_packages(self) -> dict[str, str]:
        return dict(self._loaded)

    def add_loaded_package(self, name: str, source: str) -> None:
        self._loaded[name] = source

    def remove_loaded_package(self, name: str) -> bool:
        return self._loaded.pop(name, None) is not None


def test_top_level_sync_exported():
    assert "sync" in micropip.__all__
    assert micropip.sync == micropip.default_client.sync


def test_resolve_pylock_simple_pip_lock_format():
    toml_content = """
lock-version = "1.0"
created-by = "pip"

[[packages]]
name = "snowballstemmer"
version = "2.2.0"

[[packages.wheels]]
name = "snowballstemmer-2.2.0-py2.py3-none-any.whl"
url = "https://files.pythonhosted.org/packages/snowballstemmer-2.2.0-py2.py3-none-any.whl"
size = 93083
hashes = { sha256 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" }

[[packages]]
name = "packaging"
version = "26.3"

[[packages.wheels]]
url = "https://files.pythonhosted.org/packages/packaging-26.3-py3-none-any.whl"
hashes = { sha256 = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb" }
"""
    resolution = resolve_pylock(toml_content, installed={})

    assert resolution.lockfile_packages == []
    assert [w.name for w in resolution.wheels] == ["snowballstemmer", "packaging"]
    assert [str(w.version) for w in resolution.wheels] == ["2.2.0", "26.3"]
    assert resolution.wheels[0].size == 93083
    assert resolution.wheels[0].hashes == {
        "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    }
    assert resolution.wheels[0].source == resolution.wheels[0].url


def test_resolve_pylock_selects_compatible_wasm_tag():
    toml_content = """
lock-version = "1.0"
created-by = "uv"

[[packages]]
name = "numpy"
version = "2.0.0"

[[packages.wheels]]
name = "numpy-2.0.0-cp313-cp313-manylinux_2_17_x86_64.whl"
url = "https://example.com/numpy-2.0.0-cp313-cp313-manylinux_2_17_x86_64.whl"
hashes = { sha256 = "1111" }

[[packages.wheels]]
name = "numpy-2.0.0-cp313-cp313-pyemscripten_2024_0_wasm32.whl"
url = "https://example.com/numpy-2.0.0-cp313-cp313-pyemscripten_2024_0_wasm32.whl"
hashes = { sha256 = "2222" }
"""
    wasm_tags = [
        Tag("cp313", "cp313", "pyemscripten_2024_0_wasm32"),
        Tag("py3", "none", "any"),
    ]
    resolution = resolve_pylock(toml_content, tags=wasm_tags, installed={})
    assert len(resolution.wheels) == 1
    assert (
        resolution.wheels[0].filename
        == "numpy-2.0.0-cp313-cp313-pyemscripten_2024_0_wasm32.whl"
    )


def test_resolve_pylock_evaluates_markers():
    toml_content = """
lock-version = "1.0"
created-by = "pip"

[[packages]]
name = "win-only"
version = "1.0.0"
marker = "sys_platform == 'win32'"

[[packages.wheels]]
url = "https://example.com/win_only-1.0.0-py3-none-any.whl"
hashes = { sha256 = "1111" }

[[packages]]
name = "emscripten-only"
version = "1.0.0"
marker = "sys_platform == 'emscripten'"

[[packages.wheels]]
url = "https://example.com/emscripten_only-1.0.0-py3-none-any.whl"
hashes = { sha256 = "2222" }
"""
    resolution = resolve_pylock(
        toml_content, environment={"sys_platform": "emscripten"}, installed={}
    )
    assert [w.name for w in resolution.wheels] == ["emscripten-only"]


def test_resolve_pylock_requires_python_mismatch():
    toml_content = """
lock-version = "1.0"
created-by = "pip"
requires-python = ">=3.99"
packages = []
"""
    with pytest.raises(ValueError, match="requires-python|Python version"):
        resolve_pylock(toml_content, installed={})


def test_resolve_pylock_environments_mismatch():
    toml_content = """
lock-version = "1.0"
created-by = "pip"
environments = ["sys_platform == 'win32'"]
packages = []
"""
    with pytest.raises(ValueError, match="environments"):
        resolve_pylock(
            toml_content, environment={"sys_platform": "emscripten"}, installed={}
        )


def test_resolve_pylock_unsupported_lock_version():
    toml_content = """
lock-version = "2.0"
created-by = "pip"
packages = []
"""
    with pytest.raises(ValueError, match="not supported"):
        resolve_pylock(toml_content, installed={})


def test_resolve_pylock_empty_packages():
    toml_content = """
lock-version = "1.0"
created-by = "pip"
packages = []
"""
    resolution = resolve_pylock(toml_content, installed={})
    assert resolution.wheels == []
    assert resolution.lockfile_packages == []


def test_resolve_pylock_invalid_toml():
    with pytest.raises(tomllib.TOMLDecodeError):
        resolve_pylock("lock-version = [invalid", installed={})


def test_resolve_pylock_rejects_sdist_only():
    toml_content = """
lock-version = "1.0"
created-by = "pip"

[[packages]]
name = "foo"
version = "1.0.0"

[packages.sdist]
url = "https://example.com/foo-1.0.0.tar.gz"
hashes = { sha256 = "1111" }
"""
    with pytest.raises(ValueError, match="source distribution"):
        resolve_pylock(toml_content, installed={})


def test_resolve_pylock_rejects_vcs_source():
    toml_content = """
lock-version = "1.0"
created-by = "pip"

[[packages]]
name = "foo"

[packages.vcs]
type = "git"
url = "https://github.com/example/foo.git"
commit-id = "abcdef1234567890"
"""
    with pytest.raises(ValueError, match="only supports installing wheels"):
        resolve_pylock(toml_content, installed={})


def test_resolve_pylock_rejects_archive_and_directory():
    archive_toml = """
lock-version = "1.0"
created-by = "pip"

[[packages]]
name = "foo"

[packages.archive]
url = "https://example.com/foo-1.0.0-py3-none-any.whl"
hashes = { sha256 = "1111" }
"""
    with pytest.raises(ValueError, match="archive"):
        resolve_pylock(archive_toml, installed={})

    directory_toml = """
lock-version = "1.0"
created-by = "pip"

[[packages]]
name = "foo"

[packages.directory]
path = "./foo"
"""
    with pytest.raises(ValueError, match="only supports installing wheels"):
        resolve_pylock(directory_toml, installed={})


def test_resolve_pylock_rejects_local_path_wheel():
    toml_content = """
lock-version = "1.0"
created-by = "pip"

[[packages]]
name = "foo"
version = "1.0.0"

[[packages.wheels]]
path = "./wheels/foo-1.0.0-py3-none-any.whl"
hashes = { sha256 = "1111" }
"""
    with pytest.raises(ValueError, match="has no 'url'"):
        resolve_pylock(toml_content, installed={})


def test_resolve_pylock_installed_packages_handling():
    toml_content = """
lock-version = "1.0"
created-by = "pip"

[[packages]]
name = "foo"
version = "1.0.0"

[[packages.wheels]]
url = "https://example.com/foo-1.0.0-py3-none-any.whl"
hashes = { sha256 = "1111" }
"""
    # Exact same version already installed -> skipped
    res_same = resolve_pylock(toml_content, installed={"foo": "1.0.0"})
    assert res_same.wheels == []

    # Different version installed, reinstall=False -> error
    with pytest.raises(ValueError, match="already installed"):
        resolve_pylock(toml_content, installed={"foo": "0.9.0"}, reinstall=False)

    # Different version installed, reinstall=True -> included
    res_reinstall = resolve_pylock(
        toml_content, installed={"foo": "0.9.0"}, reinstall=True
    )
    assert [w.name for w in res_reinstall.wheels] == ["foo"]
    assert res_reinstall.reinstall is True


def test_client_sync_from_url_and_hash_verification():
    wheel_bytes = _make_wheel_bytes("demo-pkg", "1.2.3")
    sha256 = hashlib.sha256(wheel_bytes).hexdigest()
    sha512 = hashlib.sha512(wheel_bytes).hexdigest()

    wheel_url = "https://example.com/wheels/demo_pkg-1.2.3-py3-none-any.whl"
    lock_url = "https://example.com/pylock.toml"
    lock_content = f"""
lock-version = "1.0"
created-by = "pip"

[[packages]]
name = "demo-pkg"
version = "1.2.3"

[[packages.wheels]]
url = "{wheel_url}"
hashes = {{ sha256 = "{sha256}", sha512 = "{sha512}" }}
""".encode()

    compat = _MemoryCompatLayer(
        {lock_url: lock_content, wheel_url: wheel_bytes},
        lockfile=_FailIfUsedLockFile(),
    )
    client = micropip.Client(compat=compat)

    asyncio.run(client.sync(lock_url, credentials="include"))

    assert [url for url, _ in compat.fetch_calls] == [lock_url, wheel_url]
    assert all(opts.credentials == "include" for _, opts in compat.fetch_calls)
    assert len(compat.installed) == 1
    filename, metadata = compat.installed[0]
    assert filename == "demo_pkg-1.2.3-py3-none-any.whl"
    assert metadata is not None
    assert metadata["PYODIDE_SOURCE"] == wheel_url
    assert metadata["PYODIDE_SHA256"] == sha256
    assert compat.loaded_packages() == {"demo-pkg": wheel_url}


def test_client_sync_from_path(tmp_path: Path):
    wheel_bytes = _make_wheel_bytes("local-lock-pkg", "0.1.0")
    sha256 = hashlib.sha256(wheel_bytes).hexdigest()
    wheel_url = "https://example.com/wheels/local_lock_pkg-0.1.0-py3-none-any.whl"

    lock_file = tmp_path / "pylock.toml"
    lock_file.write_text(
        f"""
lock-version = "1.0"
created-by = "uv"

[[packages]]
name = "local-lock-pkg"
version = "0.1.0"

[[packages.wheels]]
url = "{wheel_url}"
hashes = {{ sha256 = "{sha256}" }}
""",
        encoding="utf-8",
    )

    compat = _MemoryCompatLayer({wheel_url: wheel_bytes})
    client = micropip.Client(compat=compat)

    asyncio.run(client.sync(lock_file))

    assert [url for url, _ in compat.fetch_calls] == [wheel_url]
    assert len(compat.installed) == 1
    assert compat.installed[0][0] == "local_lock_pkg-0.1.0-py3-none-any.whl"


def test_client_sync_rejects_corrupted_wheel_hash():
    wheel_bytes = _make_wheel_bytes("demo-pkg", "1.2.3")
    wheel_url = "https://example.com/wheels/demo_pkg-1.2.3-py3-none-any.whl"
    lock_url = "https://example.com/pylock.toml"
    lock_content = f"""
lock-version = "1.0"
created-by = "pip"

[[packages]]
name = "demo-pkg"
version = "1.2.3"

[[packages.wheels]]
url = "{wheel_url}"
hashes = {{ sha256 = "0000000000000000000000000000000000000000000000000000000000000000" }}
""".encode()

    compat = _MemoryCompatLayer({lock_url: lock_content, wheel_url: wheel_bytes})
    client = micropip.Client(compat=compat)

    with pytest.raises(RuntimeError, match="Invalid sha256 checksum"):
        asyncio.run(client.sync(lock_url))

    assert compat.installed == []


def test_client_sync_sha512_only_and_uppercase_hex():
    wheel_bytes = _make_wheel_bytes("demo-pkg", "1.2.3")
    sha512_upper = hashlib.sha512(wheel_bytes).hexdigest().upper()
    wheel_url = "https://example.com/wheels/demo_pkg-1.2.3-py3-none-any.whl"
    lock_url = "https://example.com/pylock.toml"
    lock_content = f"""
lock-version = "1.0"
created-by = "pip"

[[packages]]
name = "demo-pkg"
version = "1.2.3"

[[packages.wheels]]
url = "{wheel_url}"
hashes = {{ SHA512 = "{sha512_upper}" }}
""".encode()

    compat = _MemoryCompatLayer({lock_url: lock_content, wheel_url: wheel_bytes})
    client = micropip.Client(compat=compat)

    asyncio.run(client.sync(lock_url))

    assert len(compat.installed) == 1
    filename, metadata = compat.installed[0]
    assert filename == "demo_pkg-1.2.3-py3-none-any.whl"
    assert metadata is not None
    assert metadata["PYODIDE_SOURCE"] == wheel_url
    assert metadata["PYODIDE_SHA256"] == hashlib.sha256(wheel_bytes).hexdigest()


def test_resolve_pylock_conflicting_duplicate_hash_keys():
    toml_content = """
lock-version = "1.0"
created-by = "pip"

[[packages]]
name = "foo"
version = "1.0.0"

[[packages.wheels]]
url = "https://example.com/foo-1.0.0-py3-none-any.whl"
hashes = { sha256 = "aaaa", SHA256 = "bbbb" }
"""
    with pytest.raises(ValueError, match="Conflicting 'sha256' hashes"):
        resolve_pylock(toml_content, installed={})
