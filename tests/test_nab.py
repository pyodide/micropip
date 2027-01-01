"""Resolve compatible versions and files through the client factory."""

import json
from typing import override

import pytest
from fake_index import FakePackageIndex
from host_compat import DictLockFile

from micropip._vendored.packaging.src.packaging.requirements import InvalidRequirement
from micropip.compat import LockedPackage
from micropip.nab import NabResolver
from micropip.resolution import ResolveRequest
from micropip.sources import ProjectFile, ProjectPage, Source

pytestmark = pytest.mark.asyncio


async def test_backtrack_and_report_only_selected_paths(nab_client, fake_index):
    fake_index.add_pkg_version("app", "2", requirements=["gone", "common>=2"])
    fake_index.add_pkg_version("app", "1", requirements=["common", "shared"])
    fake_index.add_pkg_version("other", requirements=["common<2"])
    fake_index.add_pkg_version("common", "1", requirements=["shared"])
    fake_index.add_pkg_version("common", "2")
    fake_index.add_pkg_version("shared", requirements=["common"])
    fake_index.add_pkg_version("gone")

    plan = await nab_client.resolve(["App>=1", "Other"])

    assert {p.name: p.version for p in plan.packages} == {
        "app": "1",
        "other": "1.0.0",
        "common": "1",
        "shared": "1.0.0",
    }
    assert plan.requested_by == {
        "app": ["App>=1"],
        "other": ["Other"],
        "common": ["App>=1", "Other"],
        "shared": ["App>=1", "Other"],
    }
    assert not plan.unsatisfied
    assert not any(w.downloaded for w in plan.wheels)


async def test_extras_and_environment(host_compat_layer, fake_index):
    fake_index.add_pkg_version("app", requirements=["lib[a]", "other"])
    fake_index.add_pkg_version("lib", extras={"a": ["one"], "b": ["two"]})
    fake_index.add_pkg_version("one")
    fake_index.add_pkg_version("two")
    fake_index.add_pkg_version(
        "other",
        requirements=["target; sys_platform == 'emscripten'"],
        extras={"a": ["leaked"]},
    )
    fake_index.add_pkg_version("target")
    request = ResolveRequest(
        requirements=["app", "lib[b]", "ignored; sys_platform == 'linux'"],
        environment={"sys_platform": "emscripten"},
        index_urls=[fake_index.url],
        installed={},
    )

    plan = await NabResolver(host_compat_layer, request).resolve()

    assert set(plan.requested_by) == {"app", "lib", "one", "two", "other", "target"}
    assert plan.requested_by["one"] == ["app"]
    assert plan.requested_by["two"] == ["lib[b]"]
    assert plan.requested_by["lib"] == ["app", "lib[b]"]


async def test_install_records_one_name_for_multiple_optional_bounds(
    nab_client, fake_index
):
    fake_index.add_pkg_version(
        "viewer",
        extras={"fast": ["Shared_Pkg!=1.5"], "secure": ["shared-pkg<2"]},
        pep658=False,
    )
    fake_index.add_pkg_version("shared-pkg", "1")
    fake_index.add_pkg_version("shared-pkg", "1.5")
    fake_index.add_pkg_version("shared-pkg", "2")

    plan = await nab_client.resolve("viewer[fast,secure]")
    viewer = next(wheel for wheel in plan.wheels if wheel.name == "viewer")
    recorded = json.loads(viewer.install_metadata()["PYODIDE_REQUIRES"])

    assert recorded == ["shared-pkg"]
    assert {p.name: p.version for p in plan.packages} == {
        "viewer": "1.0.0",
        "shared-pkg": "1",
    }


