"""Known fixes for what Fusion flags, one round, through the authorized edit
path: chosen by message and strategy, never on an undercut, written back
where the message stays, every change reported with its old and new value."""

from __future__ import annotations

from pathlib import Path

import pytest
from host_fakes import (
    WALL,
    ExecHost,
    FakeOp,
    _reading,
    make_preview,
    workspace_state,
)

from camkit._json import JSONValue
from camkit.cam_export.translate import OperationSpec, PassSpec
from camkit.cam_export.translate import operations as ops
from camkit.geometry import Frame
from camkit.workspace import apply as apply_module
from camkit.workspace import fixes
from camkit.workspace import passes as passes_module
from camkit.workspace import preview as preview_module
from camkit.workspace.apply import apply_proposals
from camkit.workspace.fixes import fix_flagged, known_fix
from camkit.workspace.state import WorkspaceState
from camkit.workspace.verify import GenerationReport, generate_and_verify

COLLISION = (
    "A contour was not machined because the given lead parameters would cause "
    "a collision."
)
EMPTY = (
    "Toolpath is empty. Try checking the rest machining, collision avoidance, or "
    "machining boundaries and height settings."
)
LEADS: dict[str, JSONValue] = {
    "entry_distance": "1 mm",
    "entry_radius": "1.5 mm",
    "entry_verticalRadius": "1 mm",
    "exit_sameAsEntry": True,
}


@pytest.fixture
def state(tmp_path: Path) -> WorkspaceState:
    return workspace_state(tmp_path)


def test_the_fix_is_chosen_by_message_and_strategy() -> None:
    short = known_fix("contour2d", COLLISION, empty=True)
    assert short is not None and short.name == "short_leads"
    assert dict(short.writes) == {
        "entry_distance": "0 mm",
        "entry_radius": "0.1 mm",
        "entry_verticalRadius": "0 mm",
        "exit_sameAsEntry": True,
    }
    # An empty 2D contour with no message takes it too; an empty rough not.
    empty = known_fix("contour2d", "", empty=True)
    assert empty is not None and empty.name == "short_leads"
    assert known_fix("adaptive", "", empty=True) is None
    dropped = known_fix("contour2d", "Lead-out dropped", empty=False)
    assert dropped is not None and dict(dropped.writes) == {
        "exit_sameAsEntry": False,
        "doLeadOut": False,
    }
    overlap = known_fix(
        "scallop", "Boundary Overlap is not allowed to use with shaft/holder", False
    )
    assert overlap is not None and dict(overlap.writes) == {"boundaryOverlap": "0 mm"}
    assert known_fix("contour2d", "Some contours were not machined", True) is None
    assert known_fix("scallop", COLLISION, True) is None
    # Review r1: Fusion explains an empty path; the empty contour still takes it.
    generic = known_fix("contour2d", EMPTY, empty=True)
    assert generic is not None and generic.name == "short_leads"
    assert known_fix("adaptive", EMPTY, empty=True) is None


def _applied(
    host: ExecHost, state: WorkspaceState, allow_untested: tuple[str, ...] = ()
) -> GenerationReport:
    pv = make_preview(host, state)
    res = apply_proposals(host, state, pv, allow_untested=allow_untested)
    for name, value in LEADS.items():
        host.op_named("5 FinishWall").params[name] = _reading(value)
    return generate_and_verify(host, state, res, poll_s=0)


def _leads_clear(op: FakeOp) -> tuple[bool, str | None]:
    short = op.params.get("entry_radius", {}).get("expression") == "0.1 mm"
    return (True, None) if short else (False, COLLISION)


