from pathlib import Path

import pytest

from micropip._vendored.packaging.src.packaging.requirements import InvalidRequirement
from micropip.metadata import Metadata, UnknownExtra

TEST_METADATA_DIR = Path(__file__).parent / "test_data" / "metadata"


@pytest.mark.parametrize(
    "metadata_path, extras, expected",
    [
        (
            "boto3-1.28.51-py3-none-any.whl.metadata",
            (),
            ["botocore", "jmespath", "s3transfer"],
        ),
        (
            "requests-2.31.0-py3-none-any.whl.metadata",
            (),
            ["certifi", "urllib3", "charset-normalizer", "idna"],
        ),
        (
            "requests-2.31.0-py3-none-any.whl.metadata",
            (
                "socks",
                "use_chardet_on_py3",
            ),
            ["certifi", "urllib3", "charset-normalizer", "idna", "PySocks", "chardet"],
        ),
    ],
)
def test_Metadata_requires(metadata_path, extras, expected):
    metadata = (TEST_METADATA_DIR / metadata_path).read_bytes()
    m = Metadata(metadata)

    reqs = m.requires(extras)
    reqs_set = {r.name for r in reqs}
    assert reqs_set == set(expected)


def test_shared_marker_keeps_each_requirement_and_its_environment():
    metadata = Metadata(
        b'Requires-Dist: first[a]>=2; python_version >= "3.14"\n'
        b'Requires-Dist: second[b]<4; python_version >= "3.14"\n'
        b'Requires-Dist: third @ https://example.org/path;param ; python_version >= "3.14"\n'
    )

    first, second, third = metadata.requires(environment={"python_version": "3.14"})

    assert (first.extras, str(first.specifier)) == ({"a"}, ">=2")
    assert (second.extras, str(second.specifier)) == ({"b"}, "<4")
    assert third.url == "https://example.org/path;param"
    assert not metadata.requires(environment={"python_version": "3.13"})


def test_invalid_dependency_preserves_the_complete_requirement():
    text = 'broken >=; extra == "cli"'

    with pytest.raises(InvalidRequirement) as error:
        Metadata(f'Requires-Dist: ok; extra == "cli"\nRequires-Dist: {text}\n'.encode())

    assert error.value.source == text


def test_Metadata_equivalent_extras():
    # Requests 2.31.0 declares the extra as use_chardet_on_py3.
    metadata = Metadata(
        (TEST_METADATA_DIR / "requests-2.31.0-py3-none-any.whl.metadata").read_bytes()
    )
    reqs = metadata.requires(("use-chardet-on-py3", "Use.Chardet_-On.Py3"))
    assert [r.name for r in reqs].count("chardet") == 1


def test_Metadata_extra_invalid():
    metadata = (
        TEST_METADATA_DIR / "boto3-1.28.51-py3-none-any.whl.metadata"
    ).read_bytes()
    m = Metadata(metadata)
    extras = ("invalid",)

    with pytest.raises(UnknownExtra, match="Unknown extra"):
        m.requires(extras)


def test_Metadata_marker():
    metadata = (
        TEST_METADATA_DIR / "urllib3-2.0.5-py3-none-any.whl.metadata"
    ).read_bytes()
    m = Metadata(metadata)
    extras = ("brotli", "zstd")

    reqs = m.requires(extras)
    markers = {r.name: str(r.marker) for r in reqs}

    assert "brotli" in markers
    assert (
        markers["brotli"]
        == 'platform_python_implementation == "CPython" and extra == "brotli"'
    )

    assert "zstandard" in markers
    assert markers["zstandard"] == 'extra == "zstd"'


def test_Metadata_extra_of_requires():
    metadata = (
        TEST_METADATA_DIR / "boto3-1.28.51-py3-none-any.whl.metadata"
    ).read_bytes()
    m = Metadata(metadata)
    extras = ("crt",)

    reqs = m.requires(extras)
    reqs_set = {r.name: r.extras for r in reqs}

    assert "botocore" in reqs_set
    assert reqs_set["botocore"] == {"crt"}


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
def test_dependencies_stop_at_the_description(newline):
    data = newline.join(
        [
            b"Metadata-Version: 2.1",
            b"requires-Dist: real",
            b"    >=1",
            b"",
            b"Requires-Dist: example",
            b"Requires-Python: >=4",
        ]
    )

    metadata = Metadata(data)

    assert [str(req) for req in metadata.requires()] == ["real>=1"]
    assert metadata.requires_python is None


def test_requested_extras_use_separate_marker_contexts():
    metadata = Metadata(
        b"Provides-Extra: Fast_Path\n"
        b"Provides-Extra: secure\n"
        b"Requires-Dist: core\n"
        b"Requires-Dist: shared; extra == 'fast-path' or extra == 'secure'\n"
        b"Requires-Dist: fast-only; extra == 'fast-path' and python_version >= '3.13'\n"
        b"Requires-Dist: neither; extra == 'fast-path' and extra == 'secure'\n"
    )

    current = metadata.requires(["fast.path"])
    combined = metadata.requires(
        {"secure", "fast-path"}, environment={"python_version": "3.13"}
    )
    earlier = metadata.requires(["fast-path"], environment={"python_version": "3.12"})

    assert [req.name for req in combined] == ["core", "shared", "fast-only"]
    assert [req.name for req in earlier] == ["core", "shared"]
    assert [req.name for req in metadata.requires()] == ["core"]
    assert metadata.requires(["fast-path"]) == current
    assert {req.name for req in metadata.deps["secure"]} == {"shared"}
