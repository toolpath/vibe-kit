"""Two-setup plans through preview and apply: a 3+2 hold makes one Fusion
setup with a tool orientation per tilted member, a later setup continues from
the stock the one before it left, kit notes say why a pass has no operation,
and a workspace applied before the polyline refit reruns without conflicts.

The fixture is plate A's export and plan with a second setup facing +X that
drills plate A's holes again (their features swapped between the two drills,
so no pass key repeats across the setups).
"""

from __future__ import annotations

import io
import json
import uuid
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest
from host_fakes import (
    ADAPTIVE,
    FIXTURES,
    WALL,
    WS,
    ExecHost,
    FakeOp,
    make_preview,
    report,
    workspace_state,
)
from toolpath.generated.models import PlanResponse

from camkit.cam_export import CamExport
from camkit.cam_export import read as read_export
from camkit.cam_export.translate import operations as ops
from camkit.cam_export.translate.holds import Hold
from camkit.engine import Plan, Records, _decode
from camkit.errors import InvalidInput
from camkit.geometry import Frame, Vec3
from camkit.workspace import apply as apply_module
from camkit.workspace import passes as passes_module
from camkit.workspace import preview as preview_module
from camkit.workspace.apply import apply_proposals
from camkit.workspace.checks import MachineLimitFinding
from camkit.workspace.fixes import fix_flagged
from camkit.workspace.reconcile import release_missing
from camkit.workspace.state import WorkspaceState
from camkit.workspace.verify import generate_and_verify, verify

ZIP = FIXTURES / "cam_export" / "plate_a_top.zip"
PLAN = FIXTURES / "cam_export" / "plate_a_top_plan.json"
SIDE_WCS: dict[str, list[float]] = {
    "origin": [25.0, 0.0, -4.0],
    "x_axis": [0.0, 1.0, 0.0],
    "z_axis": [1.0, 0.0, 0.0],
}
THROUGH_TAGS = ["dd36dbf383759577", "3d3c2feb2d3fd8e6"]
BLIND_TAGS = ["3c3886665135981c"]


def two_setup_export(*, drop_tactic: bool = False) -> CamExport:
    """Plate A's export with a second setup facing +X drilling its holes;
    ``drop_tactic`` leaves the second setup's first drill a tactic the kit does not know, which has
    no translation."""
    src = zipfile.ZipFile(ZIP)
    job = json.loads(src.read("job.json"))
    job["setups"].append(
        {"direction": [1.0, 0.0, 0.0], "process": "Milling", "wcs": SIDE_WCS}
    )
    through, blind = job["actions"][5], job["actions"][6]
    extra = [
        {**through, "setup": 1, "features": BLIND_TAGS},
        {**blind, "setup": 1, "features": THROUGH_TAGS},
    ]
    if drop_tactic:
        extra[0] = {**extra[0], "tactic": {"family": "Mystery"}}
    job["actions"] += extra
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name in src.namelist():
            z.writestr(name, json.dumps(job) if name == "job.json" else src.read(name))
    return read_export(out.getvalue())


def two_setup_plan(plan_id: str | None = None) -> Plan:
    raw = json.loads(PLAN.read_text())
    if plan_id is not None:
        raw["planId"] = plan_id
    first = raw["setups"][0]
    through, blind = first["actions"][-2], first["actions"][-1]
    raw["setups"].append(
        {
            "direction": {"x": 1, "y": 0, "z": 0},
            "idx": 1,
            "unmachined": [],
            "actions": [
                {
                    **through,
                    "actionId": str(uuid.UUID(int=1)),
                    "featureTags": BLIND_TAGS,
                    "idx": 7,
                },
                {
                    **blind,
                    "actionId": str(uuid.UUID(int=2)),
                    "featureTags": THROUGH_TAGS,
                    "idx": 8,
                },
            ],
        }
    )
    return _decode.plan(PlanResponse.from_dict(raw), report=report())