def test_short_leads_clear_a_lead_collision_and_are_reported(
    state: WorkspaceState,
) -> None:
    host = ExecHost()
    host.flags["5 FinishWall"] = _leads_clear
    report = _applied(host, state)
    [wall] = [r for r in report if r.pass_key.startswith(WALL)]
    assert wall.state == "empty" and wall.warning == COLLISION
    out = fix_flagged(host, state, report, make_preview(host, state), poll_s=0)
    [row] = [r for r in out if r.pass_key.startswith(WALL)]
    assert row.outcome == "cleared" and row.fix == "short_leads"
    assert {(c.name, c.old, c.new) for c in row.changes} == {
        ("entry_distance", "1 mm", "0 mm"),
        ("entry_radius", "1.5 mm", "0.1 mm"),
        ("entry_verticalRadius", "1 mm", "0 mm"),
        ("exit_sameAsEntry", "true", "true"),
    }
    op = host.op_named("5 FinishWall")
    assert op.params["entry_radius"]["expression"] == "0.1 mm"
    assert out.generation is not None and out.generation.ok
    assert "not simulated: short leads" in out.summary()
    # One generation round for the fixed operation only.
    assert [g.pass_key for g in out.generation] == [row.pass_key]
    # The kit's own edit: no manual edit on the next apply.
    again = apply_proposals(host, state, make_preview(host, state))
    assert {o.code for o in again} == {"already_applied"}


def test_a_message_that_stays_gets_the_old_values_back(state: WorkspaceState) -> None:
    host = ExecHost()
    host.flags["5 FinishWall"] = lambda op: (False, COLLISION)
    report = _applied(host, state)
    out = fix_flagged(host, state, report, make_preview(host, state), poll_s=0)
    [row] = [r for r in out if r.pass_key.startswith(WALL)]
    assert row.outcome == "reverted"
    op = host.op_named("5 FinishWall")
    assert {n: op.params[n]["expression"] for n in LEADS} == {
        "entry_distance": "1 mm",
        "entry_radius": "1.5 mm",
        "entry_verticalRadius": "1 mm",
        "exit_sameAsEntry": "true",
    }


def test_a_message_with_no_known_fix_is_reported_not_changed(
    state: WorkspaceState,
) -> None:
    host = ExecHost()
    host.flags["5 FinishWall"] = lambda op: (False, "Some contours were not machined")
    report = _applied(host, state)
    out = fix_flagged(host, state, report, make_preview(host, state), poll_s=0)
    rows = {r.outcome for r in out}
    # The adaptive's top-height warning has none either.
    assert rows == {"not_fixed"} and len(out) == 2
    assert out.generation is None and host.count("cam_edit_operation") == 0


