from pytest_pyodide import run_in_pyodide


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

        package = layer.lockfile.packages["anyio"]
        package["file_name"] = "other.whl"
        assert layer.lockfile.get("anyio").requires == package["depends"]

    run(selenium_standalone_micropip)