async def test_installed_and_constraints(host_compat_layer, fake_index):
    fake_index.add_pkg_version("app", "2", requirements=["lib>=2"])
    fake_index.add_pkg_version("app", "1", requirements=["lib"])
    fake_index.add_pkg_version("lib", "2")
    fake_index.add_pkg_version("lib", "3")
    request = ResolveRequest(
        requirements=["app"], installed={"lib": "1"}, index_urls=[fake_index.url]
    )

    plan = await NabResolver(host_compat_layer, request).resolve()

    assert [(p.name, p.version) for p in plan.packages] == [("app", "1")]

    request.reinstall = True
    request.constraints = ["lib<3", "unrelated<1"]
    plan = await NabResolver(host_compat_layer, request).resolve()

    assert plan.reinstall
    assert {p.name: p.version for p in plan.packages} == {"app": "2", "lib": "2"}


async def test_direct_urls(nab_client, fake_index):
    wheel = fake_index.add_pkg_version("demo", "2", requirements=["dep"])
    fake_index.add_pkg_version("demo", "3")
    fake_index.add_pkg_version("dep")

    plan = await nab_client.resolve([wheel.url, "demo>=2"])
    chosen = next(w for w in plan.wheels if w.name == "demo")

    assert chosen.url == wheel.url
    assert chosen.downloaded
    assert plan.requested_by["dep"] == [wheel.url, "demo>=2"]

    with pytest.raises(ValueError, match="demo"):
        await nab_client.resolve([wheel.url, "demo<2"])


async def test_same_version_files(nab_client, fake_index):
    fake_index.add_pkg_version(
        "demo", "1", tag="py3-none-any", requirements=["missing"]
    )
    other = fake_index.add_pkg_version("demo", "1", tag="py2.py3-none-any")

    plan = await nab_client.resolve("demo")

    assert plan.wheels[0].url == other.url


@pytest.mark.parametrize("roots", [["demo[fast]"], ["demo", "demo[fast]"]])
async def test_extra_can_change_the_selected_file(nab_client, fake_index, roots):
    fake_index.add_pkg_version("demo", "2")
    fake_index.add_pkg_version(
        "demo", "1", tag="py3-none-any", extras={"fast": ["missing"]}
    )
    other = fake_index.add_pkg_version(
        "demo", "1", tag="py2.py3-none-any", extras={"fast": ["speed"]}
    )
    fake_index.add_pkg_version("speed")

    plan = await nab_client.resolve(roots)

    assert {w.name for w in plan.wheels} == {"demo", "speed"}
    assert next(w for w in plan.wheels if w.name == "demo").url == other.url
    assert plan.requested_by["speed"] == ["demo[fast]"]


async def test_release_preference(nab_client, fake_index):
    fake_index.add_pkg_version("demo", "2a1")
    fake_index.add_pkg_version("demo", "1.5", yanked="broken")
    fake_index.add_pkg_version("demo", "1")
    fake_index.add_pkg_version("demo", "3", tag="cp39-cp39-win_amd64")

    stable = await nab_client.resolve("demo")
    preview = await nab_client.resolve("demo", pre=True)
    withdrawn = await nab_client.resolve("demo==1.5")

    assert str(stable.wheels[0].version) == "1"
    assert str(preview.wheels[0].version) == "2a1"
    assert withdrawn.wheels[0].yanked_reason == "broken"


async def test_local_versions_and_repeated_dependencies(nab_client, fake_index):
    fake_index.add_pkg_version("app", requirements=["lib>=1", "lib<2", "lib!=1.1"])
    fake_index.add_pkg_version("lib", "1+local")
    fake_index.add_pkg_version("lib", "1.1")
    fake_index.add_pkg_version("lib", "2")

    plan = await nab_client.resolve("app", constraints=["LIB==1"])

    assert {w.name: str(w.version) for w in plan.wheels} == {
        "app": "1.0.0",
        "lib": "1+local",
    }


async def test_direct_url_constraints_and_identity(nab_client, fake_index):
    direct = fake_index.add_pkg_version("demo", "1")
    newer = fake_index.add_pkg_version("demo", "2")

    plan = await nab_client.resolve("demo", constraints=[f"demo @ {direct.url}"])

    assert plan.wheels[0].url == direct.url

    with pytest.raises(ValueError, match="Conflicting"):
        await nab_client.resolve([newer.url, direct.url])

    with pytest.raises(ValueError, match="wrong"):
        await nab_client.resolve(f"wrong @ {direct.url}")

    with pytest.raises(ValueError, match="VCS"):
        await nab_client.resolve("git+https://example.com/pkg.git")


