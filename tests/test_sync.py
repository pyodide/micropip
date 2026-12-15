import hashlib

from pytest_pyodide import run_in_pyodide


def _serve_pylock(httpserver, content: str, path: str = "/pylock.toml") -> str:
    httpserver.expect_request(path).respond_with_data(
        content,
        content_type="text/plain",
        headers={"Access-Control-Allow-Origin": "*"},
    )
    return httpserver.url_for(path)


def test_sync_from_url(selenium_standalone_micropip, fake_index, httpserver):
    # pkg-a declares a dependency on unlisted-dep, which is NOT in pylock.toml.
    # sync() must NOT perform dependency resolution.
    pkg_a = fake_index.add_pkg_version(
        "pkg-a",
        "1.0.0",
        requirements=["unlisted-dep"],
        files={"pkg_a/__init__.py": "VALUE = 'a'\n"},
    )
    pkg_b = fake_index.add_pkg_version(
        "pkg-b",
        "2.0.0",
        files={"pkg_b/__init__.py": "VALUE = 'b'\n"},
    )
    fake_index.add_pkg_version("unlisted-dep", "1.0.0")

    lock_content = f"""
lock-version = "1.0"
created-by = "pip"

[[packages]]
name = "pkg-a"
version = "1.0.0"

[[packages.wheels]]
url = "{pkg_a.url}"
hashes = {{ sha256 = "{hashlib.sha256(pkg_a.content).hexdigest()}" }}

[[packages]]
name = "pkg-b"
version = "2.0.0"

[[packages.wheels]]
url = "{pkg_b.url}"
hashes = {{ sha256 = "{hashlib.sha256(pkg_b.content).hexdigest()}" }}
"""
    lock_url = _serve_pylock(httpserver, lock_content)

    @run_in_pyodide
    async def run(selenium, lock_url, url_a, url_b):
        import micropip

        await micropip.sync(lock_url)

        import pkg_a
        import pkg_b

        assert pkg_a.VALUE == "a"
        assert pkg_b.VALUE == "b"

        installed = micropip.list()
        assert "pkg-a" in installed
        assert "pkg-b" in installed
        assert "unlisted-dep" not in installed
        assert installed["pkg-a"].source == url_a
        assert installed["pkg-b"].source == url_b

    run(selenium_standalone_micropip, lock_url, pkg_a.url, pkg_b.url)


def test_sync_from_path_and_emfs(selenium_standalone_micropip, fake_index):
    pkg_path = fake_index.add_pkg_version(
        "from-path", "1.0.0", files={"from_path/__init__.py": "OK = True\n"}
    )
    pkg_emfs = fake_index.add_pkg_version(
        "from-emfs", "1.0.0", files={"from_emfs/__init__.py": "OK = True\n"}
    )

    lock_path_toml = f"""
lock-version = "1.0"
created-by = "uv"

[[packages]]
name = "from-path"
version = "1.0.0"

[[packages.wheels]]
url = "{pkg_path.url}"
hashes = {{ sha256 = "{hashlib.sha256(pkg_path.content).hexdigest()}" }}
"""
    lock_emfs_toml = f"""
lock-version = "1.0"
created-by = "uv"

[[packages]]
name = "from-emfs"
version = "1.0.0"

[[packages.wheels]]
url = "{pkg_emfs.url}"
hashes = {{ sha256 = "{hashlib.sha256(pkg_emfs.content).hexdigest()}" }}
"""

    @run_in_pyodide
    async def run(selenium, lock_path_toml, lock_emfs_toml):
        from pathlib import Path

        import micropip

        p1 = Path("/tmp/pylock.path.toml")
        p1.write_text(lock_path_toml, encoding="utf-8")
        await micropip.sync(p1)

        p2 = Path("/tmp/pylock.emfs.toml")
        p2.write_text(lock_emfs_toml, encoding="utf-8")
        await micropip.sync("emfs:/tmp/pylock.emfs.toml")

        import from_emfs
        import from_path

        assert from_path.OK is True
        assert from_emfs.OK is True

    run(selenium_standalone_micropip, lock_path_toml, lock_emfs_toml)


