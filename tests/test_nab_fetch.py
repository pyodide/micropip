"""Use separate metadata when available and keep the wheel on fallback."""

from typing import override

import pytest
from host_compat import HostCompatibilityLayer

from micropip import Client
from micropip.compat import FetchOptions, FetchResponse
from micropip.nab import NabResolver
from micropip.resolution import ResolveRequest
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