class PythonIndex(Source):
    @override
    async def get_project(self, name, fetch):
        files = [
            ProjectFile(
                f"{name}-{version}-py3-none-any.whl",
                f"https://example.org/{version}",
                requires_python=required,
            )
            for version, required in [(3, "invalid"), (2, ">=3.14"), (1, ">=3.13")]
        ]
        return ProjectPage(name, files)


async def test_target_python_and_no_downloads(host_compat_layer):
    request = ResolveRequest(
        requirements=["pkg"],
        environment={"python_version": "3.13"},
        installed={},
        index_urls=[PythonIndex()],
        deps=False,
    )

    plan = await NabResolver(host_compat_layer, request).resolve()

    assert str(plan.wheels[0].version) == "1"
    assert plan.wheels[0].requires_python == ">=3.13"
    assert not plan.wheels[0].downloaded


@pytest.mark.parametrize("pep658", [True, False])
async def test_wheel_metadata_can_rule_out_the_preferred_version(
    host_compat_layer, fake_index, pep658
):
    # The project page omits Requires-Python, as a custom index can do.
    older = fake_index.add_pkg_version("reader", "1", requires_python=">=3.10")
    newer = fake_index.add_pkg_version(
        "reader", "2", requires_python=">=3.15", pep658=pep658
    )
    request = ResolveRequest(
        requirements=["reader"],
        environment={"python_full_version": "3.14.2"},
        installed={},
        index_urls=[fake_index.url],
    )

    plan = await NabResolver(host_compat_layer, request).resolve()

    assert [w.url for w in plan.wheels] == [older.url]

    request.environment = {"python_full_version": "3.15.0"}
    plan = await NabResolver(host_compat_layer, request).resolve()

    assert [w.url for w in plan.wheels] == [newer.url]


async def test_python_requirement_rejects_only_the_incompatible_file(
    nab_client, host_compat_layer, fake_index
):
    incompatible = fake_index.add_pkg_version(
        "reader", "1", requires_python=">=4", requirements=["unrelated"]
    )
    other = fake_index.add_pkg_version("reader", "1", tag="py2.py3-none-any")

    plan = await nab_client.resolve("reader==1")

    assert [w.url for w in plan.wheels] == [other.url]
    assert not any("unrelated" in url for url in host_compat_layer.urls)

    with pytest.raises(ValueError, match="Python .*>=4"):
        await nab_client.resolve(incompatible.url)

    unchecked = await nab_client.resolve(incompatible.url, deps=False)

    assert not unchecked.wheels[0].downloaded


async def test_invalid_python_bound_skips_only_the_broken_wheel(nab_client, fake_index):
    fake_index.add_pkg_version("reader", "2", requires_python="invalid")
    older = fake_index.add_pkg_version("reader", "1")

    plan = await nab_client.resolve("reader")

    assert [wheel.url for wheel in plan.wheels] == [older.url]


async def test_shared_leaf_keeps_both_root_labels_and_bounds(nab_client, fake_index):
    fake_index.add_pkg_version("first", requirements=["shared>=1"])
    fake_index.add_pkg_version("second", requirements=["shared<2"])
    target = fake_index.add_pkg_version("shared", "1")
    fake_index.add_pkg_version("shared", "2")

    result = await nab_client.resolve(["First", "second"])

    assert result.requested_by["shared"] == ["First", "second"]
    assert [w.url for w in result.wheels if w.name == "shared"] == [target.url]


async def test_explicit_transitive_url(nab_client, fake_index):
    dep = fake_index.add_pkg_version("dep")
    requirement = f"dep @ {dep.url}"
    fake_index.add_pkg_version("app", requirements=[requirement])

    with pytest.raises(ValueError, match="Declare"):
        await nab_client.resolve("app")

    plan = await nab_client.resolve("app", constraints=[requirement])

    assert {w.url for w in plan.wheels if w.name == "dep"} == {dep.url}


