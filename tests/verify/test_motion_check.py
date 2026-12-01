"""Matching Fusion operations to export passes by their ownership marker only."""

from __future__ import annotations

from dataclasses import replace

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


def test_two_export_setups_held_in_one_fusion_setup_both_match() -> None:
    """vibe-kit matched held 3+2 members through the import summary's setup
    names; here each operation's marker names its own export setup, so two
    members posted from one Fusion setup still match, each to its pass."""
    [s0] = setups()
    s1 = replace(
        s0, setup_idx=1, passes=tuple(replace(p, setup_idx=1) for p in s0.passes)
    )
    wall = next(p for p in s0.passes if p.name == "5 FinishWall")
    refs = [
        match_operation(f"71dc3d2f/setup/{n}/{wall.op_key(1)}", (s0, s1))
        for n in (0, 1)
    ]
    assert all(isinstance(r, PassRef) for r in refs)
    assert [(r.setup_idx, r.name) for r in refs if isinstance(r, PassRef)] == [
        (0, "5 FinishWall"),
        (1, "5 FinishWall"),
    ]
    # A marker naming only the pass is ambiguous across the two: said, not guessed.
    assert "in 2 setups" in str(match_operation("p/5 FinishWall", (s0, s1)))
