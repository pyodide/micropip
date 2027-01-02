# isort: skip_file

from pytest_pyodide import run_in_pyodide
from micropip._vendored.packaging.src.packaging.utils import parse_wheel_filename

TEST_PACKAGE_NAME = "test-wheel-uninstall"


def test_basic(selenium_standalone_micropip, wheel_catalog):
    @run_in_pyodide()
    async def run(selenium, pkg_name, import_name, wheel_url):
        import importlib.metadata
        import sys

        import micropip

        await micropip.install(wheel_url)

        assert pkg_name in micropip.list()
        assert import_name not in sys.modules

        __import__(import_name)
        assert import_name in sys.modules

        micropip.uninstall(pkg_name)
        del sys.modules[import_name]

        # 1. Check that the module is not available with import statement
        try:
            __import__(import_name)
        except ImportError:
            pass
        else:
            raise AssertionError(f"{pkg_name} should not be available")

        # 2. Check that the module is not available with importlib.metadata
        for dist in importlib.metadata.distributions():
            if dist.name == pkg_name:
                raise AssertionError(f"{pkg_name} should not be available")

        # 3. Check that the module is not available with micropip.list()
        assert pkg_name not in micropip.list()

    test_wheel = wheel_catalog.get(TEST_PACKAGE_NAME)

    run(
        selenium_standalone_micropip,
        test_wheel.name,
        test_wheel.top_level,
        test_wheel.url,
    )


def test_files(selenium_standalone_micropip, wheel_catalog):
    """
    Check all files are removed after uninstallation.
    """

    @run_in_pyodide()
    async def run(selenium, pkg_name, wheel_url):
        import importlib.metadata
        from pathlib import Path

        import micropip
        from micropip._utils import get_dist_info

        await micropip.install(wheel_url)
        assert pkg_name in micropip.list()

        dist = importlib.metadata.distribution(pkg_name)
        dist_info = get_dist_info(dist)
        files = dist.files
        assert files is not None

        for file in files:
            path = Path(file.locate())
            assert path.is_file(), f"{path} is not a file"

        assert dist_info.is_dir(), f"{dist_info} is not a directory"

        micropip.uninstall(pkg_name)

        for file in files:
            path = Path(file.locate())
            assert not path.is_file(), f"{path} still exists after removal"

        assert not dist_info.is_dir(), f"{dist_info} still exists after removal"

    test_wheel = wheel_catalog.get(TEST_PACKAGE_NAME)

    run(
        selenium_standalone_micropip,
        test_wheel.name,
        test_wheel.url,
    )


def test_install_again(selenium_standalone_micropip, wheel_catalog):
    """
    Check that uninstalling and installing again works.
    """

    @run_in_pyodide()
    async def run(selenium, pkg_name, import_name, wheel_url):
        import sys

        import micropip

        await micropip.install(wheel_url)

        assert pkg_name in micropip.list()

        __import__(import_name)

        micropip.uninstall(pkg_name)

        assert pkg_name not in micropip.list()

        del sys.modules[import_name]

        try:
            __import__(import_name)
        except ImportError:
            pass
        else:
            raise AssertionError(f"{pkg_name} should not be available")

        await micropip.install(wheel_url)

        assert pkg_name in micropip.list()
        __import__(import_name)

    test_wheel = wheel_catalog.get(TEST_PACKAGE_NAME)

    run(
        selenium_standalone_micropip,
        test_wheel.name,
        test_wheel.top_level,
        test_wheel.url,
    )


def test_warning_not_installed(selenium_standalone_micropip):
    """
    Test warning when trying to uninstall a package that is not installed.
    """

    @run_in_pyodide()
    async def run(selenium):
        import micropip

        import contextlib
        import io

        with io.StringIO() as buf, contextlib.redirect_stdout(buf):
            micropip.uninstall("no-such-package")

            captured = buf.getvalue()
            logs = captured.strip().split("\n")
            assert len(logs) == 1
            assert "Skipping 'no-such-package' as it is not installed." in logs[0]

    run(selenium_standalone_micropip)


def test_warning_remaining_file(selenium_standalone_micropip, wheel_catalog):
    """
    Test warning when there are remaining files after uninstallation.
    """

    @run_in_pyodide()
    async def run(selenium, pkg_name, wheel_url):
        from importlib.metadata import distribution
        import micropip
        from micropip._utils import get_root
        import contextlib
        import io

        with io.StringIO() as buf, contextlib.redirect_stdout(buf):
            await micropip.install(wheel_url)
            assert pkg_name in micropip.list()

            pkg_dir = get_root(distribution(pkg_name)) / "deep"
            (pkg_dir / "extra-file.txt").touch()

            micropip.uninstall(pkg_name)

            captured = buf.getvalue()
            logs = captured.strip().split("\n")

            assert len(logs) == 1
            assert "is not empty after uninstallation" in logs[0]

    test_wheel = wheel_catalog.get(TEST_PACKAGE_NAME)

    run(
        selenium_standalone_micropip,
        test_wheel.name,
        test_wheel.url,
    )


def test_pyodide_repodata(selenium_standalone_micropip):
    """
    Test micropip.uninstall handles packages in repodata.json
    """

    @run_in_pyodide()
    async def run(selenium):
        import micropip
        import pyodide_js

        await pyodide_js.loadPackage("pytest")
        micropip.uninstall("pytest")
        assert "pytest" not in micropip.list()

        try:
            __import__("pytest")
        except ImportError:
            pass
        else:
            raise AssertionError("pytest should not be available")

        await pyodide_js.loadPackage("pytest")
        assert "pytest" in micropip.list()

        __import__("pytest")

    run(selenium_standalone_micropip)


def test_logging(selenium_standalone_micropip, wheel_catalog):
    snowballstemmer_wheel = wheel_catalog.get("snowballstemmer")
    wheel_url = snowballstemmer_wheel.url
    name, version, _, _ = parse_wheel_filename(snowballstemmer_wheel.filename)

    @run_in_pyodide(packages=["micropip"])
    async def run_test(selenium, url, name, version):
        import micropip
        import contextlib
        import io

        with io.StringIO() as buf, contextlib.redirect_stdout(buf):
            await micropip.install(url)
            micropip.uninstall("snowballstemmer", verbose=True)

            captured = buf.getvalue()

            assert f"Found existing installation: {name} {version}" in captured
            assert f"Successfully uninstalled {name}-{version}" in captured

    run_test(selenium_standalone_micropip, wheel_url, name, version)
