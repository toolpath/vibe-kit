"""Matching Fusion operations to export passes by their ownership marker only."""

from __future__ import annotations

from maps import plate

from camkit.workspace.motion_check import PassRef, match_operation
from camkit.workspace.passes import ExportSetup, export_setups


def setups() -> tuple[ExportSetup, ...]:
    r = plate.report()
    return export_setups(plate.export(), plate.plan(r))


def test_an_adr_0011_pass_key_matches_its_pass() -> None:
    s = setups()
    wall = next(p for p in s[0].passes if p.name == "5 FinishWall")
    ref = match_operation(f"71dc3d2f/setup/0/{wall.op_key(1)}", s)
    assert isinstance(ref, PassRef)
    assert (ref.export_index, ref.setup_idx, ref.name) == (4, 0, "5 FinishWall")
    assert ref.evidence.startswith("pass key")


def test_an_executor_marker_matches_by_pass_name() -> None:
    ref = match_operation("plate-a-top/7 Finish", setups())
    assert isinstance(ref, PassRef) and ref.export_index == 6


def test_unmatched_markers_say_why() -> None:
    s = setups()
    assert "no ownership marker" in str(match_operation(None, s))
    assert "no export pass of setup 0" in str(
        match_operation("p/setup/0/wall.9.x.y#1", s)
    )
    assert "no export pass matches" in str(match_operation("p/8 Chamfer", s))
