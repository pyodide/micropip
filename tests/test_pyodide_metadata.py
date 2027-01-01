import hashlib
import json

import pytest
from fake_index import build_wheel

from micropip.wheelinfo import WheelInfo
from tools.pyodide_metadata import collect


def test_collect_runtime_dependencies(tmp_path):
    filename, content, _ = build_wheel(
        "client",
        "1",
        requirements=["base"],
        requires_python=">=3.13",
        extras={"fast": ["accelerator"]},
    )
    digest = hashlib.sha256(content).hexdigest()
    wheel_path = tmp_path / filename
    wheel_path.write_bytes(content)
    package = {"file_name": filename, "sha256": digest, "depends": []}
    lock = {
        "info": {"python": "3.14.2", "arch": "wasm32"},
        "packages": {
            "client": package,
            "resource": {"file_name": "data.zip", "depends": []},
        },
    }
    (tmp_path / "pyodide-lock.json").write_text(json.dumps(lock))

    records, additions = collect(tmp_path)
    name, *headers = records[digest]
    wheel = WheelInfo.from_url(name)
    wheel.set_pep658_metadata("\n".join(headers).encode())

    assert not additions
    assert not wheel.downloaded
    assert wheel.requires_python == ">=3.13"
    assert [req.name for req in wheel.requires(set())] == ["base"]
    assert [req.name for req in wheel.requires({"fast"})] == ["base", "accelerator"]

    _, rebuilt, _ = build_wheel("client", "1", requirements=["other"])
    wheel_path.write_bytes(rebuilt)

    with pytest.raises(ValueError, match="checksum"):
        collect(tmp_path)


def test_complete_runtime_dependencies(tmp_path):
    filename, content, _ = build_wheel(
        "app",
        "1",
        tag="cp314-cp314-pyemscripten_2026_0_wasm32",
        requirements=[
            'timezone>=2; sys_platform == "emscripten"',
            'other; sys_platform == "win32"',
            "via-child",
            "incompatible>=2",
            "unavailable",
        ],
        extras={"speed": ["accelerator"]},
    )
    digest = hashlib.sha256(content).hexdigest()
    (tmp_path / filename).write_bytes(content)
    packages = {
        name: {"file_name": f"{name}.zip", "version": "1", "depends": []}
        for name in (
            "other",
            "via-child",
            "incompatible",
            "accelerator",
            "child",
            "timezone",
        )
    }
    packages["timezone"]["version"] = "2"
    packages["child"]["depends"] = ["via_child"]
    packages["app"] = {"file_name": filename, "sha256": digest, "depends": ["child"]}
    lock = {"info": {"python": "3.14.2", "arch": "wasm32"}, "packages": packages}
    (tmp_path / "pyodide-lock.json").write_text(json.dumps(lock))

    headers, missing = collect(tmp_path)

    name, *lines = headers[digest]
    wheel = WheelInfo.from_url(name)
    wheel.set_pep658_metadata("\n".join(lines).encode())

    assert {
        req.name
        for req in wheel.requires({"speed"}, environment={"sys_platform": "emscripten"})
    } == {"accelerator", "timezone", "via-child"}
    assert missing == {digest: [filename, 'timezone>=2; sys_platform == "emscripten"']}
