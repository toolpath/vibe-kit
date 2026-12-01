"""The ``kit_post`` host handler against a mocked ``adsk``: the artifacts-folder
guard, the revision and ownership guards, per-operation outcomes, the time
budget, and the post lookup."""

from __future__ import annotations

import importlib
import sys
import types
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import cast
from unittest.mock import MagicMock

import pytest
from fusion_fakes import ADDIN_SOURCE, addin_package

WCS = {
    "origin_mm": [0.0, 0.0, 0.0],
    "x_axis": [1.0, 0.0, 0.0],
    "y_axis": [0.0, 1.0, 0.0],
    "z_axis": [0.0, 0.0, 1.0],
}


@dataclass
class FOp:
    operationId: int
    name: str
    owner: str | None
    valid: bool = True
    strategy: str = "face"
    parentSetup: SimpleNamespace = field(
        default_factory=lambda: SimpleNamespace(operationId=2, name="1 +Z")
    )

    @property
    def attributes(self) -> dict[str, str]:
        return {} if self.owner is None else {"workspace_id": self.owner}


@dataclass
class World:
    ops: list[FOp]
    revision: str = "rev-1"
    posted: list[int] = field(default_factory=list)
    fail: set[int] = field(default_factory=set)


def _workspace(tmp: Path) -> Path:
    (tmp / "ws" / ".camkit").mkdir(parents=True)
    (tmp / "ws" / ".camkit" / "state.sqlite3").write_bytes(b"")
    (tmp / "ws" / "artifacts").mkdir()
    return (tmp / "ws" / "artifacts").resolve()


