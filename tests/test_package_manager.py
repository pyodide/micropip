import pytest
from pytest_pyodide import run_in_pyodide

import micropip.package_index as package_index


def test_set_index_urls(host_package_manager):
    manager = host_package_manager

    default_index_urls = package_index.DEFAULT_INDEX_URLS
    assert manager.index_urls == default_index_urls

    valid_url1 = "https://pkg-index.com/{package_name}/json/"
    valid_url2 = "https://another-pkg-index.com/{package_name}"
    valid_url3 = "https://another-pkg-index.com/simple/"
    try:
        manager.set_index_urls(valid_url1)
        assert manager.index_urls == [valid_url1]

        manager.set_index_urls([valid_url1, valid_url2, valid_url3])
        assert manager.index_urls == [valid_url1, valid_url2, valid_url3]
    finally:
        manager.set_index_urls(default_index_urls)
        assert manager.index_urls == default_index_urls


def test_list_packages(selenium_standalone_micropip, fake_index):
    wheel = fake_index.add_pkg_version("dummy")

    @run_in_pyodide
    async def run(selenium, wheel_url):
        from micropip import Client

        manager = Client()
        await manager.install(wheel_url)

        pkg_list = manager.list_packages()
        assert "dummy" in pkg_list
        assert pkg_list["dummy"].source.lower() == wheel_url.lower()

    run(selenium_standalone_micropip, wheel.url)


def test_custom_index_url(selenium_standalone_micropip, fake_index):
    fake_index.add_pkg_version("dummy")

    @run_in_pyodide
    async def run(selenium, index_url):
        from micropip import Client

        manager = Client()
        manager.set_index_urls([index_url])
        await manager.install("dummy")

        assert "dummy" in manager.list_packages()

    run(selenium_standalone_micropip, fake_index.url)


@pytest.mark.asyncio
async def test_resolver_factory_with_settings(host_compat_layer):
    """``resolver`` is a factory, so settings can be passed with functools.partial."""
    import functools

    from micropip import Client
    from micropip.resolution import Resolution
    from micropip.resolver import Resolver

    calls = []

    class PinningResolver(Resolver):
        def __init__(self, compat_layer, request, *, pin):
            super().__init__(compat_layer, request)
            calls.append((compat_layer, request.requirements, pin))

        async def resolve(self):
            return Resolution()

    client = Client(
        compat=host_compat_layer,
        resolver=functools.partial(PinningResolver, pin="dummy==1.0"),
    )
    await client.resolve("dummy")
    assert calls == [(host_compat_layer, ["dummy"], "dummy==1.0")]

    # A subclass of Client can still set the factory as a class attribute
    class MyClient(Client):
        resolver = staticmethod(functools.partial(PinningResolver, pin="other"))

    await MyClient(compat=host_compat_layer).resolve("dummy")
    assert calls[-1][2] == "other"


def test_custom_resolver_and_installer(selenium_standalone_micropip, fake_index):
    fake_index.add_pkg_version("dummy")

    @run_in_pyodide
    async def run(selenium, index_url):
        from micropip import Client
        from micropip.installer import Installer
        from micropip.resolver import Resolver

        queried = []
        installed = []

        class MyResolver(Resolver):
            async def query_package(self, name, index_urls=None):
                queried.append(name)
                return await super().query_package(name, index_urls)

        class MyInstaller(Installer):
            async def install_wheel(self, wheel, target):
                installed.append(wheel.name)
                await super().install_wheel(wheel, target)

        manager = Client(resolver=MyResolver, installer=MyInstaller)
        manager.set_index_urls([index_url])
        await manager.install("dummy")

        assert queried == ["dummy"]
        assert installed == ["dummy"]
        assert "dummy" in manager.list_packages()

    run(selenium_standalone_micropip, fake_index.url)


def test_custom_compatibility_layer(selenium_standalone_micropip, fake_index):
    wheel = fake_index.add_pkg_version("dummy")

    @run_in_pyodide
    async def run(selenium, index_url, wheel_url):
        import micropip
        from micropip.compat import PyodideCompatibilityLayer

        class CachedCompatibilityLayer(PyodideCompatibilityLayer):
            def __init__(self, cache):
                super().__init__()
                self.cache = cache

            async def fetch(self, url, options):
                if url not in self.cache:
                    self.cache[url] = await super().fetch(url, options)
                return self.cache[url]

        cache: dict[str, bytes] = {}
        client = micropip.Client(compat=CachedCompatibilityLayer(cache))
        client.set_index_urls([index_url])
        await client.install("dummy")

        assert wheel_url in cache
        assert "dummy" in client.list_packages()

    run(selenium_standalone_micropip, fake_index.url, wheel.url)


