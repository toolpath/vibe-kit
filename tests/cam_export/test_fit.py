"""A polyline drawn as fewer lines and arcs within the pass's arc fit.

Ported from vibe-kit ``tests/test_plan.py`` (``Fitted``), with known answers.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Sequence

from camkit.cam_export.translate import operations as ops
from camkit.cam_export.translate.operations import CurveSelection, SelectedChain
from camkit.cam_export.translate.passes import (
    Arc,
    Chain,
    Piece,
    Polyline,
    circumcircle,
    fitted,
    off_chord,
    refit,
)
from camkit.geometry import Vec3


def circle_points(
    r: float, step_deg: float, stop_deg: float, z: float = 0.0
) -> list[Vec3]:
    return [
        Vec3(r * math.cos(math.radians(a)), r * math.sin(math.radians(a)), z)
        for a in [i * step_deg for i in range(round(stop_deg / step_deg) + 1)]
    ]


def v(*xyz: float) -> Vec3:
    return Vec3(*xyz)


def assert_fits(
    points: Sequence[Vec3], pieces: Sequence[Piece], tolerance: float
) -> None:
    """The pieces run end to end from the polyline's first point to its last,
    each starting and ending on a point of it, in its order, and every point
    between within ``tolerance`` of the piece it falls to."""
    ends = [points.index(q.points[0]) for q in pieces]
    ends.append(list(points).index(pieces[-1].points[-1], ends[-1] + 1))
    assert ends[0] == 0
    assert ends[-1] == len(points) - 1
    assert ends == sorted(ends)
    for q, i, j in zip(pieces, ends, ends[1:], strict=False):
        if isinstance(q, Arc):
            circle = circumcircle(*q.points)
            assert circle is not None
            center, r, normal = circle
            for p in points[i : j + 1]:
                assert abs((p - center).dot(normal)) <= tolerance
                assert abs(p.distance_to(center) - r) <= tolerance
        else:
            a, b = q.points
            for p in points[i : j + 1]:
                assert off_chord(Arc(a, p, b)) <= tolerance


def test_a_finely_sampled_semicircle_is_one_arc_through_its_samples() -> None:
    # Chords 0.157 mm long on a 5 mm radius sag 0.6 um from the arc.
    points = circle_points(5, 1.8, 180)
    assert fitted(points, 0.001) == (Arc(points[0], points[50], points[100]),)


def test_an_arc_never_closes_on_itself() -> None:
    points = circle_points(5, 1.8, 360)
    points[-1] = points[0]
    assert fitted(points, 0.001) == (
        Arc(points[0], points[100], points[199]),
        Polyline((points[199], points[200])),
    )


def test_a_coarse_circle_whose_chords_sag_past_the_tolerance_stays_lines() -> None:
    # 10 degree chords on 5 mm sag 19 um; a polygon's corners lie on a circle
    # just the same.
    points = circle_points(5, 10, 90)
    assert fitted(points, 0.001) == tuple(
        Polyline((a, b)) for a, b in itertools.pairwise(points)
    )


def test_collinear_points_are_one_line_and_a_turn_back_starts_another() -> None:
    points = [v(0, 0, 0), v(1, 0, 0), v(2.5, 0.0004, 0), v(4, 0, 0), v(3, 0, 0)]
    assert fitted(points, 0.001) == (
        Polyline((v(0, 0, 0), v(4, 0, 0))),
        Polyline((v(4, 0, 0), v(3, 0, 0))),
    )


def test_a_line_then_an_arc_tangent_to_it() -> None:
    line = [v(x, -5.0, 0.0) for x in (-3.0, -2.0, -1.0)]
    # From (0, -5) round to (5, 0).
    arc = [v(p.y, -p.x, 0.0) for p in circle_points(5, 1.8, 90)]
    points = line + arc
    pieces = fitted(points, 0.001)
    assert pieces[0] == Polyline((line[0], arc[0]))
    assert [type(q) for q in pieces[1:]] == [Arc]
    assert_fits(points, pieces, 0.001)


def test_an_arc_in_a_tilted_plane_and_a_helix_in_pieces_within_tolerance() -> None:
    # The circle stood on edge in the xz plane, and the same climbing 1 mm a turn.
    flat = [v(p.x, 2.0, p.y) for p in circle_points(5, 1.8, 90)]
    assert [type(q) for q in fitted(flat, 0.001)] == [Arc]
    helix = [v(p.x, p.y, i / 200) for i, p in enumerate(circle_points(5, 1.8, 360))]
    pieces = fitted(helix, 0.001)
    assert len(pieces) > 1
    assert_fits(helix, pieces, 0.001)


def test_two_points_are_a_line_however_short() -> None:
    assert fitted([v(0, 0, 0), v(0, 0, 0)], 0.001) == (
        Polyline((v(0, 0, 0), v(0, 0, 0))),
    )


def test_a_repeated_point_goes_into_its_line() -> None:
    points = [v(0, 0, 0), v(0, 0, 0), v(1, 0, 0)]
    assert fitted(points, 0.001) == (Polyline((v(0, 0, 0), v(1, 0, 0))),)


def test_refit_joins_runs_of_lines_and_keeps_arcs() -> None:
    square = [v(0, 0, 0), v(5, 0, 0), v(10, 0, 0), v(10, 10, 0), v(0, 10, 0)]
    arc = Arc(v(0, 10, 0), v(-2, 5, 0), v(0, 0, 0))
    out = refit(Chain((Polyline(tuple(square)), arc), closed=True), 0.001)
    assert out == Chain(
        (
            Polyline((v(0, 0, 0), v(10, 0, 0), v(10, 10, 0), v(0, 10, 0))),
            arc,
        ),
        closed=True,
    )


def test_translate_refits_a_boundary_to_a_fraction_of_the_arc_fit() -> None:
    sampled = Chain((Polyline(tuple(circle_points(5, 1.8, 180))),), closed=False)
    selection = CurveSelection("machiningBoundarySel", (SelectedChain(sampled, True),))
    [chain] = ops.refitted(selection, 0.004).chains
    assert chain.reversed
    [arc] = chain.chain.pieces
    assert isinstance(arc, Arc) and arc.start == v(5, 0, 0)


def test_a_chain_a_tool_machines_is_drawn_as_tp_rs_drew_it() -> None:
    """Review r1: refitting at the whole arc fit moved a finished wall up to
    the arc fit off the true curve, before Fusion's own tolerance and smoothing
    (0.0381 mm each on plate A) went on top of the 0.05 mm gouge tolerance."""
    sampled = Chain((Polyline(tuple(circle_points(5, 1.8, 180))),), closed=False)
    for param in ("contours", "pockets"):
        selection = CurveSelection(param, (SelectedChain(sampled, False),))
        assert ops.refitted(selection, 0.0381) == selection


def _ellipse(a: float, b: float, n: int) -> list[Vec3]:
    return [
        Vec3(a * math.cos(t), b * math.sin(t), 0.0)
        for t in (2 * math.pi * i / n for i in range(n + 1))
    ]


def _off_ellipse(p: Vec3, a: float, b: float) -> float:
    """Distance from ``p`` to the ellipse (nearest of 20000 samples, refined)."""
    best = min(
        range(20000),
        key=lambda i: math.hypot(
            p.x - a * math.cos(2 * math.pi * i / 20000),
            p.y - b * math.sin(2 * math.pi * i / 20000),
        ),
    )
    lo, hi = 2 * math.pi * (best - 1) / 20000, 2 * math.pi * (best + 1) / 20000
    for _ in range(40):
        m1, m2 = lo + (hi - lo) / 3, hi - (hi - lo) / 3
        d1 = math.hypot(p.x - a * math.cos(m1), p.y - b * math.sin(m1))
        d2 = math.hypot(p.x - a * math.cos(m2), p.y - b * math.sin(m2))
        lo, hi = (lo, m2) if d1 < d2 else (m1, hi)
    return math.hypot(p.x - a * math.cos(lo), p.y - b * math.sin(lo))


def _along(q: Piece, n: int = 40) -> list[Vec3]:
    if isinstance(q, Polyline):
        return [
            p + (r - p).scaled(k / n)
            for p, r in itertools.pairwise(q.points)
            for k in range(n + 1)
        ]
    circle = circumcircle(*q.points)
    assert circle is not None
    center, r, normal = circle
    u = (q.start - center).scaled(1 / r)
    w = normal.cross(u)
    e = q.end - center
    stop = math.atan2(e.dot(w), e.dot(u)) % (2 * math.pi)
    return [
        center + (u.scaled(math.cos(t)) + w.scaled(math.sin(t))).scaled(r)
        for t in (stop * k / n for k in range(n + 1))
    ]


def test_a_refitted_boundary_stays_within_a_quarter_of_the_arc_fit() -> None:
    """The review's ellipse case, vertices on the true curve: refitted at plate
    A's arc fit (0.0381 mm), the boundary keeps within a quarter of it."""
    a, b, tolerance = 30.0, 12.0, 0.0381
    sampled = Chain((Polyline(tuple(_ellipse(a, b, 240))),), closed=True)
    selection = CurveSelection("machiningBoundarySel", (SelectedChain(sampled, False),))
    [chain] = ops.refitted(selection, tolerance).chains
    assert len(chain.chain.pieces) < 40
    worst = max(_off_ellipse(p, a, b) for q in chain.chain.pieces for p in _along(q))
    assert worst <= tolerance * ops.REFIT_FRACTION + 1e-4