def test_sync_hash_mismatch_fails(selenium_standalone_micropip, fake_index, httpserver):
    pkg = fake_index.add_pkg_version("bad-hash", "1.0.0")
    lock_content = f"""
lock-version = "1.0"
created-by = "pip"

[[packages]]
name = "bad-hash"
version = "1.0.0"

[[packages.wheels]]
url = "{pkg.url}"
hashes = {{ sha256 = "{'0' * 64}" }}
"""
    lock_url = _serve_pylock(httpserver, lock_content)

    @run_in_pyodide
    async def run(selenium, lock_url):
        import pytest

        import micropip

        with pytest.raises(RuntimeError, match="Invalid sha256 checksum"):
            await micropip.sync(lock_url)

        assert "bad-hash" not in micropip.list()

    run(selenium_standalone_micropip, lock_url)


def test_sync_reinstall(selenium_standalone_micropip, fake_index, httpserver):
    pkg_v1 = fake_index.add_pkg_version("upgradable", "1.0.0")
    pkg_v2 = fake_index.add_pkg_version("upgradable", "2.0.0")

    lock_v1 = f"""
lock-version = "1.0"
created-by = "pip"

[[packages]]
name = "upgradable"
version = "1.0.0"

[[packages.wheels]]
url = "{pkg_v1.url}"
hashes = {{ sha256 = "{hashlib.sha256(pkg_v1.content).hexdigest()}" }}
"""
    lock_v2 = f"""
lock-version = "1.0"
created-by = "pip"

[[packages]]
name = "upgradable"
version = "2.0.0"

[[packages.wheels]]
url = "{pkg_v2.url}"
hashes = {{ sha256 = "{hashlib.sha256(pkg_v2.content).hexdigest()}" }}
"""
    url_v1 = _serve_pylock(httpserver, lock_v1, "/pylock-v1.toml")
    url_v2 = _serve_pylock(httpserver, lock_v2, "/pylock-v2.toml")

    @run_in_pyodide
    async def run(selenium, url_v1, url_v2):
        import pytest

        import micropip

        await micropip.sync(url_v1)
        assert micropip.list()["upgradable"].version == "1.0.0"

        # Re-syncing same version is a no-op
        await micropip.sync(url_v1)
        assert micropip.list()["upgradable"].version == "1.0.0"

        # Different version without reinstall raises
        with pytest.raises(ValueError, match="already installed"):
            await micropip.sync(url_v2)

        # Different version with reinstall=True upgrades
        await micropip.sync(url_v2, reinstall=True)
        assert micropip.list()["upgradable"].version == "2.0.0"

    run(selenium_standalone_micropip, url_v1, url_v2)


def test_sync_markers_in_pyodide(selenium_standalone_micropip, fake_index, httpserver):
    emscripten_pkg = fake_index.add_pkg_version("emscripten-only", "1.0.0")
    win_pkg = fake_index.add_pkg_version("win-only", "1.0.0")

    lock_content = f"""
lock-version = "1.0"
created-by = "pip"

[[packages]]
name = "emscripten-only"
version = "1.0.0"
marker = "sys_platform == 'emscripten'"

[[packages.wheels]]
url = "{emscripten_pkg.url}"
hashes = {{ sha256 = "{hashlib.sha256(emscripten_pkg.content).hexdigest()}" }}

[[packages]]
name = "win-only"
version = "1.0.0"
marker = "sys_platform == 'win32'"

[[packages.wheels]]
url = "{win_pkg.url}"
hashes = {{ sha256 = "{hashlib.sha256(win_pkg.content).hexdigest()}" }}
"""
    lock_url = _serve_pylock(httpserver, lock_content)

    @run_in_pyodide
    async def run(selenium, lock_url):
        import micropip

        await micropip.sync(lock_url)

        installed = micropip.list()
        assert "emscripten-only" in installed
        assert "win-only" not in installed

    run(selenium_standalone_micropip, lock_url)
