"""Combine runtime packages and index wheels in one plan."""

import hashlib
from typing import override

import pytest
from host_compat import DictLockFile

from micropip.compat import LockedPackage
from micropip.wheelinfo import WheelInfo

pytestmark = pytest.mark.asyncio


async def test_lock_and_fallback(nab_client, fake_index):
    nab_client.compat_layer.lockfile = DictLockFile(
        {"app": LockedPackage("app", "1", ["lib"]), "lib": LockedPackage("lib", "1")}
    )
    fake_index.add_pkg_version("app", "2")

    locked = await nab_client.resolve("app", index_urls=["PYODIDE", fake_index.url])
    indexed = await nab_client.resolve("app")
    constrained = await nab_client.resolve(
        "app>=2", index_urls=["PYODIDE", fake_index.url]
    )

    assert {p.name for p in locked.lockfile_packages} == {"app", "lib"}
    assert indexed.wheels[0].version == constrained.wheels[0].version
    assert str(indexed.wheels[0].version) == "2"


async def test_runtime_library_has_no_python_version(nab_client):
    nab_client.compat_layer.lockfile = DictLockFile(
        {
            "ssl": LockedPackage("ssl", "1", ["libopenssl"]),
            "libopenssl": LockedPackage("libopenssl", "1.1.1w"),
        }
    )

    plan = await nab_client.resolve("ssl", index_urls=["PYODIDE"])

    assert {p.name: p.version for p in plan.lockfile_packages} == {
        "ssl": "1",
        "libopenssl": "1.1.1w",
    }

    with pytest.raises(ValueError, match="libopenssl"):
        await nab_client.resolve(["ssl", "libopenssl<2"], index_urls=["PYODIDE"])


async def test_explicit_runtime_dependency_pin_is_respected(nab_client, fake_index):
    nab_client.compat_layer.lockfile = DictLockFile(
        {
            "parent": LockedPackage("parent", "1", ["child==1"]),
            "child": LockedPackage("child", "1"),
        }
    )
    fake_index.add_pkg_version("child", "2")

    with pytest.raises(ValueError, match="child"):
        await nab_client.resolve(
            ["parent", "child>=2"], index_urls=["PYODIDE", fake_index.url]
        )

    fake_index.add_pkg_version("parent", "2", requirements=["child>=2"])
    plan = await nab_client.resolve(
        ["parent", "child>=2"], index_urls=["PYODIDE", fake_index.url]
    )

    assert {w.name: str(w.version) for w in plan.wheels} == {
        "parent": "2",
        "child": "2",
    }
    assert not plan.lockfile_packages


class WheelLock(DictLockFile):
    def __init__(self, wheel):
        super().__init__({"client": LockedPackage("client", "1")})
        self.wheel = wheel

    @override
    def get_wheel(self, name):
        return self.wheel if name == self.wheel.name else None


async def test_excluded_lock_version_does_not_need_its_wheel(nab_client, fake_index):
    # The entry claims version 1 but points to a different wheel.
    stale = WheelInfo.from_url("https://example.test/client-0-py3-none-any.whl")
    nab_client.compat_layer.lockfile = WheelLock(stale)
    newer = fake_index.add_pkg_version("client", "2")

    plan = await nab_client.resolve("client>=2", index_urls=["PYODIDE", fake_index.url])

    assert [wheel.url for wheel in plan.wheels] == [newer.url]


async def test_locked_extra_uses_exact_runtime_metadata(nab_client, fake_index):
    locked = fake_index.add_pkg_version(
        "client", "1", extras={"fast_mode": ["accelerator"]}
    )
    fake_index.add_pkg_version("accelerator")
    wheel = WheelInfo.from_url(locked.url)
    wheel.sha256 = hashlib.sha256(locked.content).hexdigest()
    nab_client.compat_layer.lockfile = WheelLock(wheel)
    indexes = ["PYODIDE", fake_index.url]

    plain = await nab_client.resolve("client", index_urls=indexes, deps=False)

    assert not wheel.downloaded
    assert not plain.wheels

    plan = await nab_client.resolve("client[fast-mode]", index_urls=indexes)

    assert wheel.downloaded
    assert [p.name for p in plan.lockfile_packages] == ["client"]
    assert [w.name for w in plan.wheels] == ["accelerator"]