def test_an_undercut_never_takes_a_lead_fix(
    state: WorkspaceState, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Plate A has no undercut: treat its wall as one.
    monkeypatch.setattr(fixes, "NEVER_FIXED_KINDS", frozenset({"wall"}))
    host = ExecHost()
    host.flags["5 FinishWall"] = _leads_clear
    report = _applied(host, state)
    out = fix_flagged(host, state, report, make_preview(host, state), poll_s=0)
    [row] = [r for r in out if r.pass_key.startswith(WALL)]
    assert row.outcome == "skipped" and "run-on" in row.detail
    assert host.count("cam_edit_operation") == 0


def test_an_untested_kind_takes_its_fix(
    state: WorkspaceState, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Review r1: the fix's apply passed no allow_untested, so every untested
    # kind (scallop, chamfer, helix...) was blocked and reported failed with
    # changes that were never written.
    monkeypatch.setattr(preview_module, "TESTED_KINDS", frozenset({"adaptive"}))
    host = ExecHost()
    host.flags["5 FinishWall"] = _leads_clear
    report = _applied(host, state, allow_untested=("wall", "facing", "floor", "drill"))
    out = fix_flagged(host, state, report, make_preview(host, state), poll_s=0)
    [row] = [r for r in out if r.pass_key.startswith(WALL)]
    assert row.outcome == "cleared", row.line()


def test_a_fix_that_does_not_apply_lists_no_changes(
    state: WorkspaceState, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = ExecHost()
    host.flags["5 FinishWall"] = _leads_clear
    report = _applied(host, state)
    host.op_named("5 FinishWall").params["entry_radius"] = _reading("9 mm")
    host.refusals["5 FinishWall"] = "parameter_refused"
    monkeypatch.setattr(
        fixes,
        "apply_proposals",
        lambda *a, **k: apply_module.ApplyResult(
            a[2][0].context, apply_module._outcome(None, "blocked", "x", "x"), []
        ),
    )
    out = fix_flagged(host, state, report, make_preview(host, state), poll_s=0)
    [row] = [r for r in out if r.pass_key.startswith(WALL)]
    assert row.outcome == "failed" and row.changes == ()


def test_a_message_that_stays_with_no_old_values_says_so(
    state: WorkspaceState,
) -> None:
    """The operation had none of the fix's parameters: there is nothing to
    write back, which is not a failed write."""
    host = ExecHost()
    host.flags["5 FinishWall"] = lambda op: (False, COLLISION)
    res = apply_proposals(host, state, make_preview(host, state))
    op = host.op_named("5 FinishWall")
    for name in LEADS:
        op.params.pop(name, None)
    report = generate_and_verify(host, state, res, poll_s=0)
    edits = host.count("cam_edit_operation")
    out = fix_flagged(host, state, report, make_preview(host, state), poll_s=0)
    [row] = [r for r in out if r.pass_key.startswith(WALL)]
    assert row.outcome == "reverted" and "no old values" in row.detail, row.line()
    assert host.count("cam_edit_operation") == edits + 1  # the fix, no write-back


def test_every_operation_of_a_fixed_pass_is_reported(
    state: WorkspaceState, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Review r1: an edit is per pass, so an unflagged sibling took the fix too
    # with no row and no old or new values.
    real = ops.translate_pass

    def doubled(
        p: PassSpec, wcs: Frame, refit_curves: bool = True
    ) -> tuple[OperationSpec, ...]:
        specs = real(p, wcs, refit_curves=refit_curves)
        if specs and specs[0].strategy == "contour2d":
            return (*specs, passes_module.renamed(specs[0], "5b FinishWall"))
        return specs

    monkeypatch.setattr(passes_module, "translate_pass", doubled)
    host = ExecHost()
    host.flags["5 FinishWall"] = _leads_clear
    report = _applied(host, state)
    out = fix_flagged(host, state, report, make_preview(host, state), poll_s=0)
    rows = {r.name: r for r in out if r.pass_key.startswith(WALL)}
    flagged = next(r for n, r in rows.items() if n.startswith("5 FinishWall"))
    sibling = next(r for n, r in rows.items() if n.startswith("5b FinishWall"))
    assert flagged.outcome == "cleared"
    assert sibling.outcome == "also_changed" and sibling.fix == "short_leads"
    assert {c.name for c in sibling.changes} == {n for n, _ in LEADS.items()}


def _doubled_wall(monkeypatch: pytest.MonkeyPatch) -> None:
    """The wall pass as two contour operations (an open wall in height bands)."""
    real = ops.translate_pass

    def doubled(
        p: PassSpec, wcs: Frame, refit_curves: bool = True
    ) -> tuple[OperationSpec, ...]:
        specs = real(p, wcs, refit_curves=refit_curves)
        if specs and specs[0].strategy == "contour2d":
            return (*specs, passes_module.renamed(specs[0], "5b FinishWall"))
        return specs

    monkeypatch.setattr(passes_module, "translate_pass", doubled)


def test_a_fix_that_clears_one_operation_of_a_pass_is_kept(
    state: WorkspaceState, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Review r2: one operation cleared, the other stayed flagged, so the pass
    # was reverted and the cleared one got its colliding leads back while its
    # row still said cleared.
    _doubled_wall(monkeypatch)
    host = ExecHost()
    host.flags["5 FinishWall"] = _leads_clear
    host.flags["5b FinishWall"] = lambda op: (False, COLLISION)
    pv = make_preview(host, state)
    res = apply_proposals(host, state, pv)
    for name in ("5 FinishWall", "5b FinishWall"):
        for p, value in LEADS.items():
            host.op_named(name).params[p] = _reading(value)
    report = generate_and_verify(host, state, res, poll_s=0)
    out = fix_flagged(host, state, report, make_preview(host, state), poll_s=0)
    rows = {r.name: r for r in out if r.pass_key.startswith(WALL)}
    cleared = next(r for n, r in rows.items() if n.startswith("5 FinishWall"))
    stayed = next(r for n, r in rows.items() if n.startswith("5b FinishWall"))
    assert cleared.outcome == "cleared"
    assert host.op_named("5 FinishWall").params["entry_radius"]["expression"] == (
        "0.1 mm"
    )
    assert stayed.outcome == "not_fixed" and "kept" in stayed.detail
    assert stayed.changes  # it holds the fix too


def test_a_reverted_pass_is_generated_again(state: WorkspaceState) -> None:
    host = ExecHost()
    host.flags["5 FinishWall"] = lambda op: (False, COLLISION)
    report = _applied(host, state)
    out = fix_flagged(host, state, report, make_preview(host, state), poll_s=0)
    [row] = [r for r in out if r.pass_key.startswith(WALL)]
    assert row.outcome == "reverted" and "generated again" in row.detail
    assert out.regenerated is not None
    assert [g.pass_key for g in out.regenerated] == [row.pass_key]


def test_a_fix_still_generating_at_the_deadline_is_kept_and_not_judged(
    state: WorkspaceState,
) -> None:
    # Review r6: a timeout read as "the message stayed", so the old values
    # were written back while Fusion was still generating.
    host = ExecHost()
    host.flags["5 FinishWall"] = lambda op: (False, COLLISION)
    report = _applied(host, state)
    host.slow.add("5 FinishWall")
    edits, launches = host.count("cam_edit_operation"), host.count("cam_generate")
    ticks = iter(range(100))
    out = fix_flagged(
        host,
        state,
        report,
        make_preview(host, state),
        timeout_s=5,
        poll_s=1,
        clock=lambda: float(next(ticks)),
        sleep=lambda s: None,
    )
    [row] = [r for r in out if r.pass_key.startswith(WALL)]
    assert row.outcome == "undecided" and "still generating after 5 s" in row.detail
    assert row.changes
    op = host.op_named("5 FinishWall")
    assert op.params["entry_radius"]["expression"] == "0.1 mm"
    assert host.count("cam_edit_operation") == edits + 1  # the fix, no write-back
    assert host.count("cam_generate") == launches + 1
    assert out.regenerated is None
    assert "undecided=1" in out.summary()


def test_a_fix_in_a_design_given_its_tools_does_not_add_them_again(
    state: WorkspaceState,
) -> None:
    # Review r6: the fix re-applied a preview whose tools were still pending,
    # so it imported them again and the host refused it as a conflict.
    host = ExecHost(library=b'{"data": []}')
    host.cam = False
    host.flags["5 FinishWall"] = _leads_clear
    pv = make_preview(host, state)
    assert all(o.tool.pending for o in pv.ready)
    res = apply_proposals(host, state, pv)
    for name, value in LEADS.items():
        host.op_named("5 FinishWall").params[name] = _reading(value)
    report = generate_and_verify(host, state, res, poll_s=0)
    out = fix_flagged(host, state, report, pv, poll_s=0)
    [row] = [r for r in out if r.pass_key.startswith(WALL)]
    assert row.outcome == "cleared", row.line()
    assert host.count("kit_tool_library_import") == 1


def test_a_fix_never_creates_an_operation_that_was_not_made(
    state: WorkspaceState, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Review r2: the fix applied every operation of the pass, so one refused
    # at apply was created by the fix and reported as also_changed.
    _doubled_wall(monkeypatch)
    host = ExecHost()
    host.flags["5 FinishWall"] = _leads_clear
    pv = make_preview(host, state)
    [sibling] = [o for o in pv.ready if o.name.startswith("5b FinishWall")]
    host.refusals[sibling.name] = "parameter_refused"
    res = apply_proposals(host, state, pv)
    host.refusals.clear()
    for p, value in LEADS.items():
        host.op_named("5 FinishWall").params[p] = _reading(value)
    report = generate_and_verify(host, state, res, poll_s=0)
    out = fix_flagged(host, state, report, make_preview(host, state), poll_s=0)
    assert not [o for o in host.ops.values() if o.name.startswith("5b FinishWall")]
    assert not [r for r in out if r.name.startswith("5b FinishWall")]
