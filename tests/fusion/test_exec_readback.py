"""The executor's live run on plate A's CAM export, kept as regression fixtures.

Recorded 2026-11-30 on Fusion 2706.1.17 (macOS arm64) against "CAM Kit executor
plate X" (the fixture plate, faces identical to ``kit_faces.json``): every pass of
``cam_export/plate_a_top.zip`` translated, prepared (setup, hidden helper
geometry, sheet import) and executed with ``kit_exec_*``, then generated with
``cam_generate``/``cam_get_status``. The tests tie today's translation to what
Fusion accepted and read back then.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from pathlib import Path
from typing import cast

import pytest

from camkit.cam_export import read
from camkit.cam_export.translate import (
    CurveSelection,
    OperationSpec,
    ParameterWrite,
    PointSelection,
    translate_pass,
    translate_setups,
)
from camkit.cam_export.translate.passes import Arc, PassSpec
from camkit.fusion import OperationRecord
from camkit.fusion.exec import ToolpathStats, feed_writes

FIXTURES = Path(__file__).parents[1] / "fixtures" / "plate"
EXEC = FIXTURES / "exec"

type Json = dict[str, object]


def _load(name: str) -> Json:
    return cast(Json, json.loads((EXEC / name).read_text()))


def _passes() -> list[tuple[PassSpec, OperationSpec]]:
    """Each pass's operations as mapping 2 drew them when this was recorded:
    polylines as given, before the refit."""
    export = read(FIXTURES / "cam_export" / "plate_a_top.zip")
    [setup] = translate_setups(export)
    out: list[tuple[PassSpec, OperationSpec]] = []
    for t in setup.passes:
        spec = t.pass_.spec
        assert spec is not None and t.unmapped is None
        drawn = translate_pass(spec, setup.setup.wcs, refit_curves=False)
        out.extend((spec, op) for op in drawn)
    return out


def _operations() -> list[Json]:
    rows = cast(list[Json], _load("operations.json")["operations"])
    return [cast(Json, r["payload"]) for r in rows]


def _plan_guid(tool_key: str) -> str:
    plan = json.loads((FIXTURES / "cam_export" / "plate_a_top_plan.json").read_text())
    return str(plan["tools"][tool_key]["source"]["guid"])


def test_every_pass_became_its_operation_in_order() -> None:
    passes = _passes()
    ops = _operations()
    assert [(op.name, op.strategy) for _, op in passes] == [
        (str(o["name"]), str(o["strategy"])) for o in ops
    ]
    assert [o["strategy"] for o in ops] == [
        "face",
        "adaptive",
        "face",
        "flat",
        "contour2d",
        "drill",
        "drill",
    ]
    for (p, _), o in zip(passes, ops, strict=True):
        record = OperationRecord.decode(o, "op")
        assert record.tool is not None and record.tool.guid == _plan_guid(p.tool)
        assert record.preset_name == "Aluminum"
        assert record.attributes["workspace_id"] == "executor-live-plate-x"
        assert record.attributes["logical_id"] == f"plate-a-top/{record.name}"


def _lands(write: ParameterWrite, reading: Mapping[str, object]) -> bool:
    """Whether a written value is what Fusion read back."""
    v = write.value
    if isinstance(v, str) and v.endswith(" mm"):
        mm = reading.get("value_mm")
        return isinstance(mm, float) and math.isclose(
            mm, float(v.removesuffix(" mm")), abs_tol=1e-9
        )
    if isinstance(v, str) and v.startswith("'"):
        return reading.get("value") == v.strip("'")
    if isinstance(v, bool | int):
        return reading.get("value") == v
    return str(reading.get("expression")).replace(" ", "") == v.replace(" ", "")


def test_every_write_reads_back_or_is_a_recorded_fusion_fact() -> None:
    """Writes land as written; the exceptions are parameters the strategy lacks
    (``skipped``, read back missing) and a disabled one (``mismatches``)."""
    for (p, spec), o in zip(_passes(), _operations(), strict=True):
        params = cast(Mapping[str, Mapping[str, object]], o["parameters"])
        skipped = set(cast(list[str], o["skipped"]))
        mismatched = {str(m["name"]) for m in cast(list[Json], o["mismatches"])}
        writes = [*spec.writes, *feed_writes(p.feeds, p.ramp_deg, spec.strategy)]
        for w in spec.writes:
            reading = params[w.name]
            if w.name in skipped:
                assert reading == {"missing": True}, (spec.name, w.name)
                assert w.stage == "optional", (spec.name, w.name)
            elif w.name not in mismatched:
                assert _lands(w, reading), (spec.name, w.name, reading)
        assert len(writes) > len(spec.writes)
    contour = _operations()[4]
    assert contour["mismatches"] == [
        {
            "name": "numberOfFinishingStepovers",
            "written": 0,
            "read": 1,
            "expression": "0",
            "is_editable": False,
        }
    ]


def test_strategy_facts_of_this_fusion_build() -> None:
    ops = {str(o["name"]): o for o in _operations()}
    adaptive = ops["2 AdaptiveRough"]
    # f360's 'trimmed' is not among adaptive's shaft-and-holder modes here.
    assert str(adaptive["shaft_and_holder_mode"]).startswith("not offered")
    assert "'trimmed'" not in str(adaptive["shaft_and_holder_mode"])
    assert set(cast(list[str], adaptive["skipped"])) == {
        "feedHeight_mode",
        "feedHeight_offset",
    }
    assert ops["4 FinishFloor"]["shaft_and_holder_mode"] == "set"
    assert ops["5 FinishWall"]["shaft_and_holder_mode"] == "not offered"
    assert ops["1 FacingRough"]["shaft_and_holder_mode"] is None
    for name in ("6 Finish", "7 Finish"):
        assert "tool_rampAngle" in cast(list[str], ops[name]["skipped"])


def test_selections_read_back_as_drawn() -> None:
    for (_, spec), o in zip(_passes(), _operations(), strict=True):
        back = cast(Json, o["selection"])
        sel = spec.selection
        assert back["param"] == (sel.param if sel is not None else None)
        if isinstance(sel, CurveSelection):
            rows = cast(list[Json], back["selections"])
            assert len(rows) == len(sel.chains)
            for row, chained in zip(rows, sel.chains, strict=True):
                lines = sum(
                    1 if isinstance(q, Arc) else len(q.points) - 1
                    for q in chained.chain.pieces
                )
                assert row["type"] == "ChainSelection"
                assert row["input_count"] == lines
                assert row["has_error"] is False
                assert row["is_open"] is (not chained.chain.closed)
                # Every chain here starts with a line, so no arc runs against it.
                assert row["is_reverted"] is chained.reversed
        else:
            assert isinstance(sel, PointSelection)
            assert back == {
                "param": "holePoints",
                "kind": "objects",
                "count": len(sel.points),
                "types": ["SketchPoint"],
            }


def test_prepare_drew_everything_and_left_the_body_alone() -> None:
    prep = cast(Json, _load("prepare.json")["payload"])
    helper = cast(Json, prep["helper"])
    assert helper["name"] == "Toolpath helper geometry"
    assert helper["visible"] is False and helper["created"] is True
    assert cast(Json, helper["attributes"])["role"] == "helper_geometry"
    drawings = cast(list[Json], prep["drawings"])
    assert [d["status"] for d in drawings] == ["drawn"] * 7
    assert prep["sheets"] == [
        {"entry": "surfaces/1.step", "status": "imported", "faces": 9}
    ]
    setup = cast(Json, prep["setup"])
    assert cast(Json, setup["wcs"])["origin_mm"] == [0.0, 0.0, 0.0]
    stock = cast(Json, setup["stock"])
    lo = cast(list[float], stock["world_lower_mm"])
    hi = cast(list[float], stock["world_upper_mm"])
    assert lo == pytest.approx([-25, -20, -10]) and hi == pytest.approx([25, 20, 2])
    models = cast(list[Json], setup["models"])
    assert models[0]["body_revision"] == prep["body_revision_after"]


def test_refusals_left_nothing_behind() -> None:
    data = _load("refusals.json")
    codes = [(r["name"], r["code"]) for r in cast(list[Json], data["refusals"])]
    assert codes == [
        ("isolation: refused parameter", "parameter_refused"),
        ("isolation: unknown strategy", "unknown_strategy"),
    ]
    assert data["operation_count_after"] == 7


def _fed_length_mm(index: int) -> float:
    export = read(FIXTURES / "cam_export" / "plate_a_top.zip")
    action = export.milling_actions()[index]
    tp = export.toolpath(action)
    assert tp is not None
    return sum(
        tp.points[i].distance_to(tp.points[i - 1])
        for i in range(1, len(tp.points))
        if not tp.rapid[i]
    )


def test_every_operation_generated_a_nonempty_path_near_the_exports() -> None:
    gen = cast(list[Json], _load("generation.json")["generation"])
    assert len(gen) == 7
    for k, g in enumerate(gen):
        stats = ToolpathStats.decode(g["stats"], "stats")
        assert g["state"] == "valid" and stats.state == "valid"
        assert stats.machining_time_s is not None and stats.machining_time_s > 0
        assert stats.feed_distance_mm is not None
        # Coarse: Fusion's feed distance within 15 % of tp-rs's fed length.
        assert stats.feed_distance_mm == pytest.approx(_fed_length_mm(k), rel=0.15)
    warnings = {
        str(g["address"]): ToolpathStats.decode(g["stats"], "s").warning for g in gen
    }
    assert str(warnings["1 +Z (executor) / 2 AdaptiveRough"]).startswith(
        "Top height is below the stock in the cutting area."
    )