@pytest.fixture
def state(tmp_path: Path) -> WorkspaceState:
    return workspace_state(tmp_path)


def preview(
    host: ExecHost, state: WorkspaceState, setup: int = 0, **kw: object
) -> preview_module.Preview:
    return make_preview(
        host,
        state,
        the_plan=two_setup_plan(),
        the_export=cast(CamExport, kw.pop("the_export", None) or two_setup_export()),
        setup=setup,
        **kw,  # type: ignore[arg-type]
    )


HOLD = Hold((0, 1), Vec3(0, 0, 1))


# -------------------------------------------------------------------- holds


def test_a_hold_makes_one_setup_with_a_tool_orientation_per_tilted_member(
    state: WorkspaceState,
) -> None:
    host = ExecHost()
    pv = preview(host, state, holds=[HOLD])
    setup = pv.setup
    assert setup.member_idxs == (0, 1) and setup.hold == 0
    assert setup.name == "CAM Kit setup 0 +Z 3+2 71dc3d2f"
    assert setup.wcs.z_axis == Vec3(0, 0, 1)
    assert [p.setup_idx for p in pv.passes] == [0] * 7 + [1, 1]
    side = [o for o in pv.ready if o.setup_idx == 1]
    assert {o.spec.tool_orientation for o in side} == {
        Frame(Vec3(25, 0, -4), Vec3(0, 1, 0), Vec3(1, 0, 0))
    }
    assert all(o.spec.tool_orientation is None for o in pv.ready if o.setup_idx == 0)
    assert any("3+2 hold 0" in n for n in pv.notes)
    res = apply_proposals(host, state, pv)
    assert res.setup.status == "applied" and len(host.setups) == 1
    assert [o.status for o in res] == ["applied"] * 9
    # Only the tilted member's operations carry the orientation to the host.
    assert sorted(host.orientations) == sorted(o.name for o in side)
    # Each member's operations are recorded under its own plan setup.
    rows = [r for r in state.mutations(workspace_id=WS) if r.key.pass_key]
    assert sorted({r.key.setup_idx for r in rows}) == [0, 1]
    [setup_row] = [r for r in state.mutations(workspace_id=WS) if r.key.is_setup]
    assert setup_row.key.setup_idx == 0
    again = apply_proposals(host, state, preview(host, state, holds=[HOLD]))
    assert [o.status for o in again] == ["already_applied"] * 9
    assert len(host.ops) == 9


def test_a_hold_reapplied_in_another_direction_conflicts(
    state: WorkspaceState,
) -> None:
    # Review r1: only the members were compared, so a hold turned to +X reused
    # the +Z setup and built its newly unoriented member's operations in it.
    host = ExecHost()
    apply_proposals(host, state, preview(host, state, holds=[HOLD]))
    turned = Hold((0, 1), Vec3(1, 0, 0))
    res = apply_proposals(host, state, preview(host, state, setup=1, holds=[turned]))
    assert res.setup.status == "conflict" and res.setup.code == "hold_changed"
    assert "wcs.z_axis" in res.setup.delta
    assert {o.code for o in res} == {"hold_changed"}
    assert len(host.setups) == 1 and len(host.ops) == 9


def test_a_setup_whose_proposal_changed_since_it_was_applied_conflicts(
    state: WorkspaceState,
) -> None:
    host = ExecHost()
    apply_proposals(host, state, preview(host, state))
    shop = Frame(Vec3(1, 2, 3), Vec3(1, 0, 0), Vec3(0, 0, 1))
    pv = preview(host, state, frame=shop)
    assert pv.setup.reframed
    res = apply_proposals(host, state, pv)
    assert res.setup.status == "conflict" and res.setup.code == "setup_changed"
    assert "wcs.origin_mm" in res.setup.delta
    assert len(host.setups) == 1 and len(host.ops) == 7


