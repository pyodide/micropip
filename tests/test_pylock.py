import asyncio
import hashlib
import io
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


def _pylock(body: str, *, version: str = "1.0") -> str:
    return f'lock-version = "{version}"\ncreated-by = "pip"\n{body}'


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


def test_resolve_pylock_selection():
    toml_content = _pylock("""
[[packages]]
name = "numpy"
version = "2.0.0"
[[packages.wheels]]
url = "https://example.com/numpy-2.0.0-cp313-cp313-manylinux_2_17_x86_64.whl"
hashes = { sha256 = "1111" }
[[packages.wheels]]
url = "https://example.com/numpy-2.0.0-cp313-cp313-pyemscripten_2024_0_wasm32.whl"
size = 93083
hashes = { sha256 = "2222" }

[[packages]]
name = "win-only"
version = "1.0.0"
marker = "sys_platform == 'win32'"
[[packages.wheels]]
url = "https://example.com/win_only-1.0.0-py3-none-any.whl"
hashes = { sha256 = "3333" }
""")
    wasm_tags = [
        Tag("cp313", "cp313", "pyemscripten_2024_0_wasm32"),
        Tag("py3", "none", "any"),
    ]
    res = resolve_pylock(
        toml_content,
        environment={"sys_platform": "emscripten"},
        tags=wasm_tags,
        installed={},
    )
    assert res.lockfile_packages == []
    assert [w.filename for w in res.wheels] == [
        "numpy-2.0.0-cp313-cp313-pyemscripten_2024_0_wasm32.whl"
    ]
    assert res.wheels[0].size == 93083
    assert res.wheels[0].source == res.wheels[0].url


@pytest.mark.parametrize(
    ("toml_content", "match"),
    [
        (_pylock("packages = []", version="2.0"), "not supported"),
        (
            _pylock(
                '[[packages]]\nname = "foo"\nversion = "1.0.0"\n'
                '[packages.sdist]\nurl = "https://example.com/foo-1.0.0.tar.gz"\n'
                'hashes = { sha256 = "1111" }\n'
            ),
            "source distribution",
        ),
        (
            _pylock(
                '[[packages]]\nname = "foo"\n'
                '[packages.vcs]\ntype = "git"\nurl = "https://example.com/foo.git"\n'
                'commit-id = "abcdef1234567890"\n'
            ),
            "only supports installing wheels",
        ),
        (
            _pylock(
                '[[packages]]\nname = "foo"\n'
                '[packages.archive]\nurl = "https://example.com/foo-1.0.0-py3-none-any.whl"\n'
                'hashes = { sha256 = "1111" }\n'
            ),
            "archive",
        ),
        (
            _pylock(
                '[[packages]]\nname = "foo"\nversion = "1.0.0"\n'
                '[[packages.wheels]]\npath = "./foo-1.0.0-py3-none-any.whl"\n'
                'hashes = { sha256 = "1111" }\n'
            ),
            "has no 'url'",
        ),
        (
            _pylock(
                '[[packages]]\nname = "foo"\nversion = "1.0.0"\n'
                '[[packages.wheels]]\nurl = "https://example.com/foo-1.0.0-py3-none-any.whl"\n'
                'hashes = { sha256 = "aaaa", SHA256 = "bbbb" }\n'
            ),
            "Conflicting 'sha256' hashes",
        ),
    ],
)
def test_resolve_pylock_errors(toml_content, match):
    with pytest.raises(ValueError, match=match):
        resolve_pylock(toml_content, installed={})


def test_resolve_pylock_installed_packages():
    toml_content = _pylock(
        '[[packages]]\nname = "foo"\nversion = "1.0.0"\n'
        '[[packages.wheels]]\nurl = "https://example.com/foo-1.0.0-py3-none-any.whl"\n'
        'hashes = { sha256 = "1111" }\n'
    )
    assert resolve_pylock(toml_content, installed={"foo": "1.0.0"}).wheels == []

    with pytest.raises(ValueError, match="already installed"):
        resolve_pylock(toml_content, installed={"foo": "0.9.0"}, reinstall=False)

    res = resolve_pylock(toml_content, installed={"foo": "0.9.0"}, reinstall=True)
    assert [w.name for w in res.wheels] == ["foo"]
    assert res.reinstall is True


def test_client_sync_from_url_and_path(tmp_path: Path):
    wheel_bytes = _make_wheel_bytes("demo-pkg", "1.2.3")
    sha256 = hashlib.sha256(wheel_bytes).hexdigest()
    sha512_upper = hashlib.sha512(wheel_bytes).hexdigest().upper()
    wheel_url = "https://example.com/wheels/demo_pkg-1.2.3-py3-none-any.whl"
    lock_url = "https://example.com/pylock.toml"
    lock_toml = _pylock(
        f'[[packages]]\nname = "demo-pkg"\nversion = "1.2.3"\n'
        f'[[packages.wheels]]\nurl = "{wheel_url}"\n'
        f'hashes = {{ sha256 = "{sha256}", SHA512 = "{sha512_upper}" }}\n'
    )

    # Sync from URL (with credentials, ignoring pyodide-lock.json)
    compat = _MemoryCompatLayer(
        {lock_url: lock_toml.encode(), wheel_url: wheel_bytes},
        lockfile=_FailIfUsedLockFile(),
    )
    asyncio.run(micropip.Client(compat=compat).sync(lock_url, credentials="include"))

    assert [url for url, _ in compat.fetch_calls] == [lock_url, wheel_url]
    assert all(opts.credentials == "include" for _, opts in compat.fetch_calls)
    filename, metadata = compat.installed[0]
    assert filename == "demo_pkg-1.2.3-py3-none-any.whl"
    assert metadata is not None
    assert metadata["PYODIDE_SOURCE"] == wheel_url
    assert metadata["PYODIDE_SHA256"] == sha256
    assert compat.loaded_packages() == {"demo-pkg": wheel_url}

    # Sync from local Path
    lock_file = tmp_path / "pylock.toml"
    lock_file.write_text(lock_toml, encoding="utf-8")
    path_compat = _MemoryCompatLayer({wheel_url: wheel_bytes})
    asyncio.run(micropip.Client(compat=path_compat).sync(lock_file))
    assert [url for url, _ in path_compat.fetch_calls] == [wheel_url]
    assert [fn for fn, _ in path_compat.installed] == [filename]


def test_client_sync_rejects_corrupted_hash():
    wheel_bytes = _make_wheel_bytes("demo-pkg", "1.2.3")
    wheel_url = "https://example.com/wheels/demo_pkg-1.2.3-py3-none-any.whl"
    lock_url = "https://example.com/pylock.toml"
    bad_lock = _pylock(
        f'[[packages]]\nname = "demo-pkg"\nversion = "1.2.3"\n'
        f'[[packages.wheels]]\nurl = "{wheel_url}"\n'
        f'hashes = {{ sha256 = "{"0" * 64}" }}\n'
    ).encode()

    compat = _MemoryCompatLayer({lock_url: bad_lock, wheel_url: wheel_bytes})
    with pytest.raises(RuntimeError, match="Invalid sha256 checksum"):
        asyncio.run(micropip.Client(compat=compat).sync(lock_url))
    assert compat.installed == []
