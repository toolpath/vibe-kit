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
from camkit.workspace import fixes
from camkit.workspace.apply import apply_proposals
from camkit.workspace.fixes import fix_flagged, known_fix
from camkit.workspace.state import WorkspaceState
from camkit.workspace.verify import GenerationReport, generate_and_verify

COLLISION = (
    "A contour was not machined because the given lead parameters would cause "
    "a collision."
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


def _applied(host: ExecHost, state: WorkspaceState) -> GenerationReport:
    pv = make_preview(host, state)
    res = apply_proposals(host, state, pv)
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