@pytest.fixture
def post(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[Callable[[World], ModuleType]]:
    with addin_package(monkeypatch, ADDIN_SOURCE) as package:
        cam_ns = cast(MagicMock, sys.modules["adsk.cam"])

        def make(world: World) -> ModuleType:
            def ok(payload: object = None) -> dict[str, object]:
                return {"isError": False, "payload": payload}

            def error(
                text: str, payload: object = None, **_: object
            ) -> dict[str, object]:
                return {"isError": True, "text": text, "payload": payload}

            base = f"{package}.commands.mcpServer.tools"
            common = types.ModuleType(f"{base}._common")
            common.ok, common.error = ok, error  # type: ignore[attr-defined]
            common.design = lambda: SimpleNamespace()  # type: ignore[attr-defined]
            cam_common = types.ModuleType(f"{base}._cam_common")
            cam_common.walk_operations = lambda cam: list(world.ops)  # type: ignore[attr-defined]
            cam_common.op_state_facts = lambda op, cam=None: {  # type: ignore[attr-defined]
                "has_toolpath": op.valid,
                "is_toolpath_valid": op.valid,
            }
            monkeypatch.setitem(sys.modules, common.__name__, common)
            monkeypatch.setitem(sys.modules, cam_common.__name__, cam_common)
            mod = importlib.import_module(f"{package}.camkit_host.kit_post")
            kit_cam = importlib.import_module(f"{package}.camkit_host.kit_cam")
            targets = importlib.import_module(f"{package}.camkit_host.targets")
            body = SimpleNamespace(revisionId=world.revision)
            monkeypatch.setattr(
                targets, "resolve", lambda design, target: SimpleNamespace(body=body)
            )
            fake_cam = SimpleNamespace()

            def post_process(op: FOp, inp: SimpleNamespace) -> bool:
                if op.operationId in world.fail:
                    raise RuntimeError("Post processing failed")
                world.posted.append(op.operationId)
                Path(inp.folder, f"{inp.name}.nc").write_text(f"G0 X{op.operationId}\n")
                return True

            fake_cam.postProcess = post_process
            monkeypatch.setattr(kit_cam, "cam_or_refusal", lambda: fake_cam)
            monkeypatch.setattr(kit_cam, "camkit_attributes", lambda attrs: attrs)
            monkeypatch.setattr(kit_cam, "setup_readback", lambda s: {"wcs": WCS})
            monkeypatch.setattr(mod, "find_post", lambda cam: tmp_path / "fanuc.cps")
            cam_ns.PostProcessInput.create = lambda name, path, folder, units: (
                SimpleNamespace(name=name, folder=folder, isOpenInEditor=True)
            )
            return mod

        yield make


def _payload(result: dict[str, object]) -> dict[str, object]:
    assert result["isError"] is False, result
    return cast(dict[str, object], result["payload"])


def _code(result: dict[str, object]) -> str:
    assert result["isError"] is True, result
    return str(cast(dict[str, object], result["payload"])["code"])


def _rows(result: dict[str, object]) -> list[dict[str, object]]:
    return cast(list[dict[str, object]], _payload(result)["operations"])


def test_posts_owned_operations_one_file_each(
    post: Callable[[World], ModuleType], tmp_path: Path
) -> None:
    world = World([FOp(3, "1 Face", "ws"), FOp(4, "2 Rough", "ws")])
    mod = post(world)
    result = mod.kit_post([3, 4], "ws", str(_workspace(tmp_path)), "", "rev-1")
    rows = _rows(result)
    assert [r["status"] for r in rows] == ["posted", "posted"]
    assert [Path(str(r["file"])).name for r in rows] == ["1000.nc", "1001.nc"]
    first = Path(str(rows[0]["file"]))
    assert first.parent.parent.name == "posts"
    assert first.read_text() == "G0 X3\n" and rows[0]["bytes"] == 6
    assert rows[0]["wcs"] == WCS and rows[0]["setup_name"] == "1 +Z"
    assert len(str(rows[0]["sha256"])) == 64


def test_foreign_missing_and_ungenerated_operations_are_not_posted(
    post: Callable[[World], ModuleType], tmp_path: Path
) -> None:
    world = World(
        [FOp(3, "mine", "ws"), FOp(4, "theirs", "other"), FOp(5, "bare", None),
         FOp(6, "empty", "ws", valid=False), FOp(7, "broken", "ws")],
        fail={7},
    )  # fmt: skip
    mod = post(world)
    rows = _rows(
        mod.kit_post([3, 4, 5, 6, 7, 99], "ws", str(_workspace(tmp_path)), "", "rev-1")
    )
    assert [r["status"] for r in rows] == [
        "posted", "not_owned", "not_owned", "no_toolpath", "post_failed", "not_found",
    ]  # fmt: skip
    assert "Post processing failed" in str(rows[4]["error"])
    assert world.posted == [3]


def test_the_budget_leaves_the_rest_for_another_call(
    post: Callable[[World], ModuleType], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World([FOp(3, "a", "ws"), FOp(4, "b", "ws")])
    mod = post(world)
    monkeypatch.setattr(mod, "BUDGET_S", -1.0)
    rows = _rows(mod.kit_post([3, 4], "ws", str(_workspace(tmp_path)), "", "rev-1"))
    assert [r["status"] for r in rows] == ["budget_exhausted", "budget_exhausted"]


def test_refusals(post: Callable[[World], ModuleType], tmp_path: Path) -> None:
    mod = post(World([FOp(3, "a", "ws")]))
    artifacts = str(_workspace(tmp_path))
    assert _code(mod.kit_post([3], "ws", artifacts, "", "rev-0")) == "revision_changed"
    assert _code(mod.kit_post([], "ws", artifacts, "", "rev-1")) == "invalid_input"
    assert _code(mod.kit_post([3, 3], "ws", artifacts, "", "rev-1")) == "invalid_input"
    assert _code(mod.kit_post([3], "", artifacts, "", "rev-1")) == "invalid_input"
    elsewhere = tmp_path / "loose" / "artifacts"
    elsewhere.mkdir(parents=True)
    for bad in ("relative/artifacts", str(tmp_path / "nope"), str(elsewhere),
                str(tmp_path / "ws"), artifacts + "/../artifacts"):  # fmt: skip
        result = mod.kit_post([3], "ws", bad, "", "rev-1")
        assert _code(result) == "invalid_input", bad


def test_find_post_falls_back_to_the_install(
    post: Callable[[World], ModuleType], tmp_path: Path
) -> None:
    mod = post(World([]))
    bundle = tmp_path / "Fusion.app" / "Contents" / "Libraries"
    posts = bundle / "Applications" / "CAM360" / "Data" / "Posts"
    posts.mkdir(parents=True)
    (posts / "fanuc.cps").write_text("// post")
    module_file = bundle / "Python" / "adsk" / "core.py"
    module_file.parent.mkdir(parents=True)
    assert mod._bundle_post(module_file) == posts / "fanuc.cps"
    assert mod._bundle_post(tmp_path / "elsewhere" / "core.py") is None
