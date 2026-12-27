"""Use separate metadata when available and keep the wheel on fallback."""

import asyncio
from typing import override

import pytest
from host_compat import DictLockFile, HostCompatibilityLayer

from micropip import Client
from micropip.compat import FetchOptions, FetchResponse, LockedPackage
from micropip.nab import NabResolver
from micropip.resolution import ResolveRequest
from micropip.sources import ProjectFile, ProjectPage, Source
from micropip.wheelinfo import WheelInfo

pytestmark = pytest.mark.asyncio


class RecordingLayer(HostCompatibilityLayer):
    def __init__(self, *, damage=False):
        super().__init__()
        self.fetches = []
        self.damage = damage

    @override
    async def fetch(self, url, options):
        self.fetches.append((url, options))
        if url.endswith(".metadata"):
            if self.damage:
                return FetchResponse(b"corrupt")

            raise OSError("sidecar unavailable")

        return await super().fetch(url, options)


async def test_fallback_and_fetch_options(fake_index):
    fake_index.add_pkg_version("app", "0.9")
    wheel = fake_index.add_pkg_version("app", extras={"fast": ["dep"]})
    dep = fake_index.add_pkg_version("dep", pep658=False)
    layer = RecordingLayer()
    options = FetchOptions(headers={"X-Client": "test"}, credentials="include")
    request = ResolveRequest(
        requirements=["app", "app[fast]"],
        index_urls=[fake_index.url],
        fetch_options=options,
        installed={},
    )

    downloads: list[str] = []

    class TrackDownloads(NabResolver):
        @override
        async def download_wheel(self, wheel: WheelInfo) -> None:
            downloads.append(wheel.url)
            await super().download_wheel(wheel)

    plan = await TrackDownloads(layer, request).resolve()

    urls = [url for url, _ in layer.fetches]
    # Two listings, one missing sidecar and both wheel files.
    assert len(urls) == len(set(urls)) == 5
    assert downloads.count(wheel.url) == 1
    assert all(
        opt.headers["X-Client"] == "test" and opt.credentials == "include"
        for _, opt in layer.fetches
    )
    assert plan.fetch_options is options
    assert {w.url: w.data for w in plan.wheels} == {
        wheel.url: wheel.content,
        dep.url: dep.content,
    }


async def test_corrupt_sidecar_does_not_fall_back(fake_index):
    wheel = fake_index.add_pkg_version("app")
    layer = RecordingLayer(damage=True)
    client = Client(resolver=NabResolver, compat=layer)

    with pytest.raises(RuntimeError, match="Invalid checksum"):
        await client.resolve("app", index_urls=[fake_index.url], keep_going=True)

    assert wheel.url not in {url for url, _ in layer.fetches}


@pytest.mark.parametrize("requirement", ["app==2", "app"])
async def test_missing_sidecar_still_checks_the_selected_wheel(fake_index, requirement):
    fake_index.add_pkg_version("app", "1")
    wheel = fake_index.add_pkg_version("app", "2")

    class BrokenMirror(HostCompatibilityLayer):
        @override
        async def fetch(self, url, options):
            if url.endswith(".metadata"):
                raise ValueError("CORS blocked the metadata request")
            if url == wheel.url:
                return FetchResponse(wheel.content + b"changed")

            return await super().fetch(url, options)

    client = Client(resolver=NabResolver, compat=BrokenMirror())

    with pytest.raises(RuntimeError, match="Invalid checksum"):
        await client.resolve(requirement, index_urls=[fake_index.url], keep_going=True)


@pytest.mark.parametrize("damage", [False, True])
async def test_unselected_sidecar_error_does_not_reject_an_earlier_pin(
    fake_index, damage
):
    fake_index.add_pkg_version("driver", requirements=["library==1"], pep658=False)
    required = fake_index.add_pkg_version("library", "1", pep658=False)
    unused = fake_index.add_pkg_version("library", "2")
    layer = RecordingLayer(damage=damage)
    client = Client(resolver=NabResolver, compat=layer)

    plan = await client.resolve(["driver", "library"], index_urls=[fake_index.url])

    urls = [url for url, _ in layer.fetches]
    assert [w.url for w in plan.wheels if w.name == "library"] == [required.url]
    assert unused.url + ".metadata" in urls
    assert unused.url not in urls


