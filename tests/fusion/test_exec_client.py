"""The executor client (``camkit.fusion.exec``) against an in-memory host."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import cast

import pytest

from camkit._json import JSONValue
from camkit.cam_export import read
from camkit.cam_export.translate import OperationSpec, translate_setups
from camkit.cam_export.translate.passes import PassSpec
from camkit.errors import FusionError, InvalidInput
from camkit.fusion import CaptureTarget, ExecTool, Ownership
from camkit.fusion.exec import (
    encode_spec,
    execute_operation,
    feed_writes,
    generate,
    prepare_setup,
)
from camkit.geometry import Frame, Vec3
from camkit.ids import DocumentHandle

FIXTURES = Path(__file__).parents[1] / "fixtures" / "plate"
OWNER = Ownership("ws", "plate", "m1")
DOC = "inst/session:" + "ab" * 16
TOOL = ExecTool(4, "f" * 64)

type Reply = Callable[[dict[str, JSONValue]], JSONValue]


class Host:
    """Answers ``call`` from per-tool functions; a FusionError reply raises."""

    def __init__(self, tools: Mapping[str, Reply]) -> None:
        self.tools = dict(tools)
        self.calls: list[tuple[str, dict[str, JSONValue], object]] = []

    def call(
        self,
        tool: str,
        arguments: Mapping[str, JSONValue] | None = None,
        *,
        document: DocumentHandle | str | None = None,
        timeout_s: float | None = None,
    ) -> JSONValue:
        args = dict(arguments or {})
        self.calls.append((tool, args, document))
        return self.tools[tool](args)


def _target(transform: list[float] | None = None) -> CaptureTarget:
    identity = [1.0, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0]
    return CaptureTarget(
        "", True, "root", "Body1", "rev-1", tuple(transform or identity)
    )


def _translated() -> list[tuple[PassSpec, OperationSpec]]:
    export = read(FIXTURES / "cam_export" / "plate_a_top.zip")
    [setup] = translate_setups(export)
    out: list[tuple[PassSpec, OperationSpec]] = []
    for t in setup.passes:
        assert t.pass_.spec is not None
        out.extend((t.pass_.spec, op) for op in t.operations)
    return out


def _operations() -> list[dict[str, object]]:
    data = json.loads((FIXTURES / "exec" / "operations.json").read_text())
    return [cast(dict[str, object], r["payload"]) for r in data["operations"]]


def test_encode_spec_keeps_order_stage_and_geometry() -> None:
    [(_, facing), (_, adaptive), *_rest, (_, drill)] = _translated()
    encoded = encode_spec(facing)
    assert encoded["strategy"] == "face"
    writes = cast(list[dict[str, object]], encoded["writes"])
    assert [w["stage"] for w in writes][:6] == ["input"] * 6
    assert writes[0] == {"name": "stepover", "value": "5.100000 mm", "stage": "input"}
    sel = cast(dict[str, object], encoded["selection"])
    [chain] = cast(list[dict[str, object]], sel["chains"])
    assert sel["param"] == "stockContours" and chain["closed"] is True
    [piece] = cast(list[dict[str, object]], chain["pieces"])
    assert len(cast(list[object], piece["line"])) == 5
    drill_sel = cast(dict[str, object], encode_spec(drill)["selection"])
    assert drill_sel["kind"] == "points" and drill_sel["points"] == [
        [2.000000000000001, -8.999999999999993, 0.508]
    ]
    assert encode_spec(adaptive)["shaft_and_holder_mode"] == "'trimmed'"


def test_feed_writes_put_a_drills_cutting_feed_on_its_plunge() -> None:
    [(p, _), *_rest, (drill_pass, _drill)] = _translated()
    mill = {w.name: w.value for w in feed_writes(p.feeds, p.ramp_deg, "face")}
    assert mill["tool_spindleSpeed"] == "15000.000000 rpm"
    assert mill["tool_feedPlunge"] == "2700.000000 mm/min"
    assert "tool_feedRetract" not in mill
    assert mill["tool_rampAngle"] == "2.0 deg"
    drill = feed_writes(drill_pass.feeds, 2.0, "drill")
    by = {w.name: w for w in drill}
    assert by["tool_feedPlunge"].value == by["tool_feedCutting"].value
    assert {w.stage for w in drill} == {"optional"}
    assert by["tool_feedCutting"].unit == "mm/min"


def test_prepare_places_the_part_frame_and_sends_every_drawing() -> None:
    seen: dict[str, JSONValue] = {}

    def prepare(args: dict[str, JSONValue]) -> JSONValue:
        seen.update(args)
        return {
            "setup": {
                "setup_id": 2,
                "name": "S",
                "wcs": {
                    "origin_mm": [10.0, 20.0, 5.0],
                    "x_axis": [0.0, 1.0, 0.0],
                    "y_axis": [-1.0, 0.0, 0.0],
                    "z_axis": [0.0, 0.0, 1.0],
                    "matrix_mm": [0.0] * 16,
                },
                "stock": {"wcs_lower_mm": [-25, -20, -10], "wcs_upper_mm": [25, 20, 2]},
                "expressions": {},
                "models": [],
            },
            "helper": {
                "occurrence_path": "Toolpath helper geometry:1",
                "created": True,
                "visible": False,
            },
            "drawings": [
                {
                    "key": "1 FacingRough",
                    "kind": "curves",
                    "status": "drawn",
                    "chains": 1,
                }
            ],
            "sheets": [{"entry": "surfaces/1.step", "status": "imported", "faces": 9}],
            "body_revision_after": "rev-1",
        }

    host = Host({"kit_exec_prepare": prepare})
    rotated = [
        0.0,
        -1.0,
        0.0,
        10.0,
        1.0,
        0.0,
        0.0,
        20.0,
        0.0,
        0.0,
        1.0,
        5.0,
        0,
        0,
        0,
        1.0,
    ]
    specs = [op for _, op in _translated()]
    out = prepare_setup(
        host,
        "S",
        _target(rotated),
        wcs=Frame.world(),
        stock_lower=Vec3(-25, -20, -10),
        stock_upper=Vec3(25, 20, 2),
        owner=OWNER,
        specs=specs,
        sheets={"surfaces/1.step": b"ISO-10303-21;"},
        document=DOC,
    )
    assert seen["origin_mm"] == [10.0, 20.0, 5.0]
    assert seen["x_axis"] == [0.0, 1.0, 0.0] and seen["z_axis"] == [0.0, 0.0, 1.0]
    assert seen["stock_wcs_lower_mm"] == [-25.0, -20.0, -10.0]
    assert len(cast(list[object], seen["drawings"])) == 7
    assert seen["sheets"] == [
        {"entry": "surfaces/1.step", "step_text": "ISO-10303-21;"}
    ]
    assert seen["workspace_id"] == "ws"
    assert out.setup_id == 2 and out.helper_visible is False
    assert out.sheets[0].faces == 9 and out.drawings[0].status == "drawn"
    assert host.calls[0][2] == DOC


def test_execute_turns_refusals_into_outcomes_and_reads_back_success() -> None:
    [(_p, spec), *_] = _translated()
    payload = _operations()[0]

    def created(args: dict[str, JSONValue]) -> JSONValue:
        assert cast(dict[str, object], args["spec"])["name"] == "1 FacingRough"
        assert args["logical_id"] == "plate"  # the caller's, as given
        return cast(JSONValue, payload)

    host = Host({"kit_exec_operation": created})
    ok = execute_operation(
        host, 2, _target(), spec, tool=TOOL, owner=OWNER, document=DOC
    )
    assert ok.ok and ok.operation is not None and ok.operation.strategy == "face"
    assert ok.skipped == (
        "useShaftAndHolder",
        "smoothingFilter",
        "legacySmoothingFilterTolerance",
    )
    assert ok.selection is not None and ok.selection["param"] == "stockContours"
    assert ok.placement_error is None

    def placed(error: str | None) -> Reply:
        def call(args: dict[str, JSONValue]) -> JSONValue:
            assert args["before_id"] == 7
            row = {"before_id": 7, "placed": error is None, "error": error}
            return cast(JSONValue, {**payload, "placement": row})

        return call

    for error in (None, "operation 7 is not in this setup"):
        moved = execute_operation(
            Host({"kit_exec_operation": placed(error)}),
            2,
            _target(),
            spec,
            tool=TOOL,
            owner=OWNER,
            document=DOC,
            before=7,
        )
        assert moved.ok and moved.placement_error == error

    def refused(args: dict[str, JSONValue]) -> JSONValue:
        raise FusionError("parameter_refused", "noSuchParameter: no such parameter")

    out = execute_operation(
        Host({"kit_exec_operation": refused}),
        2,
        _target(),
        spec,
        tool=TOOL,
        owner=OWNER,
        document=DOC,
    )
    assert (out.status, out.code, out.operation) == (
        "refused",
        "parameter_refused",
        None,
    )

    def invalid(args: dict[str, JSONValue]) -> JSONValue:
        raise InvalidInput("invalid_input", "spec.name is missing")

    out = execute_operation(
        Host({"kit_exec_operation": invalid}),
        2,
        _target(),
        spec,
        tool=TOOL,
        owner=OWNER,
        document=DOC,
    )
    assert out.code == "invalid_input"

    def stale(args: dict[str, JSONValue]) -> JSONValue:
        raise FusionError("stale_document", "another document is active")

    with pytest.raises(FusionError):
        execute_operation(
            Host({"kit_exec_operation": stale}),
            2,
            _target(),
            spec,
            tool=TOOL,
            owner=OWNER,
            document=DOC,
        )


def _stats(state: int = 0, time_s: float = 13.9) -> JSONValue:
    return {
        "operations": [
            {
                "operation_id": 3,
                "found": True,
                "name": "1 FacingRough",
                "strategy": "face",
                "operation_state": state,
                "has_toolpath": True,
                "is_toolpath_valid": state == 0,
                "machining_time_s": time_s,
                "feed_distance_mm": 625.7,
                "rapid_distance_mm": 7.8,
                "error": None,
                "warning": None,
            }
        ]
    }


def test_generate_waits_on_the_future_through_cam_get_status() -> None:
    polls: list[JSONValue] = [
        {"completed": False},
        {"completed": False},
        {"completed": True},
    ]
    host = Host(
        {
            "cam_generate": lambda a: {"handle": "gen1"},
            "cam_get_status": lambda a: polls.pop(0),
            "kit_exec_toolpath_stats": lambda a: _stats(),
        }
    )
    now = [0.0]
    [g] = generate(
        host,
        [(3, "S / 1 FacingRough")],
        document=DOC,
        poll_s=0.5,
        clock=lambda: now[0],
        sleep=lambda s: now.__setitem__(0, now[0] + s),
    )
    assert g.ok and g.handle == "gen1" and g.elapsed_s == 1.0
    assert g.stats is not None and g.stats.feed_distance_mm == 625.7
    statuses = [c[1] for c in host.calls if c[0] == "cam_get_status"]
    assert statuses == [{"handle": "gen1", "include_operations": False}] * 3
    assert all("isGenerating" not in json.dumps(c[1]) for c in host.calls)


def test_generate_reports_timeout_empty_and_a_released_handle() -> None:
    now = [0.0]

    def clock() -> float:
        return now[0]

    def sleep(s: float) -> None:
        now[0] += s

    host = Host(
        {
            "cam_generate": lambda a: {"handle": "gen2"},
            "cam_get_status": lambda a: {"completed": False},
            "kit_exec_toolpath_stats": lambda a: _stats(),
        }
    )
    [g] = generate(
        host,
        [(3, "S / op")],
        document=DOC,
        timeout_s=2.0,
        poll_s=1.0,
        clock=clock,
        sleep=sleep,
    )
    assert g.state == "timeout"

    def released(a: dict[str, JSONValue]) -> JSONValue:
        if "handle" in a:
            raise FusionError("unknown_handle", "released")
        return {"completed": True}

    host = Host(
        {
            "cam_generate": lambda a: {"handle": "gen3"},
            "cam_get_status": released,
            "kit_exec_toolpath_stats": lambda a: _stats(time_s=0.0),
        }
    )
    [g] = generate(host, [(3, "S / op")], document=DOC, clock=clock, sleep=sleep)
    assert g.state == "empty" and "not a success" in g.message
    with pytest.raises(InvalidInput):
        generate(host, [], document=DOC)


@pytest.mark.parametrize("code", ["host_timeout", "fusion_unavailable"])
def test_execute_raises_when_the_operation_may_exist(code: str) -> None:
    """A timeout is no refusal: the operation may have been created and must
    be resolved from its markers, not reported as 'nothing left behind'."""
    [(_p, spec), *_] = _translated()

    def lost(args: dict[str, JSONValue]) -> JSONValue:
        raise FusionError(code, "no answer in time")

    with pytest.raises(FusionError) as e:
        execute_operation(
            Host({"kit_exec_operation": lost}),
            2,
            _target(),
            spec,
            tool=TOOL,
            owner=OWNER,
            document=DOC,
        )
    assert e.value.code == code