def test_compatibility_layer_without_lockfile(selenium_standalone_micropip, fake_index):
    fake_index.add_pkg_version("dummy")

    @run_in_pyodide
    async def run(selenium, index_url):
        import pytest

        import micropip
        from micropip.compat import PyodideCompatibilityLayer

        class NoLockFileLayer(PyodideCompatibilityLayer):
            def __init__(self):
                super().__init__()
                self.lockfile = None

        client = micropip.Client(compat=NoLockFileLayer())
        client.set_index_urls([index_url])

        await client.install("dummy")
        assert "dummy" in client.list_packages()

        # "regex" is in Pyodide's lock file, but not on the index
        with pytest.raises(ValueError, match="Can't fetch metadata for 'regex'"):
            await client.install("regex")

        with pytest.raises(RuntimeError, match="needs a lock file"):
            client.freeze()

    run(selenium_standalone_micropip, fake_index.url)


def test_custom_lockfile(selenium_standalone_micropip):
    @run_in_pyodide
    async def run(selenium):
        import micropip
        from micropip.compat import LockedPackage, LockFile, PyodideCompatibilityLayer

        class InMemoryLockFile(LockFile):
            def __init__(self):
                self.loaded = []

            def __iter__(self):
                return iter([LockedPackage(name="fake-locked-pkg", version="1.0.0")])

            def get(self, name):
                if name == "fake-locked-pkg":
                    return LockedPackage(name=name, version="1.0.0")
                return None

            async def load(self, names):
                self.loaded.extend(names)
                return names

            def freeze(self):
                return "custom lock file"

        lockfile = InMemoryLockFile()

        class CustomLockFileLayer(PyodideCompatibilityLayer):
            def __init__(self):
                super().__init__()
                self.lockfile = lockfile

        client = micropip.Client(compat=CustomLockFileLayer())
        await client.install("fake-locked-pkg")

        assert lockfile.loaded == ["fake-locked-pkg"]
        assert client.freeze() == "custom lock file"

    run(selenium_standalone_micropip)


def test_compat_module_outside_pyodide():
    import micropip
    import micropip.compat
    from micropip.package_manager import PackageManager

    assert PackageManager is micropip.Client
    assert micropip.compat.__all__ == [
        "CompatibilityLayer",
        "FetchOptions",
        "FetchResponse",
        "LockFile",
        "LockedPackage",
    ]

    with pytest.raises(ImportError, match="only available in the Pyodide runtime"):
        from micropip.compat import PyodideCompatibilityLayer  # noqa: F401

    with pytest.raises(RuntimeError, match="not running in Pyodide"):
        micropip.Client().list_packages()


def test_pyodide_lockfile_iter(selenium_standalone_micropip):
    @run_in_pyodide
    def run(selenium):
        from pyodide_js._api import lockfile_packages

        from micropip._compat import get_default_compatibility_layer

        lockfile = get_default_compatibility_layer().lockfile
        packages = {p.name: p for p in lockfile}

        raw = lockfile_packages.to_py()
        assert set(packages) == set(raw)
        numpy = packages["numpy"]
        assert numpy.version == raw["numpy"]["version"]
        assert numpy.requires == raw["numpy"]["depends"]

    run(selenium_standalone_micropip)


def test_runtime_wheel_matches_lock(selenium_standalone_micropip):
    @run_in_pyodide
    async def run(selenium):
        from pyodide_js._api import lockfile_packages

        from micropip.compat import FetchOptions, PyodideCompatibilityLayer

        layer = PyodideCompatibilityLayer()
        lock = layer.lockfile
        package = lockfile_packages.to_py()["pyparsing"]

        wheel = lock.get_wheel("pyparsing")
        assert wheel.has_metadata

        response = await layer.fetch(wheel.url, FetchOptions())
        wheel.set_data(response.content)
        wheel.validate_checksum()

        assert wheel.filename == package["file_name"]
        assert wheel.sha256 == package["sha256"]
        assert lock.get_wheel("absent") is None

        # A runtime can rebuild a wheel without changing the filename.
        lock.packages["pyparsing"]["sha256"] = "0" * 64
        assert not lock.get_wheel("pyparsing").has_metadata

    run(selenium_standalone_micropip)


def test_lockfile_must_be_iterable():
    import pytest

    from micropip.compat import LockFile

    class NotIterable(LockFile):
        def get(self, name):
            return None

        async def load(self, names):
            return names

        def freeze(self):
            return ""

    with pytest.raises(TypeError, match="__iter__"):
        NotIterable()