def test_a_held_members_unjoined_pass_is_capped_under_its_own_setup(
    state: WorkspaceState,
) -> None:
    # Review r1: the finding's action took the hold's key setup (0), not the
    # member's own setup, when the plan join missed the pass.
    host = ExecHost()
    the_plan = two_setup_plan()
    side = the_plan.setups.at(1)
    the_plan = replace(
        the_plan,
        setups=Records(
            [
                the_plan.setups.at(0),
                replace(
                    side, actions=Records([], key=lambda a: a.action_id, label="action")
                ),
            ],
            key=lambda s: s.idx,
            label="setup",
        ),
    )
    pv = make_preview(
        host,
        state,
        the_plan=the_plan,
        the_export=two_setup_export(),
        holds=[HOLD],
        max_rpm=100,
    )
    member = [
        f.setup_idx
        for p in pv.passes
        if p.setup_idx == 1
        for f in p.findings
        if isinstance(f, MachineLimitFinding)
    ]
    assert member and set(member) == {1}


def test_any_member_previews_the_whole_hold(state: WorkspaceState) -> None:
    host = ExecHost()
    by_second = preview(host, state, setup=1, holds=[HOLD])
    assert by_second.setup.member_idxs == (0, 1)
    assert len(by_second.passes) == 9


def test_a_setup_applied_without_the_hold_conflicts_with_it(
    state: WorkspaceState,
) -> None:
    host = ExecHost()
    apply_proposals(host, state, preview(host, state))
    res = apply_proposals(host, state, preview(host, state, holds=[HOLD]))
    assert res.setup.status == "conflict" and res.setup.code == "hold_changed"
    assert res.setup.delta["applied_as"] == [0]
    assert len(host.setups) == 1 and len(host.ops) == 7


