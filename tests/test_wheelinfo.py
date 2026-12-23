import pytest

from micropip.package_index import ProjectFile, ProjectInfo, ProjectPage
from micropip.resolver import Resolver
from micropip.wheelinfo import WheelInfo


def test_from_url():
    url = "https://test.com/dummy_module-0.0.1-py3-none-any.whl"
    wheel = WheelInfo.from_url(url)

    assert wheel.name == "dummy-module"
    assert str(wheel.version) == "0.0.1"
    assert wheel.url == url
    assert wheel.filename == "dummy_module-0.0.1-py3-none-any.whl"
    assert wheel.size is None
    assert wheel.sha256 is None


def test_from_url_with_percent_encoded_path():
    # Test URL with percent-encoded characters (+ encoded as %2B in version string)
    url = "https://test.com/dummy_module-1.0.0%2Blocalbuild.1-py3-none-any.whl"
    wheel = WheelInfo.from_url(url)

    assert wheel.name == "dummy-module"
    assert str(wheel.version) == "1.0.0+localbuild.1"
    assert wheel.url == url
    assert wheel.filename == "dummy_module-1.0.0+localbuild.1-py3-none-any.whl"
    assert wheel.size is None
    assert wheel.sha256 is None


def test_from_package_index():
    name = "dummy-module"
    filename = "dummy_module-0.0.1-py3-none-any.whl"
    url = "https://test.com/dummy_module-0.0.1-py3-none-any.whl"
    version = "0.0.1"
    sha256 = "dummy-sha256"
    size = 1234
    core_metadata = True

    wheel = WheelInfo.from_package_index(
        name, filename, url, version, sha256, size, core_metadata
    )

    assert wheel.name == name
    assert str(wheel.version) == version
    assert wheel.url == url
    assert wheel.filename == filename
    assert wheel.size == size
    assert wheel.sha256 == sha256
    assert wheel.core_metadata == core_metadata


@pytest.mark.parametrize(
    "header, expected",
    [(b"requires-python: >=3.14,\r\n <3.16", ">=3.14, <3.16"), (b"", ">=3.12")],
)
def test_python_requirement_from_index_and_metadata(header, expected):
    filename = "demo-1-py3-none-any.whl"
    file = ProjectFile(
        filename,
        f"https://example.org/{filename}",
        core_metadata=True,
        requires_python=">=3.12",
    )
    project = ProjectInfo.from_project_page(ProjectPage("demo", [file]))
    (wheel,) = next(iter(project.releases.values()))

    assert wheel.requires_python == ">=3.12"

    wheel.set_pep658_metadata(b"Name: demo\nVersion: 1\n" + header)

    assert wheel.requires_python == expected


@pytest.mark.parametrize(
    "fields, available",
    [
        ({"core-metadata": False, "dist-info-metadata": True}, False),
        ({"core-metadata": {}}, False),
        ({"dist-info-metadata": True}, True),
        ({"data-dist-info-metadata": True}, True),
    ],
)
def test_separate_metadata_availability(fields, available):
    filename = "demo-1-py3-none-any.whl"
    file = {"filename": filename, "url": f"https://example.org/{filename}", **fields}
    project = ProjectInfo.from_simple_json_api({"name": "demo", "files": [file]})
    (wheel,) = next(iter(project.releases.values()))

    assert wheel.pep658_metadata_available() is available


def test_metadata_url_keeps_query_and_drops_wheel_hash():
    url = "https://example.org/demo-1-py3-none-any.whl"
    wheel = WheelInfo.from_url(f"{url}?download=1#sha256=abc")

    assert wheel.metadata_url == f"{url}.metadata?download=1"


@pytest.mark.asyncio
async def test_download(wheel_catalog, host_compat_layer):
    pytest_wheel = wheel_catalog.get("pytest")
    wheel = WheelInfo.from_url(pytest_wheel.url)

    assert wheel._metadata is None

    await Resolver(host_compat_layer).download_wheel(wheel)

    assert wheel._metadata is not None