async def test_installed_mismatch_gives_reinstall_option(host_compat_layer):
    request = ResolveRequest(requirements=["demo>1"], installed={"demo": "1"})

    with pytest.raises(ValueError, match="reinstall=True"):
        await NabResolver(host_compat_layer, request).resolve()


async def test_downgrade_avoids_an_unrelated_reinstall_hint(
    host_compat_layer, fake_index
):
    fake_index.add_pkg_version("reader", "2", requirements=["local>=2"])
    fake_index.add_pkg_version("reader", "1")
    fake_index.add_pkg_version("broken", requirements=["absent"])
    request = ResolveRequest(
        requirements=["reader", "broken"],
        installed={"local": "1"},
        index_urls=[fake_index.url],
    )

    with pytest.raises(ValueError, match="absent") as error:
        await NabResolver(host_compat_layer, request).resolve()

    assert "reinstall=True" not in str(error.value)


@pytest.mark.parametrize("named", [False, True])
async def test_direct_wheel_respects_installed_version(
    host_compat_layer, fake_index, named
):
    url = fake_index.add_pkg_version("demo", "2").url
    requirement = f"Demo @ {url}" if named else url
    request = ResolveRequest(
        requirements=[requirement], installed={"demo": "1"}, deps=False
    )

    with pytest.raises(ValueError, match="reinstall=True"):
        await NabResolver(host_compat_layer, request).resolve()

    request.reinstall = True
    replacement = await NabResolver(host_compat_layer, request).resolve()

    assert [wheel.url for wheel in replacement.wheels] == [url]
    assert replacement.requested_by == {"demo": [requirement]}

    request.installed = {"demo": "2"}
    satisfied = await NabResolver(host_compat_layer, request).resolve()

    assert not satisfied.packages
    assert not host_compat_layer.urls


async def test_conflicting_constraint_needs_no_lookup(nab_client, fake_index):
    fake_index.add_pkg_version("other")
    roots = ["other", "demo>=2"]

    with pytest.raises(ValueError, match="demo>=2.*demo<2"):
        await nab_client.resolve(roots, constraints=["demo<2"])

    assert not nab_client.compat_layer.urls

    plan = await nab_client.resolve(roots, constraints=["demo<2"], keep_going=True)

    assert [str(req) for req in plan.failed] == ["demo>=2"]
    assert plan.requested_by == {"other": ["other"]}
    assert not any("/demo/" in url for url in nab_client.compat_layer.urls)


async def test_constraint_reports_the_rejected_version(nab_client, fake_index):
    fake_index.add_pkg_version("demo", "1")

    with pytest.raises(ValueError, match="demo.*2"):
        await nab_client.resolve("demo", constraints=["demo>=2"])


async def test_relative_wheel_and_invalid_input(nab_client):
    filename = "demo-2-py3-none-any.whl"

    plan = await nab_client.resolve(filename, deps=False)

    assert plan.wheels[0].url == filename
    assert plan.requested_by == {"demo": [filename]}

    with pytest.raises(InvalidRequirement):
        await nab_client.resolve("demo !!!")


async def test_installed_extra_reads_local_metadata(
    nab_client, fake_index, tmp_path, monkeypatch
):
    dist = tmp_path / "localdemo-1.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(
        "Metadata-Version: 2.2\nName: localdemo\nVersion: 1\n"
        "Provides-Extra: cli\nRequires-Dist: tool; extra == 'cli'\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    fake_index.add_pkg_version("tool")
    # A wheel installed from an index can have the same version as a
    # runtime build with different dependencies.
    layer = nab_client.compat_layer
    layer.lockfile = DictLockFile(
        {"localdemo": LockedPackage("localdemo", "1", ["runtime-only"])}
    )
    layer.add_loaded_package("localdemo", "pypi")

    plan = await nab_client.resolve("localdemo[cli]")

    assert plan.requested_by == {"tool": ["localdemo[cli]"]}