async def test_damaged_runtime_wheel_fails_closed(nab_client, fake_index):
    locked = fake_index.add_pkg_version("client", "1", extras={"fast": ["accelerator"]})
    wheel = WheelInfo.from_url(locked.url)
    wheel.sha256 = "0" * 64
    nab_client.compat_layer.lockfile = WheelLock(wheel)

    with pytest.raises(RuntimeError, match="Invalid checksum"):
        await nab_client.resolve(
            "client[fast]", index_urls=["PYODIDE"], keep_going=True
        )


async def test_custom_lock_extra_and_external_dependency(nab_client, fake_index):
    nab_client.compat_layer.lockfile = DictLockFile(
        {"viewer": LockedPackage("viewer", "1", ["renderer", "tool; extra == 'cli'"])}
    )
    fake_index.add_pkg_version("renderer")
    fake_index.add_pkg_version("tool")

    plan = await nab_client.resolve(
        "viewer[cli]", index_urls=["PYODIDE", fake_index.url]
    )

    assert [p.name for p in plan.lockfile_packages] == ["viewer"]
    assert {w.name for w in plan.wheels} == {"renderer", "tool"}


async def test_runtime_dependency_can_be_overridden(nab_client, fake_index):
    nab_client.compat_layer.lockfile = DictLockFile(
        {
            "reader": LockedPackage("reader", "1", ["storage"]),
            "storage": LockedPackage("storage", "1"),
        }
    )
    storage = fake_index.add_pkg_version("storage", "2")

    plan = await nab_client.resolve(
        ["storage==2", "reader"], index_urls=["PYODIDE", fake_index.url]
    )

    assert [w.url for w in plan.wheels] == [storage.url]
    assert [p.name for p in plan.lockfile_packages] == ["reader"]
    assert plan.requested_by["storage"] == ["storage==2", "reader"]


async def test_runtime_wheel_can_reject_an_override(nab_client, fake_index):
    wheel = fake_index.add_pkg_version(
        "client", "1", requirements=["storage>=2", "helper"]
    )
    lock = WheelLock(WheelInfo.from_url(wheel.url))
    lock.packages["client"].requires = ["storage", "helper"]
    lock.packages["helper"] = LockedPackage("helper", "1", ["storage>=2"])
    lock.packages["storage"] = LockedPackage("storage", "2")
    nab_client.compat_layer.lockfile = lock
    fake_index.add_pkg_version("storage", "1")
    previous = fake_index.add_pkg_version("client", "0.9", requirements=["storage>=1"])

    plan = await nab_client.resolve(
        ["storage==1", "client"], index_urls=["PYODIDE", fake_index.url]
    )

    assert not plan.lockfile_packages
    assert [w.url for w in plan.wheels if w.name == "client"] == [previous.url]

    # The override excludes the parent regardless of the helper version.
    assert not any("/helper/" in url for url in nab_client.compat_layer.urls)


@pytest.mark.parametrize("root", ["client", "app"])
async def test_empty_lock_entry_can_omit_dependencies(nab_client, fake_index, root):
    wheel = fake_index.add_pkg_version("client", "1", requirements=["formatter"])
    lock = WheelLock(WheelInfo.from_url(wheel.url))
    lock.packages["app"] = LockedPackage("app", "1", ["client"])
    nab_client.compat_layer.lockfile = lock
    fake_index.add_pkg_version("formatter")

    plan = await nab_client.resolve(root, index_urls=["PYODIDE", fake_index.url])

    assert [w.name for w in plan.wheels] == ["formatter"]
    assert plan.requested_by["formatter"] == [root]