@pytest.mark.parametrize("failure", ["listing", "metadata", "cancel"])
async def test_failed_read_matters_only_if_the_parent_is_selected(
    nab_client, fake_index, failure
):
    # The first root starts the writer lookup. The second root's adapter
    # rules out reader 2 before the solver needs writer.
    fake_index.add_pkg_version("reader", "2", requirements=["writer"])
    fallback = fake_index.add_pkg_version("reader", "1")
    fake_index.add_pkg_version("viewer", requirements=["adapter"])
    fake_index.add_pkg_version("adapter", requirements=["reader<2"])
    writer = fake_index.add_pkg_version("writer")

    class BrokenSource(Source):
        @override
        async def get_project(self, name, fetch):
            if name != "writer":
                return None
            if failure == "cancel":
                raise asyncio.CancelledError
            if failure == "listing":
                raise RuntimeError("failed listing")

            file = ProjectFile(
                writer.filename, writer.url, core_metadata={"sha256": "0" * 64}
            )
            return ProjectPage(name, [file])

    nab_client.index_urls = [BrokenSource(), fake_index.url]

    request = nab_client.resolve(["reader", "viewer"])
    if failure == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await request
        return

    result = await request

    assert [w.url for w in result.wheels if w.name == "reader"] == [fallback.url]
    assert result.requested_by == {
        "reader": ["reader", "viewer"],
        "viewer": ["viewer"],
        "adapter": ["viewer"],
    }

    reason = "failed listing" if failure == "listing" else "Invalid checksum"
    with pytest.raises(RuntimeError, match=reason):
        await nab_client.resolve("writer")


class BlockingIndex(Source):
    """Keep two independent lookups open until the test releases them."""

    def __init__(self):
        self.active = set()
        self.ready = asyncio.Event()
        self.release = asyncio.Event()

    @override
    async def get_project(self, name, fetch):
        self.active.add(name)
        if self.active == {"left", "right"}:
            self.ready.set()
        try:
            await self.release.wait()
        finally:
            self.active.remove(name)

        filename = f"{name}-1-py3-none-any.whl"
        return ProjectPage(
            name, [ProjectFile(filename, f"https://example.com/{filename}")]
        )


@pytest.mark.parametrize("cancel", [True, False])
async def test_parallel_listings_end_with_the_request(nab_client, cancel):
    source = BlockingIndex()
    task = asyncio.create_task(
        nab_client.resolve(["left", "right"], index_urls=[source], deps=False)
    )
    try:
        await asyncio.wait_for(source.ready.wait(), timeout=5)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            source.release.set()
            plan = await task

            assert {w.name for w in plan.wheels} == {"left", "right"}
    finally:
        source.release.set()
        await asyncio.gather(task, return_exceptions=True)

    assert not source.active


class PairedWheels(HostCompatibilityLayer):
    """Let two selected files finish only once both downloads have started."""

    def __init__(self, missing_metadata):
        super().__init__()
        self.missing_metadata = missing_metadata
        self.started = set()
        self.both = asyncio.Event()

    @override
    async def fetch(self, url, options):
        if self.missing_metadata and url.endswith(".metadata"):
            raise OSError("sidecar unavailable")
        if url.endswith(".whl"):
            self.started.add(url)
            if len(self.started) == 2:
                self.both.set()
            await self.both.wait()

        return await super().fetch(url, options)


