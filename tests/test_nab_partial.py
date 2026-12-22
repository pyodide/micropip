"""Keep the earliest compatible requests when a complete plan fails."""

import pytest
from fake_index import FakePackageIndex
from host_compat import DictLockFile, HostCompatibilityLayer

from micropip.compat import LockedPackage
from micropip.nab import NabResolver
from micropip.resolution import ResolveRequest

pytestmark = pytest.mark.asyncio


async def test_conflict_and_partial_result(nab_client, fake_index):
    fake_index.add_pkg_version("demo", "1")
    fake_index.add_pkg_version("demo", "2")
    fake_index.add_pkg_version("extra-pkg")

    with pytest.raises(ValueError, match="demo"):
        await nab_client.resolve(["demo<2", "demo>=2"])

    result = await nab_client.resolve(
        ["demo<2", "demo>=2", "missing", "extra_pkg"], keep_going=True
    )

    assert [str(req) for req in result.failed] == ["demo>=2", "missing"]
    assert {p.name for p in result.packages} == {"demo", "extra-pkg"}
    assert result.requested_by["demo"] == ["demo<2"]


async def test_install_rejects_conflicting_pins_before_download(
    nab_client, host_compat_layer, fake_index
):
    first = fake_index.add_pkg_version("demo", "1")
    second = fake_index.add_pkg_version("demo", "2")

    with pytest.raises(ValueError, match="Could not resolve .*demo==2"):
        await nab_client.install(["demo==1", "demo==2"], keep_going=True)

    assert first.url not in host_compat_layer.urls
    assert second.url not in host_compat_layer.urls


async def test_all_roots_rejected_preserves_install_options(host_compat_layer):
    request = ResolveRequest(
        requirements=["missing"],
        installed={},
        index_urls=["PYODIDE"],
        keep_going=True,
        reinstall=True,
    )

    plan = await NabResolver(host_compat_layer, request).resolve()

    assert [req.name for req in plan.failed] == ["missing"]
    assert not plan.packages
    assert plan.reinstall
    assert plan.fetch_options is request.fetch_options


async def test_rejected_extra_does_not_leak(nab_client, fake_index):
    fake_index.add_pkg_version("app", extras={"broken": ["missing"], "works": ["ok"]})
    fake_index.add_pkg_version("ok")

    plan = await nab_client.resolve(
        ["app", "app[works]", "app[broken]"], keep_going=True
    )

    assert [str(req) for req in plan.failed] == ["missing", "app[broken]"]
    assert plan.requested_by == {"app": ["app", "app[works]"], "ok": ["app[works]"]}


async def test_partial_result_does_not_retry_unrelated_versions(
    nab_client, host_compat_layer, fake_index
):
    older = fake_index.add_pkg_version("viewer", "1", pep658=False)
    latest = fake_index.add_pkg_version("viewer", "2")
    fake_index.add_pkg_version("broken", requirements=["absent-a", "absent-b"])

    plan = await nab_client.resolve(["viewer", "broken"], keep_going=True)

    assert [str(req) for req in plan.failed] == ["absent-a", "absent-b", "broken"]
    assert [wheel.url for wheel in plan.wheels] == [latest.url]
    assert older.url not in host_compat_layer.urls


async def test_partial_result_checks_each_root_bound(nab_client, fake_index):
    wheel = fake_index.add_pkg_version("reader", "1")
    fake_index.add_pkg_version("native", tag="cp39-cp39-win_amd64")

    result = await nab_client.resolve(
        ["reader>=2", "native", "Reader", "missing"], keep_going=True
    )

    assert [str(req) for req in result.failed] == ["reader>=2", "native", "missing"]
    assert [w.url for w in result.wheels] == [wheel.url]
    assert result.requested_by == {"reader": ["Reader"]}


async def test_partial_result_preserves_direct_sources_without_an_index(
    nab_client, fake_index
):
    reader = fake_index.add_pkg_version("reader")
    tool = fake_index.add_pkg_version("tool")

    result = await nab_client.resolve(
        [reader.url, "reader", "absent", "tool"],
        index_urls=["PYODIDE"],
        constraints=[f"tool @ {tool.url}"],
        keep_going=True,
    )

    assert [str(req) for req in result.failed] == ["absent"]
    assert result.requested_by == {"reader": [reader.url, "reader"], "tool": ["tool"]}
    assert {w.url for w in result.wheels} == {reader.url, tool.url}


async def test_partial_result_checks_other_sources(nab_client, fake_index, httpserver):
    fallback = FakePackageIndex(httpserver)
    wheel = fallback.add_pkg_version("other", "1")
    direct = fallback.add_pkg_version("direct", "1")
    nab_client.compat_layer.lockfile = DictLockFile(
        {"runtime": LockedPackage("runtime", "1")}
    )

    plan = await nab_client.resolve(
        ["absent", "runtime", "other==1", direct.url, "missing"],
        index_urls=[fake_index.url, "PYODIDE", fallback.url],
        keep_going=True,
    )

    assert [str(req) for req in plan.failed] == ["absent", "missing"]
    assert {w.url for w in plan.wheels} == {wheel.url, direct.url}
    assert [p.name for p in plan.lockfile_packages] == ["runtime"]
    assert plan.requested_by["other"] == ["other==1"]


@pytest.mark.parametrize("installed", [True, False])
async def test_failed_upgrade_can_still_use_existing_version(
    host_compat_layer, fake_index, installed
):
    if not installed:
        host_compat_layer.lockfile = DictLockFile(
            {"viewer": LockedPackage("viewer", "1")}
        )

    request = ResolveRequest(
        requirements=["viewer>1", "absent", "viewer"],
        index_urls=[fake_index.url],
        installed={"viewer": "1"} if installed else {},
        reinstall=True,
        keep_going=True,
    )

    plan = await NabResolver(host_compat_layer, request).resolve()

    assert [str(req) for req in plan.failed] == ["viewer>1", "absent"]
    assert not plan.wheels
    assert [p.name for p in plan.lockfile_packages] == ([] if installed else ["viewer"])


@pytest.mark.parametrize("reinstall", [True, False])
async def test_partial_replacements_keep_compatible_installations(
    fake_index, reinstall
):
    layer = HostCompatibilityLayer()
    layer.lockfile = DictLockFile({"locked": LockedPackage("locked", "1")})
    runtime_update = fake_index.add_pkg_version("locked", "2")
    installed_update = fake_index.add_pkg_version("plugin", "2")
    request = ResolveRequest(
        requirements=["locked>=2", "plugin>=2", "present", "absent"],
        index_urls=["PYODIDE", fake_index.url],
        installed={"plugin": "1", "present": "1"},
        reinstall=reinstall,
        keep_going=True,
    )

    result = await NabResolver(layer, request).resolve()

    assert not any("present" in url for url in layer.urls)
    if reinstall:
        assert [str(req) for req in result.failed] == ["absent"]
        assert {w.url for w in result.wheels} == {
            runtime_update.url,
            installed_update.url,
        }
    else:
        assert [str(req) for req in result.failed] == ["plugin>=2", "absent"]
        assert [w.url for w in result.wheels] == [runtime_update.url]
        assert not any("plugin" in url for url in layer.urls)