async def test_lock_can_supply_metadata_without_a_download(nab_client, fake_index):
    wheel = WheelInfo.from_url("client-1-py3-none-any.whl")
    wheel.set_pep658_metadata(
        b"Provides-Extra: cli\nRequires-Dist: formatter; extra == 'cli'\n"
    )
    nab_client.compat_layer.lockfile = WheelLock(wheel)
    fake_index.add_pkg_version("formatter")
    indexes = ["PYODIDE", fake_index.url]

    plain = await nab_client.resolve("client", index_urls=indexes)
    extra = await nab_client.resolve("client[cli]", index_urls=indexes)

    assert not plain.wheels
    assert [w.name for w in extra.wheels] == ["formatter"]
    assert not wheel.downloaded
    assert wheel.url not in nab_client.compat_layer.urls


@pytest.mark.parametrize(
    "requirement, conflict",
    [
        ("formatter", "formatter"),
        ("storage>=2", "storage"),
        ("storage[fast]", "accelerator"),
        ("storage @ https://example.test/storage-1-py3-none-any.whl", "storage"),
    ],
)
async def test_locked_package_must_satisfy_wheel_requirement(
    nab_client, requirement, conflict
):
    wheel = WheelInfo.from_url("client-1-py3-none-any.whl")
    wheel.set_pep658_metadata(f"Requires-Dist: {requirement}".encode())
    lock = WheelLock(wheel)
    lock.packages["storage"] = LockedPackage(
        "storage", "1", ["accelerator; extra == 'fast'"]
    )
    nab_client.compat_layer.lockfile = lock

    with pytest.raises(ValueError, match=conflict):
        await nab_client.resolve(["client", "storage"], index_urls=["PYODIDE"])


async def test_repeated_root_does_not_override_pin(nab_client, fake_index):
    nab_client.compat_layer.lockfile = DictLockFile({"lib": LockedPackage("lib", "1")})
    wheel = fake_index.add_pkg_version("lib", "2")

    for requirements in (["lib==2", "lib"], ["lib", "lib==2"]):
        plan = await nab_client.resolve(
            requirements, index_urls=["PYODIDE", fake_index.url]
        )

        assert [w.url for w in plan.wheels] == [wheel.url]
        assert not plan.lockfile_packages
        assert plan.requested_by["lib"] == requirements


@pytest.mark.parametrize(
    "requirement, pre, release, yanked, runtime",
    [
        ("library", False, "2rc1", False, True),
        ("library", False, "2", "withdrawn", True),
        ("library", False, "0.9", False, False),
        ("library", True, "2rc1", False, False),
        ("library>=1rc1", False, "2rc1", False, False),
        ("library>=1.5", False, "2rc1", False, False),
        ("library==2", False, "2", "withdrawn", False),
    ],
)
async def test_custom_index_and_runtime_fallback(
    nab_client,
    host_compat_layer,
    fake_index,
    requirement,
    pre,
    release,
    yanked,
    runtime,
):
    host_compat_layer.lockfile = DictLockFile(
        {"library": LockedPackage("library", "1")}
    )
    candidate = fake_index.add_pkg_version("library", release, yanked=yanked)

    plan = await nab_client.resolve(requirement, pre=pre)

    if runtime:
        assert [(p.name, p.version) for p in plan.lockfile_packages] == [
            ("library", "1")
        ]
        assert not plan.wheels
        assert candidate.url + ".metadata" not in host_compat_layer.urls
    else:
        assert [wheel.url for wheel in plan.wheels] == [candidate.url]
        assert not plan.lockfile_packages


async def test_prerelease_can_replace_an_unusable_runtime_package(
    nab_client, fake_index
):
    nab_client.compat_layer.lockfile = DictLockFile(
        {"library": LockedPackage("library", "1", ["absent"])}
    )
    preview = fake_index.add_pkg_version("library", "2rc1")

    plan = await nab_client.resolve("library")

    assert [wheel.url for wheel in plan.wheels] == [preview.url]
    assert not plan.lockfile_packages