@pytest.mark.parametrize("kind", ["direct", "pin", "transitive", "missing-sidecar"])
async def test_necessary_wheel_reads_overlap_without_fetching_alternatives(
    fake_index, kind
):
    layer = PairedWheels(missing_metadata=kind == "missing-sidecar")
    client = Client(resolver=NabResolver, compat=layer)
    names = ["first", "second"]
    wheels = [
        fake_index.add_pkg_version(name, "1", pep658=layer.missing_metadata)
        for name in names
    ]
    if kind in ("pin", "transitive"):
        for name in names:
            fake_index.add_pkg_version(name, "2", pep658=False)
    elif kind == "missing-sidecar":
        # The pin still leaves one file even when another release is listed.
        fake_index.add_pkg_version("second", "2")

    pins = [f"{name}==1" for name in names]
    if kind == "direct":
        roots = [wheel.url for wheel in wheels]
    elif kind == "transitive":
        fake_index.add_pkg_version("driver", requirements=pins)
        roots = ["driver", *names]
    else:
        roots = pins

    # The first download waits until the second starts.
    plan = await asyncio.wait_for(
        client.resolve(
            roots,
            index_urls=[fake_index.url],
            constraints=["first==1"] if kind == "direct" else [],
        ),
        timeout=5,
    )

    assert layer.started == {wheel.url for wheel in wheels}
    assert {w.url for w in plan.wheels if w.downloaded} == layer.started
    assert len(layer.urls) == len(set(layer.urls))


@pytest.mark.parametrize("pending", [True, False])
async def test_parent_pin_can_require_a_wheel_with_a_missing_sidecar(
    fake_index, pending
):
    driver = fake_index.add_pkg_version(
        "driver", requirements=["first==1", "second==2"]
    )
    first = fake_index.add_pkg_version("first", "1", pep658=False)
    fake_index.add_pkg_version("first", "2", pep658=False)
    fake_index.add_pkg_version("second", "1")
    second = fake_index.add_pkg_version("second", "2")
    sidecar_started = asyncio.Event()
    first_started = asyncio.Event()

    class DelayedIndex(PairedWheels):
        @override
        async def fetch(self, url, options):
            if url == driver.url + ".metadata":
                await sidecar_started.wait()
            if url == second.url + ".metadata":
                self.urls.append(url)
                sidecar_started.set()
                if pending:
                    await first_started.wait()
                raise OSError("sidecar unavailable")
            if url == first.url:
                first_started.set()

            return await super().fetch(url, options)

    # The first wheel can only start once the driver's pins are known.
    # Fail the other sidecar either before or after that point.
    layer = DelayedIndex(missing_metadata=False)
    client = Client(resolver=NabResolver, compat=layer)

    plan = await asyncio.wait_for(
        client.resolve(["driver", "first", "second"], index_urls=[fake_index.url]),
        timeout=5,
    )

    assert layer.urls.count(second.url + ".metadata") == 1
    assert layer.started == {first.url, second.url}
    assert {w.url for w in plan.wheels} == {driver.url, first.url, second.url}


async def test_known_missing_project_precedes_unrelated_downloads(fake_index):
    layer = HostCompatibilityLayer()
    client = Client(resolver=NabResolver, compat=layer)
    fake_index.add_pkg_version("first")
    fake_index.add_pkg_version("unrelated", "1", pep658=False)
    fake_index.add_pkg_version("unrelated", "2", pep658=False)

    with pytest.raises(ValueError, match="absent"):
        await client.resolve(
            ["first", "unrelated", "absent"], index_urls=[fake_index.url]
        )

    assert not any(url.endswith(".whl") for url in layer.urls)


async def test_transitive_miss_stops_further_unrelated_downloads(fake_index):
    layer = HostCompatibilityLayer()
    client = Client(resolver=NabResolver, compat=layer)
    fake_index.add_pkg_version("first", requirements=["absent"])
    for name in ("second", "third"):
        for version in ("1", "2"):
            fake_index.add_pkg_version(name, version, pep658=False)

    with pytest.raises(ValueError, match="absent"):
        await client.resolve(["first", "second", "third"], index_urls=[fake_index.url])

    # At most the current choice can start before the missing page arrives.
    assert sum(url.endswith(".whl") for url in layer.urls) <= 1