@pytest.mark.asyncio
async def test_requires(wheel_catalog, host_compat_layer):
    pytest_wheel = wheel_catalog.get("pytest")
    wheel = WheelInfo.from_url(pytest_wheel.url)
    await Resolver(host_compat_layer).download_wheel(wheel)

    requirements_default = [str(r.name) for r in wheel.requires(set())]
    assert "pluggy" in requirements_default
    assert "hypothesis" not in requirements_default

    requirements_extra_testing = [str(r.name) for r in wheel.requires({"testing"})]
    assert "pluggy" in requirements_extra_testing
    assert "hypothesis" in requirements_extra_testing


@pytest.mark.asyncio
async def test_download_pep658_metadata(wheel_catalog, host_compat_layer):
    pytest_wheel = wheel_catalog.get("pytest")
    sha256 = "dummy-sha256"
    size = 1234

    # 1) metadata available
    wheel_with_metadata = WheelInfo.from_package_index(
        pytest_wheel.name,
        pytest_wheel.filename,
        pytest_wheel.url,
        pytest_wheel.version,
        sha256,
        size,
        core_metadata=True,
    )

    assert wheel_with_metadata.pep658_metadata_available()
    assert wheel_with_metadata._metadata is None
    await Resolver(host_compat_layer).download_wheel_metadata(wheel_with_metadata)
    assert wheel_with_metadata._metadata is not None

    # metadata should be calculated from the metadata file
    deps = wheel_with_metadata._metadata.deps
    assert None in deps
    assert "testing" in deps

    # 2) metadata not available
    wheel_without_metadata = WheelInfo.from_package_index(
        pytest_wheel.name,
        pytest_wheel.filename,
        pytest_wheel.url,
        pytest_wheel.version,
        sha256,
        size,
        core_metadata=None,
    )

    assert not wheel_without_metadata.pep658_metadata_available()
    assert wheel_without_metadata._metadata is None
    await Resolver(host_compat_layer).download_wheel_metadata(wheel_without_metadata)
    assert wheel_without_metadata._metadata is None

    # 3) the metadata extracted from the wheel should be the same
    wheel = WheelInfo.from_package_index(
        pytest_wheel.name,
        pytest_wheel.filename,
        pytest_wheel.url,
        pytest_wheel.version,
        sha256,
        size,
        core_metadata=None,
    )

    assert wheel._metadata is None
    await Resolver(host_compat_layer).download_wheel(wheel)
    assert wheel._metadata is not None

    assert wheel._metadata.deps == wheel_with_metadata._metadata.deps


@pytest.mark.asyncio
async def test_download_pep658_metadata_checksum(wheel_catalog, host_compat_layer):
    pytest_wheel = wheel_catalog.get("pytest")
    sha256 = "dummy-sha256"
    size = 1234

    wheel = WheelInfo.from_package_index(
        pytest_wheel.name,
        pytest_wheel.filename,
        pytest_wheel.url,
        pytest_wheel.version,
        sha256,
        size,
        core_metadata={"sha256": "dummy-sha256"},
    )

    assert wheel._metadata is None
    with pytest.raises(RuntimeError, match="Invalid checksum: expected dummy-sha256"):
        await Resolver(host_compat_layer).download_wheel_metadata(wheel)

    checksum = "62eb95408ccec185e7a3b8f354a1df1721cd8f463922f5a900c7bf4b69c5a4e8"  # TODO: calculate this from the file
    wheel = WheelInfo.from_package_index(
        pytest_wheel.name,
        pytest_wheel.filename,
        pytest_wheel.url,
        pytest_wheel.version,
        sha256,
        size,
        core_metadata={"sha256": checksum},
    )

    assert wheel._metadata is None
    await Resolver(host_compat_layer).download_wheel_metadata(wheel)
    assert wheel._metadata is not None