async def test_fixed_lock_tracks_shared_cycles_and_original_roots(nab_client):
    reads = []

    class ObservedLock(DictLockFile):
        @override
        def get(self, name):
            reads.append(name)
            return super().get(name)

    nab_client.compat_layer.lockfile = ObservedLock(
        {
            "one": LockedPackage(
                "one", "1", ["Other_Pkg>=2", 'unused; python_version < "3"']
            ),
            "other-pkg": LockedPackage("other-pkg", "2", ["one"]),
            "unused": LockedPackage("unused", "3"),
        }
    )

    plan = await nab_client.resolve(["One", "other.pkg", "One"], index_urls=["PYODIDE"])

    assert plan.requested_by == {
        "one": ["One", "other.pkg"],
        "other-pkg": ["One", "other.pkg"],
    }
    assert len(plan.lockfile_packages) == 2
    assert sorted(reads) == ["one", "other-pkg"]
    assert not plan.wheels


@pytest.mark.parametrize("roots", [["app"], ["child", "app"]])
async def test_fixed_lock_defers_when_a_child_needs_search(
    nab_client, fake_index, roots
):
    nab_client.compat_layer.lockfile = DictLockFile(
        {
            "app": LockedPackage("app", "1", ["child>=2"]),
            "child": LockedPackage("child", "1"),
        }
    )
    newer = fake_index.add_pkg_version("child", "2")

    plan = await nab_client.resolve(roots, index_urls=["PYODIDE", fake_index.url])

    assert [wheel.url for wheel in plan.wheels] == [newer.url]
    assert [p.name for p in plan.lockfile_packages] == ["app"]
    assert plan.requested_by["child"] == roots


async def test_mixed_plan_tracks_shared_native_dependencies(nab_client, fake_index):
    native = LockedPackage("libssl", "1.1.1w")
    lock = DictLockFile(
        {"ssl": LockedPackage("ssl", "1", ["libssl"]), "libssl": native}
    )
    nab_client.compat_layer.lockfile = lock
    fake_index.add_pkg_version("ssl", "2")
    client = fake_index.add_pkg_version("client", requirements=["ssl>=1"])

    plan = await nab_client.resolve(
        ["client", "SSL"], index_urls=["PYODIDE", fake_index.url]
    )

    assert [wheel.url for wheel in plan.wheels] == [client.url]
    assert {p.name: p.version for p in plan.lockfile_packages} == {
        "ssl": "1",
        "libssl": "1.1.1w",
    }
    assert plan.requested_by == {
        "client": ["client"],
        "ssl": ["client", "SSL"],
        "libssl": ["client", "SSL"],
    }
    assert len(nab_client.compat_layer.urls) == 2


async def test_mixed_plan_reconsiders_an_earlier_lock(nab_client, fake_index):
    nab_client.compat_layer.lockfile = DictLockFile(
        {"shared": LockedPackage("shared", "1")}
    )
    client = fake_index.add_pkg_version("client", requirements=["shared>=2"])
    shared = fake_index.add_pkg_version("shared", "2")

    plan = await nab_client.resolve(
        ["shared", "client"], index_urls=["PYODIDE", fake_index.url]
    )

    assert {wheel.url for wheel in plan.wheels} == {client.url, shared.url}
    assert not plan.lockfile_packages
    assert plan.requested_by["shared"] == ["shared", "client"]
    assert nab_client.compat_layer.urls.count(client.url + ".metadata") == 1


async def test_invalid_lock_wheel_only_matters_for_a_selected_dependency(
    nab_client, fake_index
):
    stale = WheelInfo.from_url("https://example.test/client-0-py3-none-any.whl")
    nab_client.compat_layer.lockfile = WheelLock(stale)
    nab_client.index_urls = ["PYODIDE", fake_index.url]
    fake_index.add_pkg_version("reader", "2", requirements=["client"])
    fallback = fake_index.add_pkg_version("reader", "1")
    fake_index.add_pkg_version("viewer", requirements=["adapter"])
    fake_index.add_pkg_version("adapter", requirements=["reader<2"])

    # The adapter rules out reader 2 and its dependency on the stale wheel.
    plan = await nab_client.resolve(["reader", "viewer"])

    assert [w.url for w in plan.wheels if w.name == "reader"] == [fallback.url]
    assert "client" not in plan.requested_by

    with pytest.raises(ValueError, match="client-0"):
        await nab_client.resolve("client")