@pytest.mark.parametrize("delayed", ["left", "right"])
async def test_arrival_order_cannot_change_the_selected_versions(fake_index, delayed):
    first = fake_index.add_pkg_version("first")
    fake_index.add_pkg_version("left", "2", requirements=["shared>=2"])
    fake_index.add_pkg_version("right", "2", requirements=["shared<2"])
    for name in ("left", "right", "shared"):
        fake_index.add_pkg_version(name, "1")
    fake_index.add_pkg_version("shared", "2")
    release = asyncio.Event()

    class DelayedListing(HostCompatibilityLayer):
        @override
        async def fetch(self, url, options):
            if url.endswith(f"/{delayed}/"):
                await release.wait()
            if url == first.url + ".metadata":
                asyncio.get_running_loop().call_soon(release.set)

            return await super().fetch(url, options)

    client = Client(resolver=NabResolver, compat=DelayedListing())
    plan = await asyncio.wait_for(
        client.resolve(
            ["first", "left", "right"],
            index_urls=[fake_index.url],
            constraints=["shared>=1"],
        ),
        timeout=5,
    )

    assert {p.name: p.version for p in plan.packages} == {
        "first": "1.0.0",
        "left": "2",
        "right": "1",
        "shared": "2",
    }


async def test_backtracking_prefetches_sidecars_only(fake_index):
    layer = HostCompatibilityLayer()
    client = Client(resolver=NabResolver, compat=layer)
    older = fake_index.add_pkg_version("transfer", "1", pep658=False)
    skipped = fake_index.add_pkg_version("transfer", "2")
    direct = fake_index.add_pkg_version("transfer", "3")
    for version in ("4", "5", "6"):
        fake_index.add_pkg_version("transfer", version, requirements=["core>=2"])
    fake_index.add_pkg_version("core", "1")

    plan = await client.resolve(["core==1", "transfer"], index_urls=[fake_index.url])

    assert {w.url for w in plan.wheels if w.name == "transfer"} == {direct.url}
    assert skipped.url + ".metadata" in layer.urls
    assert older.url not in layer.urls
    assert len(set(layer.urls)) == len(layer.urls)
    assert not any(url.endswith(".whl") for url in layer.urls)


@pytest.mark.parametrize("constrained", [True, False])
@pytest.mark.parametrize("installed", [True, False])
async def test_required_replacements_download_in_parallel(
    fake_index, installed, constrained
):
    names = ["first", "second"]
    layer = PairedWheels(missing_metadata=False)
    if not installed:
        layer.lockfile = DictLockFile(
            {name: LockedPackage(name, "1") for name in names}
        )

    wheels = [fake_index.add_pkg_version(name, "2", pep658=False) for name in names]
    request = ResolveRequest(
        requirements=["first>=2", "second>=2"],
        constraints=["first==2"] if constrained else [],
        index_urls=["PYODIDE", fake_index.url],
        installed=dict.fromkeys(names, "1") if installed else {},
        reinstall=installed,
    )

    plan = await asyncio.wait_for(NabResolver(layer, request).resolve(), timeout=5)

    assert layer.started == {wheel.url for wheel in wheels}
    assert {wheel.url for wheel in plan.wheels} == layer.started
    assert not plan.lockfile_packages
    assert plan.reinstall is installed


@pytest.mark.parametrize("direct", [True, False])
async def test_repeated_root_only_fetches_the_requested_file(
    nab_client, fake_index, direct
):
    requested = fake_index.add_pkg_version("internal-lib", "1")
    fake_index.add_pkg_version("internal-lib", "2")
    restriction = requested.url if direct else "internal-lib==1"

    plan = await nab_client.resolve(["Internal_Lib", restriction])

    assert [wheel.url for wheel in plan.wheels] == [requested.url]
    if direct:
        assert nab_client.compat_layer.urls == [requested.url]
    else:
        assert nab_client.compat_layer.urls == [
            f"{fake_index.url}/internal-lib/",
            requested.url + ".metadata",
        ]