def test_a_pass_key_repeated_across_held_setups_is_refused(
    state: WorkspaceState, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = ExecHost()
    monkeypatch.setattr(passes_module, "signature", lambda *a: "same")
    with pytest.raises(InvalidInput) as e:
        preview(host, state, holds=[HOLD])
    assert e.value.code == "hold_pass_clash"


# ---------------------------------------------------------- continued stock


def test_a_later_setup_continues_from_the_stock_the_first_left(
    state: WorkspaceState,
) -> None:
    host = ExecHost()
    first = preview(host, state)
    assert first.setup.stock == "box"
    second = preview(host, state, setup=1)
    assert (second.setup.stock, second.setup.previous_setup_idx) == ("continue", 0)
    assert "continued from setup 0" in second.setup.line()
    # Applying the second alone is blocked: it would cut air the first
    # removes. (Its passes wait for the first's on the same features too.)
    ops = [o for p in second.passes for o in p.operations]
    alone = apply_proposals(host, state, ops)
    assert alone.setup.code == "previous_setup_missing"
    assert {o.code for o in alone} == {"previous_setup_missing"}
    assert not host.setups
    apply_proposals(host, state, first)
    res = apply_proposals(host, state, preview(host, state, setup=1))
    assert res.setup.status == "applied"
    made = host.setups[int(res.setup.native_id or 0)]
    assert made.stock_mode == "previoussetup"
    assert [o.status for o in res] == ["applied"] * 2
    rerun = apply_proposals(host, state, preview(host, state, setup=1))
    assert rerun.setup.status == "already_applied"


def _two_setups_applied(host: ExecHost, state: WorkspaceState) -> tuple[int, int]:
    first = apply_proposals(host, state, preview(host, state))
    second = apply_proposals(host, state, preview(host, state, setup=1))
    assert second.setup.status == "applied"
    return int(first.setup.native_id or 0), int(second.setup.native_id or 0)


def _delete_setup(host: ExecHost, setup_id: int) -> None:
    """The user deletes a setup and its operations in Fusion."""
    del host.setups[setup_id]
    for op_id in [k for k, o in host.ops.items() if o.setup_id == setup_id]:
        del host.ops[op_id]


def test_a_continued_setup_whose_previous_setup_is_gone_reports_the_broken_chain(
    state: WorkspaceState,
) -> None:
    # Review r1: the chain was checked only when the setup was created, so a
    # re-apply said already_applied while Fusion continued from nothing.
    host = ExecHost()
    first, _ = _two_setups_applied(host, state)
    _delete_setup(host, first)
    res = apply_proposals(host, state, preview(host, state, setup=1))
    assert res.setup.status == "conflict" and res.setup.code == "stock_chain_broken"
    assert res.setup.delta["previous_setup"] == [first, None]
    assert {o.code for o in res} == {"setup_conflict"}


def test_a_continued_setup_set_back_to_box_stock_reports_the_broken_chain(
    state: WorkspaceState,
) -> None:
    host = ExecHost()
    _, second = _two_setups_applied(host, state)
    host.setups[second].stock_mode = "fixedbox"
    res = apply_proposals(host, state, preview(host, state, setup=1))
    assert res.setup.code == "stock_chain_broken"
    assert "stock.job_stockMode" in res.setup.delta


def test_an_earlier_setup_is_not_recreated_after_a_later_one(
    state: WorkspaceState,
) -> None:
    """Recreated, setup 0 would land after setup 1 in the CAM tree: its
    roughing would run after the setup that continues from it."""
    host = ExecHost()
    first, _ = _two_setups_applied(host, state)
    _delete_setup(host, first)
    released = release_missing(
        host, state, workspace_id=WS, document=host.context().handle
    )
    assert any(k.is_setup and k.setup_idx == 0 for k in released)
    res = apply_proposals(host, state, preview(host, state))
    assert res.setup.status == "conflict" and res.setup.code == "later_setup_exists"
    assert len(host.setups) == 1


def test_a_continued_setup_must_follow_its_previous_one_in_the_tree(
    state: WorkspaceState,
) -> None:
    host = ExecHost()
    apply_proposals(host, state, preview(host, state))
    # Another setup lands after the first: Fusion would continue from it.
    other = apply_proposals(
        host,
        state,
        make_preview(
            host,
            state,
            the_plan=two_setup_plan("9b1d6c1e-0000-4000-8000-000000000002"),
            the_export=two_setup_export(),
        ),
        on_existing="additional_setup",
    )
    assert other.setup.status == "applied"
    res = apply_proposals(host, state, preview(host, state, setup=1))
    assert res.setup.status == "failed"
    assert res.setup.code == "previous_setup_not_last"


def three_setup_export() -> CamExport:
    """The two-setup export with a third setup, +Z like the first, holding the
    first setup's adaptive again (the stock-continuation check's case)."""
    src = zipfile.ZipFile(ZIP)
    job = json.loads(src.read("job.json"))
    first_wcs = job["setups"][0]["wcs"]
    job["setups"].append(
        {"direction": [1.0, 0.0, 0.0], "process": "Milling", "wcs": SIDE_WCS}
    )
    job["setups"].append(
        {"direction": [0.0, 0.0, 1.0], "process": "Milling", "wcs": first_wcs}
    )
    through, blind, adaptive = job["actions"][5], job["actions"][6], job["actions"][1]
    job["actions"] += [
        {**through, "setup": 1, "features": BLIND_TAGS},
        {**blind, "setup": 1, "features": THROUGH_TAGS},
        {**adaptive, "setup": 2},
    ]
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name in src.namelist():
            z.writestr(name, json.dumps(job) if name == "job.json" else src.read(name))
    return read_export(out.getvalue())


def three_setup_plan() -> Plan:
    raw = json.loads(PLAN.read_text())
    first = raw["setups"][0]
    adaptive = first["actions"][1]
    raw["setups"].append(
        {
            "direction": {"x": 1, "y": 0, "z": 0},
            "idx": 1,
            "unmachined": [],
            "actions": [
                {
                    **first["actions"][-2],
                    "actionId": str(uuid.UUID(int=1)),
                    "featureTags": BLIND_TAGS,
                    "idx": 7,
                },
                {
                    **first["actions"][-1],
                    "actionId": str(uuid.UUID(int=2)),
                    "featureTags": THROUGH_TAGS,
                    "idx": 8,
                },
            ],
        }
    )
    raw["setups"].append(
        {
            "direction": {"x": 0, "y": 0, "z": 1},
            "idx": 2,
            "unmachined": [],
            "actions": [{**adaptive, "actionId": str(uuid.UUID(int=3)), "idx": 9}],
        }
    )
    return _decode.plan(PlanResponse.from_dict(raw), report=report())


def test_an_empty_rough_on_continued_stock_is_flagged_as_likely_cleared(
    state: WorkspaceState,
) -> None:
    """Review r1 / stock-continuation-check: Fusion's continued stock left
    nothing for the repeated adaptive. Likely cleared, not a failure; Toolpath's
    own cut is shown beside it, and no fix is tried."""
    host = ExecHost()
    the_plan, the_export = three_setup_plan(), three_setup_export()

    def pv(setup: int) -> preview_module.Preview:
        return make_preview(
            host, state, the_plan=the_plan, the_export=the_export, setup=setup
        )

    for setup in (0, 1):
        assert apply_proposals(host, state, pv(setup)).setup.status == "applied"
    third = pv(2)
    assert third.setup.stock == "continue"
    [rough] = [o for o in third.ready if o.kind == "adaptive"]
    assert rough.toolpath_cut_mm is not None and rough.toolpath_cut_mm > 100
    res = apply_proposals(host, state, third)
    host.flags[rough.spec.name] = lambda op: (False, None)
    report = generate_and_verify(host, state, res, poll_s=0)
    [r] = list(report)
    assert r.state == "empty" and r.stock_cleared and not r.ok
    assert "most likely cleared by an earlier setup" in r.message
    assert "stock disagree" in r.message
    assert r.toolpath_cut_mm == rough.toolpath_cut_mm
    assert not report.ok and report.failures == ()
    fixed = fix_flagged(host, state, report, third, poll_s=0)
    [row] = list(fixed)
    assert row.outcome == "skipped" and "check_motion.py" in row.detail


def test_an_empty_rough_on_box_stock_stays_a_failure(state: WorkspaceState) -> None:
    host = ExecHost()
    pv = preview(host, state)
    res = apply_proposals(host, state, pv)
    host.flags["2 AdaptiveRough"] = lambda op: (False, None)
    report = generate_and_verify(host, state, res, poll_s=0)
    [r] = [g for g in report if g.state == "empty"]
    assert not r.stock_cleared and r.message == "empty path: not a success"
    assert r in report.failures


# ----------------------------------------------------------------- notes


def test_a_pass_with_no_operation_gets_a_kit_note_replaced_on_reapply(
    state: WorkspaceState,
) -> None:
    host = ExecHost()
    apply_proposals(host, state, preview(host, state))
    traced = two_setup_export(drop_tactic=True)
    pv = preview(host, state, setup=1, the_export=traced)
    [unsupported] = [p for p in pv.passes if p.status == "unsupported"]
    res = apply_proposals(host, state, pv)
    [note] = host.notes.values()
    assert note.text.endswith(
        "has no Fusion operation: no translation of a Mystery tactic"
    )
    assert note.attributes["logical_id"].endswith(
        f"/setup/1/{unsupported.signature}#note"
    )
    assert any("kit notes in the setup: 1 created" in n for n in res.setup.notes)
    # The same notes again: kept, nothing made twice.
    again = apply_proposals(
        host, state, preview(host, state, setup=1, the_export=traced)
    )
    assert len(host.notes) == 1
    assert any("1 kept" in n for n in again.setup.notes)
    assert not verify(host, state, WS).copies


def test_a_refused_operation_gets_a_note_until_it_applies(
    state: WorkspaceState,
) -> None:
    host = ExecHost()
    pv = preview(host, state)
    wall = pv.pass_(WALL).operations[0]
    host.refusals[wall.name] = "parameter_refused"
    apply_proposals(host, state, pv)
    [note] = host.notes.values()
    assert note.text.startswith(f"{wall.spec.name} was not made in Fusion: ")
    assert "parameter_refused" in note.text
    assert note.attributes["logical_id"].endswith(f"{wall.pass_key}#note")
    checked = verify(host, state, WS)
    assert not checked.copies and any("kit note" in n for n in checked.notes)
    del host.refusals[wall.name]
    apply_proposals(host, state, preview(host, state))
    assert not host.notes


def _wall_notes(host: ExecHost) -> list[str]:
    return [
        n.text
        for n in host.notes.values()
        if n.attributes["logical_id"].endswith(f"/{WALL}#1#note")
    ]


def test_an_untested_pass_gets_a_note_until_it_is_allowed(
    state: WorkspaceState, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Review r6: a pass kept out before apply left nothing in the CAM tree.
    monkeypatch.setattr(
        preview_module, "TESTED_KINDS", passes_module.TESTED_KINDS - {"wall"}
    )
    host = ExecHost()
    apply_proposals(host, state, preview(host, state))
    [text] = _wall_notes(host)
    assert text.startswith("5 FinishWall") and "was not made in Fusion" in text
    assert "untested_strategy" in text
    assert not [o for o in host.ops.values() if o.name.startswith("5 FinishWall")]
    apply_proposals(host, state, preview(host, state), allow_untested=("wall",))
    assert not _wall_notes(host)
    host.op_named("5 FinishWall")


def test_a_pass_blocked_by_a_missing_tool_keeps_its_note_on_a_partial_apply(
    state: WorkspaceState,
) -> None:
    host = ExecHost()
    pv = preview(host, state, presets={"wallFinish": ("No such preset",)})
    assert pv.pass_(WALL).code == "missing_tool"
    apply_proposals(host, state, pv)
    [text] = _wall_notes(host)
    assert "was not made in Fusion: missing_tool: " in text
    # A subset again, as the fix round applies: the note stays.
    floor = [o for o in pv.ready if o.kind == "floor"]
    apply_proposals(host, state, floor)
    assert len(_wall_notes(host)) == 1


def _tree_names(host: ExecHost, setup_id: int) -> list[str]:
    notes = {n.operation_id: n.name for n in host.notes.values()}
    return [
        host.ops[i].name if i in host.ops else notes[i]
        for i in host.tree_order(setup_id)
    ]


def test_a_pass_applied_on_a_later_run_takes_its_plan_position(
    state: WorkspaceState,
) -> None:
    """Live finding (Lego No Islands): a wall refused on the first run and
    applied on the next landed after the setup's floor and drills, at the end
    of the setup. It goes before the next pass of the plan; the user's own
    operation stays where it is."""
    host = ExecHost()
    pv = preview(host, state)
    planned = [o.name for o in pv.ready]
    wall = pv.pass_(WALL).operations[0]
    host.refusals[wall.name] = "parameter_refused"
    first = apply_proposals(host, state, pv)
    sid = int(first.setup.native_id or 0)
    floor = planned.index(wall.name) - 1
    host.ops[99] = FakeOp(99, "My chamfer", "chamfer2d", sid, 4, "", None)
    host.setups[sid].children.insert(floor + 1, 99)
    del host.refusals[wall.name]
    again = apply_proposals(host, state, preview(host, state))
    assert again[wall.pass_key].status == "applied"
    assert _tree_names(host, sid) == [
        *planned[: floor + 1],
        "My chamfer",
        *planned[floor + 1 :],
    ]
    assert not any("out of plan order" in n for n in again.setup.notes)


def test_kit_operations_out_of_plan_order_are_reported_not_moved(
    state: WorkspaceState,
) -> None:
    host = ExecHost()
    pv = preview(host, state)
    planned = [o.name for o in pv.ready]
    sid = int(apply_proposals(host, state, pv).setup.native_id or 0)
    children = host.setups[sid].children
    children[3], children[4] = children[4], children[3]
    moved = _tree_names(host, sid)
    again = apply_proposals(host, state, preview(host, state))
    [drift] = [n for n in again.setup.notes if "out of plan order" in n]
    assert f"'{planned[4]}' comes before '{planned[3]}'" in drift
    assert _tree_names(host, sid) == moved


def test_a_refused_note_is_reported_and_the_apply_goes_on(
    state: WorkspaceState,
) -> None:
    host = ExecHost()
    pv = preview(host, state)
    wall = pv.pass_(WALL).operations[0]
    host.refusals[wall.name] = "parameter_refused"

    def refuse(_args: object) -> None:
        raise InvalidInput("invalid_input", "notes[0].logical_id is too long")

    host.on("kit_exec_notes", refuse)
    res = apply_proposals(host, state, pv)
    assert not host.notes
    assert any("notes not written (invalid_input)" in n for n in res.setup.notes)
    assert any(o.status == "applied" for o in res.outcomes)


# ------------------------------------------------------------ the refit


def test_operations_applied_before_the_refit_rerun_without_conflicts(
    state: WorkspaceState, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mapping 2 drew polylines as given. Its operations keep their drawings:
    the selection digest changes with the refit, which is no proposal
    change."""
    host = ExecHost()
    real = ops.translate_pass
    monkeypatch.setattr(
        passes_module,
        "translate_pass",
        lambda p, wcs, refit_curves=True: real(p, wcs, refit_curves=False),
    )
    monkeypatch.setattr(preview_module, "MAPPING_VERSION", 2)
    first = apply_proposals(host, state, make_preview(host, state))
    assert [o.status for o in first] == ["applied"] * 7
    old = [o.proposal.to_json()["selection_sha256"] for o in first if o.proposal]
    monkeypatch.undo()
    pv = make_preview(host, state)
    new = [o.to_json()["selection_sha256"] for o in pv.ready]
    assert old != new  # the adaptive's and floor's boundaries are refitted
    res = apply_proposals(host, state, pv)
    assert [o.status for o in res] == ["already_applied"] * 7
    assert len(host.ops) == 7
    assert any("mapping rules 2 are now 3" in b.line() for b in pv.invalidated)
    # A selection that really changed still conflicts.
    assert apply_module._structural(
        {"selection_sha256": "a", "mapping_version": 2},
        {"selection_sha256": "b", "mapping_version": 3},
        "c",
    ) == ["selection_sha256"]


def test_an_edit_written_back_to_the_export_value_is_written(
    state: WorkspaceState,
) -> None:
    """A fix, then its revert: the revert compares with the values last
    written, not the first proposal's, so it writes."""
    host = ExecHost()
    apply_proposals(host, state, make_preview(host, state))
    op = host.op_named("2 AdaptiveRough")
    before = op.params["tolerance"]["expression"]
    edited = make_preview(host, state).edit(ADAPTIVE, tolerance="0.05 mm")
    done = apply_proposals(host, state, edited)
    assert done[ADAPTIVE].code == "updated"
    assert op.params["tolerance"]["expression"] == "0.05 mm"
    back = apply_proposals(host, state, make_preview(host, state))
    assert back[ADAPTIVE].code == "updated", back[ADAPTIVE].line()
    assert op.params["tolerance"]["expression"] == before


def test_a_holds_shop_frame_note_names_the_members_it_does_not_reframe(
    state: WorkspaceState,
) -> None:
    # Review r1: every hold with a shop frame said the frame was not along
    # "this setup's tool axis", even with its members reframed.
    host = ExecHost()
    shop = Frame(Vec3(1, 2, 3), Vec3(1, 0, 0), Vec3(0, 0, 1))
    pv = preview(host, state, holds=[HOLD], frame=shop)
    assert not any("this setup's tool axis" in n for n in pv.notes)
    assert any("tool axis of setups [1]" in n for n in pv.notes)


def test_an_applied_hold_listed_with_others_in_another_order_is_the_same_setup(
    state: WorkspaceState,
) -> None:
    # Review r2: the recorded hold index made a reordered --hold list a
    # setup_changed conflict on an identical setup.
    host = ExecHost()
    the_plan, the_export = three_setup_plan(), three_setup_export()

    def pv(holds: list[Hold]) -> preview_module.Preview:
        return make_preview(
            host, state, the_plan=the_plan, the_export=the_export, holds=holds
        )

    first = apply_proposals(host, state, pv([Hold((0, 1), Vec3(0, 0, 1))]))
    assert first.setup.status == "applied"
    again = apply_proposals(host, state, pv([Hold((2,)), Hold((0, 1), Vec3(0, 0, 1))]))
    assert again.setup.code != "setup_changed", again.setup.delta
    assert again.setup.status in ("already_applied", "applied")


def test_an_earlier_setup_is_not_recreated_after_any_later_one(
    state: WorkspaceState,
) -> None:
    # Review r2: only the direct successor was checked, so setup 0 was made
    # after setup 2 once setups 0 and 1 were deleted.
    host = ExecHost()
    the_plan, the_export = three_setup_plan(), three_setup_export()

    def pv(setup: int) -> preview_module.Preview:
        return make_preview(
            host, state, the_plan=the_plan, the_export=the_export, setup=setup
        )

    ids = [
        int(apply_proposals(host, state, pv(i)).setup.native_id or 0) for i in range(3)
    ]
    for setup_id in ids[:2]:
        _delete_setup(host, setup_id)
    release_missing(host, state, workspace_id=WS, document=host.context().handle)
    res = apply_proposals(host, state, pv(0))
    assert res.setup.status == "conflict" and res.setup.code == "later_setup_exists"
    assert res.setup.delta == {"later_setup_idx": 2}
    assert list(host.setups) == [ids[2]]


def test_a_setup_renamed_in_fusion_is_reported_before_anything_runs(
    state: WorkspaceState,
) -> None:
    # Review r2: apply said already_applied, then generation and every edit
    # failed to find "<setup name> / <operation>".
    host = ExecHost()
    first = apply_proposals(host, state, preview(host, state))
    setup_id = int(first.setup.native_id or 0)
    host.setups[setup_id].name = "Op 10 top"
    again = apply_proposals(host, state, preview(host, state))
    assert again.setup.status == "conflict" and again.setup.code == "setup_renamed"
    assert again.setup.delta["name"][1] == "Op 10 top"  # type: ignore[index]
    assert {o.code for o in again} == {"setup_conflict"}


def test_apply_adds_the_plans_library_tools_to_a_design_with_none(
    state: WorkspaceState,
) -> None:
    # Review r2 (docs 2): a part opened from STEP has no Manufacture data and
    # no tools, so every pass was blocked missing_tool and nothing said how
    # to add them.
    host = ExecHost(library=b'{"data": []}')
    host.cam = False
    pv = preview(host, state)
    assert not pv.cam_product and pv.tools_to_add
    assert all(o.tool.pending for o in pv.ready)
    assert "tools to add to the document library" in pv.summary()
    assert "no Manufacture data yet" in pv.summary()
    assert host.count("kit_tool_library_import") == 0  # a preview writes nothing
    res = apply_proposals(host, state, pv)
    assert host.cam and host.count("kit_tool_library_import") == 1
    assert res.setup.status == "applied"
    assert {o.status for o in res} == {"applied"}
    added = {t["guid"] for t in json.loads(host.library)["data"]}
    assert added == {e.get("guid") for e in pv.tools_to_add}
    # Everything is there now: nothing to add, and apply again adds nothing.
    again = preview(host, state)
    assert not again.tools_to_add and not any(o.tool.pending for o in again.ready)
    apply_proposals(host, state, again)
    assert host.count("kit_tool_library_import") == 1
