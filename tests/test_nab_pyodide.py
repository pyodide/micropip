"""Install a backtracked plan in a fresh runtime with only micropip loaded."""

import hashlib

import pytest
from pytest_pyodide import run_in_pyodide


def test_nab_install(selenium_standalone_micropip, fake_index):
    fake_index.add_pkg_version("h2", "4")
    fake_index.add_pkg_version("standalone", "1")
    fake_index.add_pkg_version("workbook", "1", extras={"xlsx": ["writer[print]>=1"]})
    fake_index.add_pkg_version("writer", "1")
    fake_index.add_pkg_version("writer", "2", extras={"print": ["paper"]})
    fake_index.add_pkg_version("paper", "1")
    fake_index.add_pkg_version("viewer", "2", requirements=["renderer>=2"])
    fake_index.add_pkg_version("viewer", "1", requirements=["renderer<2"])
    fake_index.add_pkg_version(
        "renderer", "1", pep658=False, files={"renderer.py": "value = 42"}
    )

    @run_in_pyodide()
    async def run(selenium, index):
        import importlib
        import sys

        import micropip

        assert "nab_resolver" not in sys.modules
        assert "micropip._vendored.nab_resolver" not in sys.modules
        client = micropip.Client()

        satisfied = await client.resolve("micropip")
        fixed = await client.resolve(["numpy>=1", "scipy"], index_urls=["PYODIDE"])
        single = await client.resolve("standalone==1", index_urls=[index])
        simple = await client.resolve(
            ["Workbook[xlsx]", "standalone"], index_urls=[index]
        )
        partial = await client.resolve(
            ["Workbook[xlsx]", "missing", "standalone>1"],
            index_urls=[index],
            keep_going=True,
        )

        assert not satisfied.packages
        assert single.requested_by == {"standalone": ["standalone==1"]}
        assert not single.wheels[0].downloaded
        assert simple.requested_by == {
            "workbook": ["Workbook[xlsx]"],
            "writer": ["Workbook[xlsx]"],
            "paper": ["Workbook[xlsx]"],
            "standalone": ["standalone"],
        }
        assert {p.name: p.version for p in simple.packages} == {
            "workbook": "1",
            "writer": "2",
            "paper": "1",
            "standalone": "1",
        }
        assert not any(w.downloaded for w in simple.wheels)
        assert [str(req) for req in partial.failed] == ["missing", "standalone>1"]
        assert set(partial.requested_by) == {"workbook", "writer", "paper"}
        assert {p.name for p in fixed.lockfile_packages} == {"numpy", "scipy"}
        assert "micropip._vendored.nab_resolver.result" in sys.modules
        assert "micropip._vendored.nab_resolver.resolver" not in sys.modules

        # The runtime lock omits httpx's optional dependency on h2.
        extra = await client.resolve("httpx[http2]", index_urls=["PYODIDE", index])
        assert "h2" in {wheel.name for wheel in extra.wheels}
        assert "httpx" in {p.name for p in extra.lockfile_packages}

        plan = await client.resolve("viewer", index_urls=[index])

        assert {wheel.name: wheel.downloaded for wheel in plan.wheels} == {
            "viewer": False,
            "renderer": True,
        }
        assert "viewer" not in client.list_packages()
        assert "micropip._vendored.nab_resolver.resolver" in sys.modules
        assert "nab_resolver" not in sys.modules

        installed = {
            r.name: r.version async for r in client.install_resolution(plan) if r.ok
        }

        assert installed == {"viewer": "1", "renderer": "1"}
        assert importlib.import_module("renderer").value == 42

    run(selenium_standalone_micropip, fake_index.url)


def test_runtime_dependency_is_importable(selenium_standalone_micropip, fake_index):
    fake_index.add_pkg_version("web-client", requirements=["httpx"])

    @run_in_pyodide()
    async def run(selenium, index):
        import sys

        import micropip

        # The runtime supplies idna but omits it from HTTPX's dependencies.
        await micropip.install("web-client", index_urls=["PYODIDE", index])

        assert "micropip._vendored.nab_resolver.resolver" not in sys.modules

        import httpx

        assert httpx.URL("https://bücher.example/").host == "bücher.example"

    run(selenium_standalone_micropip, fake_index.url)


def test_node_package_cache(selenium_standalone_micropip, fake_index, tmp_path):
    if selenium_standalone_micropip.browser != "node":
        pytest.skip("Only Node uses a local package cache")

    wheel = fake_index.add_pkg_version("client", "1", requirements=["formatter"])
    fake_index.add_pkg_version("formatter")
    cache = tmp_path / "wheel cache #1"
    cache.mkdir()
    (cache / wheel.filename).write_bytes(wheel.content)
    digest = hashlib.sha256(wheel.content).hexdigest()

    @run_in_pyodide()
    async def run(selenium, directory, index, url, digest):
        from pyodide_js._api import config

        import micropip
        from micropip.compat import FetchOptions, PyodideCompatibilityLayer

        layer = PyodideCompatibilityLayer()
        layer.lockfile.base_url = directory
        layer.lockfile.packages["client"] = {
            "version": "1",
            "file_name": url.split("/")[-1],
            "sha256": digest,
            "depends": [],
        }

        local = layer.lockfile.get_wheel("client")
        response = await layer.fetch(local.url, FetchOptions())
        local.set_data(response.content)
        local.validate_checksum()

        # A missing cache entry should use the runtime's configured CDN.
        layer.lockfile.base_url = directory + "empty/"
        client = micropip.Client(compat=layer)
        original = config.cdnUrl
        try:
            config.cdnUrl = url.rsplit("/", 1)[0] + "/"
            plan = await client.resolve("client", index_urls=["PYODIDE", index])
        finally:
            config.cdnUrl = original

        assert [w.name for w in plan.wheels] == ["formatter"]
        assert [p.name for p in plan.lockfile_packages] == ["client"]

    run(selenium_standalone_micropip, f"{cache}/", fake_index.url, wheel.url, digest)