@pytest.mark.parametrize("constraints, version", [([], "2"), (["tool<2"], "1")])
async def test_installed_dependency_can_have_missing_requirements(
    nab_client, fake_index, tmp_path, monkeypatch, constraints, version
):
    dist = tmp_path / "widget-1.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(
        "Metadata-Version: 2.2\nName: widget\nVersion: 1\n"
        "Requires-Dist: tool\n    >=1\n"
        "Requires-Dist: unused; extra == 'test'\n\n"
        "Requires-Dist: example\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    fake_index.add_pkg_version("viewer", requirements=["widget"])
    fake_index.add_pkg_version("tool", "1", requirements=["widget"])
    fake_index.add_pkg_version("tool", "2", requirements=["widget"])

    skipped = await nab_client.resolve("widget", deps=False)
    direct = await nab_client.resolve("widget", constraints=constraints)
    shared = await nab_client.resolve(["viewer", "widget"], constraints=constraints)

    assert not skipped.packages
    assert direct.requested_by == {"tool": ["widget"]}
    assert direct.packages[0].version == version
    assert shared.requested_by == {"viewer": ["viewer"], "tool": ["viewer", "widget"]}
    assert {p.name for p in shared.packages} == {"viewer", "tool"}
    assert not any("/widget/" in url for url in nab_client.compat_layer.urls)


async def test_shared_wheel_must_satisfy_a_later_bound(nab_client, fake_index):
    fake_index.add_pkg_version("lib", "2", requirements=["old-choice"])
    fake_index.add_pkg_version("old-choice")
    chosen = fake_index.add_pkg_version("lib", "1")
    fake_index.add_pkg_version("driver", requirements=["lib<2"])

    plan = await nab_client.resolve(["lib", "driver"])

    assert [w.url for w in plan.wheels if w.name == "lib"] == [chosen.url]
    assert plan.requested_by == {"lib": ["lib", "driver"], "driver": ["driver"]}


async def test_groups_stop_at_first_project(nab_client, fake_index, httpserver):
    secondary = FakePackageIndex(httpserver)
    fake_index.add_pkg_version("lib", "1")
    secondary.add_pkg_version("lib", "2")
    secondary.add_pkg_version("lib", "3")

    with pytest.raises(ValueError, match="lib"):
        await nab_client.resolve("lib>=2", index_urls=[fake_index.url, secondary.url])

    plan = await nab_client.resolve(
        "lib>=2", index_urls=[fake_index.url, "PYODIDE", secondary.url]
    )

    assert str(plan.wheels[0].version) == "3"


async def test_narrow_transitive_pin_and_newer_incompatible_releases(
    nab_client, fake_index
):
    fake_index.add_pkg_version("app", requirements=["adapter==1", "sdk==1"])
    fake_index.add_pkg_version("adapter", "1", requirements=["core==1.37.1"])
    fake_index.add_pkg_version(
        "sdk", "1", requirements=["core>=1.37.1", "transfer>=0.11.3"]
    )
    fake_index.add_pkg_version("core", "1.37.4")
    fake_index.add_pkg_version("core", "1.37.1")
    fake_index.add_pkg_version("transfer", "0.11.4", requirements=["core>=1.37.4"])
    fake_index.add_pkg_version("transfer", "0.11.3", requirements=["core>=1.37.1"])

    plan = await nab_client.resolve("app")

    pins = {p.name: p.version for p in plan.packages}
    assert pins["transfer"] == "0.11.3"
    assert pins["core"] == "1.37.1"


async def test_incompatible_stable_wheel_does_not_hide_prerelease(
    nab_client, fake_index
):
    fake_index.add_pkg_version("app", requirements=["lib>=1"])
    preview = fake_index.add_pkg_version("lib", "2.0rc1")
    fake_index.add_pkg_version("lib", "1.9", tag="cp310-cp310-win_amd64")

    plan = await nab_client.resolve("app")

    assert [w.url for w in plan.wheels if w.name == "lib"] == [preview.url]
