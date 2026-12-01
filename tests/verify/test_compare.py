"""Fusion's motion held against a pass's own: the stretches at or below the
pass's top, and the verdict. The ``at_or_below`` cases are vibe-kit's
(``tests/test_compare.py``)."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import replace

import numpy as np
import pytest

from camkit.geometry import Frame, Vec3
from camkit.verify import OperationMotion
from camkit.verify.compare import (
    REFERENCE_MM,
    TOP_TOL_MM,
    at_or_below,
    compare,
    sample,
)

from .box import operation

FLAT = Frame(Vec3(0, 0, 0), Vec3(1, 0, 0), Vec3(0, 0, 1))


def motion(wcs: Frame = FLAT) -> OperationMotion:
    return replace(operation([], "pass"), wcs=wcs)


def runs(*points: Sequence[Sequence[float]]) -> list[np.ndarray]:
    return [np.array(p, dtype=float).reshape(-1, 3) for p in points]


def length(stretches: list[np.ndarray]) -> float:
    return sample(stretches)[1]


def test_a_move_crossing_the_top_is_cut_where_it_crosses() -> None:
    [s] = at_or_below(runs([[0, 0, 10], [0, 0, -2]]), motion(), 0.0)
    assert s[0][2] == pytest.approx(TOP_TOL_MM)
    assert s[-1][2] == pytest.approx(-2.0)


def test_a_run_leaving_and_coming_back_makes_two_stretches() -> None:
    run = [[0, 0, -1], [5, 0, -1], [5, 0, 3], [9, 0, 3], [9, 0, -1], [12, 0, -1]]
    first, second = at_or_below(runs(run), motion(), 0.0)
    assert (first[0][0], first[-1][0]) == pytest.approx((0.0, 5.0))
    assert (second[0][0], second[-1][0]) == pytest.approx((9.0, 12.0))


def test_a_level_on_the_top_stays_though_the_post_rounds_it_up() -> None:
    """A level at -6.1214 posts as Z-6.121."""
    stretches = at_or_below(runs([[0, 0, -6.121], [5, 0, -6.121]]), motion(), -6.1214)
    assert length(stretches) == pytest.approx(5.0)


def test_a_tilted_setup_measures_height_along_its_own_axis() -> None:
    """3 along the axis over the origin is above a top of 1, -1 below it."""
    s = math.sqrt(0.5)
    wcs = Frame(Vec3(0, 0, 10), Vec3(s, 0, -s), Vec3(s, 0, s))
    over, under = [3 * s, 0.0, 10 + 3 * s], [-s, 0.0, 10 - s]
    stretches = at_or_below(runs([over, under]), motion(wcs), 1.0)
    assert length(stretches) == pytest.approx(2.0 + TOP_TOL_MM, abs=1e-6)


def test_degenerate_runs() -> None:
    m = motion()
    assert at_or_below([], m, 0.0) == []
    assert at_or_below(runs([]), m, 0.0) == []
    assert at_or_below(runs([[0, 0, -1]]), m, 0.0) == []
    assert at_or_below(runs([[0, 0, 5], [9, 0, 5]]), m, 0.0) == []
    # A move that stands still counts for nothing, above the top or below it.
    assert at_or_below(runs([[0, 0, 5], [0, 0, 5]]), m, 0.0) == []
    assert length(at_or_below(runs([[0, 0, -1], [0, 0, -1]]), m, 0.0)) == 0.0


def _pass(y: float, source: str = "toolpath") -> OperationMotion:
    path = np.array([[0.0, y, -1.0], [20.0, y, -1.0]])
    m = replace(operation([path], "pass"), action=0, top=0.0, wcs=FLAT)
    return replace(m, source="fusion", name="F pass") if source == "fusion" else m


def test_the_same_motion_agrees() -> None:
    d = compare(_pass(0.0), [_pass(0.0, "fusion")])
    assert d.verdict == "agree"
    # The sampling phase adds at most half the reference spacing.
    assert d.toolpath_to_fusion is not None
    assert d.toolpath_to_fusion.p95_mm <= REFERENCE_MM / 2
    assert (d.toolpath_fed_mm, d.fusion_fed_mm) == (20.0, 20.0)


def test_a_path_one_millimetre_off_differs() -> None:
    d = compare(_pass(0.0), [_pass(1.0, "fusion")])
    assert d.verdict == "differ"
    assert d.toolpath_to_fusion is not None
    assert d.toolpath_to_fusion.p95_mm == pytest.approx(1.0)
    assert d.operations == ("F pass",)


def test_no_fusion_motion_is_not_compared() -> None:
    assert compare(_pass(0.0), []).verdict == "not_compared"