def test_top_level_install_backtracks(selenium_standalone_micropip, fake_index):
    fake_index.add_pkg_version("reader", "2", requirements=["codec>=2"])
    fake_index.add_pkg_version("reader", "1", requirements=["codec<2"])
    fake_index.add_pkg_version("codec", "1")
    fake_index.add_pkg_version("codec", "2")

    @run_in_pyodide()
    async def run(selenium, index):
        import pytest

        import micropip

        with pytest.raises(ValueError, match="codec"):
            await micropip.install(["codec<1", "reader"], index_urls=[index])

        assert "reader" not in micropip.list()
        assert "codec" not in micropip.list()

        await micropip.install(["codec<2", "reader"], index_urls=[index])

        installed = micropip.list()
        assert installed["reader"].version == "1"
        assert installed["codec"].version == "1"

    run(selenium_standalone_micropip, fake_index.url)


def test_runtime_dependencies_missing_from_lock(selenium_standalone_micropip):
    @run_in_pyodide()
    async def run(selenium):
        import sys

        from micropip.compat import PyodideCompatibilityLayer
        from micropip.nab import NabResolver
        from micropip.resolution import ResolveRequest

        # The test runner installs pytest. Model a fresh interpreter instead.
        layer = PyodideCompatibilityLayer()
        request = ResolveRequest(
            requirements=["anyio", "httpx", "pytest", "pandas", "nltk"],
            index_urls=["PYODIDE"],
            installed={},
        )

        plan = await NabResolver(layer, request).resolve()

        assert plan.requested_by["idna"] == ["anyio", "httpx"]
        assert plan.requested_by["packaging"] == ["pytest"]
        assert plan.requested_by["tzdata"] == ["pandas"]
        assert plan.requested_by["click"] == ["nltk"]
        assert "micropip._vendored.nab_resolver.resolver" not in sys.modules

        # A frozen lock can refer to the same verified wheel by absolute URL.
        package = layer.lockfile.packages["anyio"]
        original = layer.lockfile.get("anyio")
        package["file_name"] = "https://example.test/wheels/" + package["file_name"]

        assert layer.lockfile.get("anyio") == original

        package["file_name"] = "other.whl"
        assert layer.lockfile.get("anyio").requires == package["depends"]

    run(selenium_standalone_micropip)


def test_runtime_dependencies_outside_lock(selenium_standalone_micropip, fake_index):
    fake_index.add_pkg_version("mypy-extensions", "1.1")
    fake_index.add_pkg_version("pathspec", "1")

    @run_in_pyodide()
    async def run(selenium, index):
        import pytest

        import micropip

        client = micropip.Client()
        with pytest.raises(ValueError, match="mypy-extensions"):
            await client.resolve("mypy", index_urls=["PYODIDE"])

        plan = await client.resolve("mypy", index_urls=["PYODIDE", index])

        assert "mypy" in {p.name for p in plan.lockfile_packages}
        assert plan.requested_by["mypy-extensions"] == ["mypy"]

    run(selenium_standalone_micropip, fake_index.url)


def test_runtime_metadata_for_locked_extra(selenium_standalone_micropip, fake_index):
    fake_index.add_pkg_version("helper", "1")
    fake_index.add_pkg_version("base-helper", "1")

    @run_in_pyodide()
    async def run(selenium, index):
        import micropip
        from micropip.compat import PyodideCompatibilityLayer

        reads = []

        class RecordingLayer(PyodideCompatibilityLayer):
            async def fetch(self, url, options):
                reads.append(url)
                return await super().fetch(url, options)

        layer = RecordingLayer()
        lock = layer.lockfile
        package = lock.packages["pydantic"]
        # Model a custom build without a fallback in the bundled metadata.
        package["sha256"] = "a" * 64
        record = {
            "file_name": package["file_name"],
            "sha256": package["sha256"],
            "metadata": (
                "Requires-Dist: base-helper>=1\n"
                "Provides-Extra: custom\nRequires-Dist: helper; extra == 'custom'"
            ),
        }
        package["tool"] = {"micropip": record}
        client = micropip.Client(compat=layer)

        plain = await client.resolve("pydantic", index_urls=["PYODIDE", index])

        assert [w.name for w in plain.wheels] == ["base-helper"]
        assert reads == [f"{index}/base-helper/", plain.wheels[0].metadata_url]

        reads.clear()
        plan = await client.resolve("pydantic[custom]", index_urls=["PYODIDE", index])

        assert {w.name for w in plan.wheels} == {"base-helper", "helper"}
        assert "pydantic" in {p.name for p in plan.lockfile_packages}
        assert len(reads) == 4
        assert not any(url.endswith(".whl") for url in reads)

        record["sha256"] = "0" * 64
        assert not lock.get_wheel("pydantic").has_metadata
        assert "base-helper>=1" not in lock.get("pydantic").requires

        record["sha256"] = package["sha256"]
        record["file_name"] = "other.whl"
        assert not lock.get_wheel("pydantic").has_metadata

    run(selenium_standalone_micropip, fake_index.url)
