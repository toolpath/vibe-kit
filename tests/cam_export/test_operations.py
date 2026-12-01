"""Translators that need no export file: open walls, heights, threads.

Ported from toolpath/f360-experiments ``tests/test_operations.py``.
"""

from __future__ import annotations

import math
from dataclasses import replace

from camkit.cam_export.translate import operations as ops
from camkit.cam_export.translate.operations import (
    CurveSelection,
    CylinderSelection,
    ParamValue,
)
from camkit.cam_export.translate.passes import (
    Chain,
    HoleSpan,
    PassFeeds,
    PassSpec,
    Polyline,
    ThreadSpec,
)
from camkit.geometry import Frame, Vec3
from camkit.ids import ToolKey

WCS = Frame.world()


def polyline(*points: tuple[float, float, float]) -> Chain:
    return Chain((Polyline(tuple(Vec3(*p) for p in points)),), closed=False)


def spec(
    *,
    clearance: float | None,
    feed_distance: float = 2.0,
    **fields: object,
) -> PassSpec:
    """A pass with only what these translators read; the rest neutral."""
    base = PassSpec(
        name="1 FinishWall",
        intent="FinishWall",
        tool=ToolKey("t"),
        tool_name="t",
        tool_kind="FlatEndmill",
        tool_diameter=6.0,
        tool_taper_deg=None,
        axial_stock_to_leave=0.0,
        radial_stock_to_leave=0.0,
        feature_types=("Pocket",),
        floor_stock=0.0,
        tip_stop=0.0,
        z_range=(0.0, 5.0),
        band=(5.0, 0.0),
        clearance=clearance,
        feed_distance=feed_distance,
        references={},
        collision=None,
        cut_direction=None,
        links=None,
        arc_fit_tolerance=None,
        sheets_step=None,
        tolerance=0.01,
        feeds=PassFeeds(1000.0, 500.0, 500.0, None),
    )
    return replace(base, **fields)  # type: ignore[arg-type]


class TestOpenWall:
    """An open wall runs along tp-rs's runs as they are, the tool on their right."""

    def wall(self, chains: tuple[Chain, ...]) -> ops.OperationSpec:
        p = spec(clearance=1.0, drive_chains=chains, levels=(0.0,), kind="wall")
        [op] = ops.translate_pass(p, WCS)
        return op

    def test_an_open_run_is_followed_as_tp_rs_states_it(self) -> None:
        c = polyline((-3, 0, 0), (0, 0, 0), (19, 0, 0))
        op = self.wall((c,))
        assert isinstance(op.selection, ops.CurveSelection)
        [selected] = op.selection.chains
        assert selected.chain == c
        assert selected.reversed
        assert "tangentialFragmentExtensionDistance" not in op.parameters

    def test_runs_at_two_heights_are_two_bands_each_with_its_own_levels(self) -> None:
        low = polyline((-3, 0, 0), (0, 0, 0), (7, 0, 0))
        high = polyline((-3, 0, 6), (0, 0, 6), (13, 0, 6))
        p = spec(
            clearance=15.0,
            drive_chains=(low, high),
            z_range=(0.0, 12.0),
            levels=(9.0, 6.0, 3.0, 0.0),
            kind="wall",
        )
        lower, upper = ops.translate_pass(p, WCS)
        for op, c in ((lower, low), (upper, high)):
            assert isinstance(op.selection, ops.CurveSelection)
            assert [s.chain for s in op.selection.chains] == [c]

        def heights(op: ops.OperationSpec) -> tuple[ParamValue, ParamValue]:
            return (op.optional["bottomHeight_offset"], op.optional["topHeight_offset"])

        assert heights(lower) == (ops.mm(0.0), ops.mm(6.0))
        assert heights(upper) == (ops.mm(6.0), ops.mm(12.0))
        for op in (lower, upper):
            assert op.parameters["maximumStepdown"] == ops.mm(3.0 + 0.001)
        assert (lower.name, upper.name) == ("1 FinishWall (1/2)", "1 FinishWall (2/2)")

    def test_a_closed_wall_keeps_its_leads(self) -> None:
        loop = Chain(
            (
                Polyline(
                    tuple(
                        Vec3(*p)
                        for p in [
                            (0, 0, 0),
                            (10, 0, 0),
                            (10, 10, 0),
                            (0, 10, 0),
                            (0, 0, 0),
                        ]
                    )
                ),
            ),
            closed=True,
        )
        op = self.wall((loop,))
        assert isinstance(op.selection, CurveSelection)
        [c] = op.selection.chains
        assert c.chain == loop
        assert "doLeadIn" not in op.parameters
        assert "doLeadOut" not in op.parameters


class TestHeights:
    def test_links_retract_to_the_clearance_plane_not_above_the_pass_top(self) -> None:
        h = ops.heights(-18.923, -18.8976, spec(clearance=0.508))
        assert h["retractHeight_offset"] == ops.mm(0.508)
        assert h["clearanceHeight_offset"] == ops.mm(0.508)
        assert h["feedHeight_offset"] == ops.mm(-18.8976 + 2.0)

    def test_the_feed_height_stays_under_a_clearance_plane_close_over_the_top(
        self,
    ) -> None:
        h = ops.heights(-3.0, 10.0, spec(clearance=11.0))
        assert h["retractHeight_offset"] == ops.mm(11.0)
        assert h["feedHeight_offset"] == ops.mm(11.0)

    def test_without_a_clearance_plane_the_retract_stands_a_fixed_gap_over_the_top(
        self,
    ) -> None:
        h = ops.heights(-3.0, 10.0, spec(clearance=None))
        assert h["retractHeight_offset"] == ops.mm(15.0)
        assert h["clearanceHeight_mode"] == ops.choice("from retract height")


class TestStudThread:
    """An M6 x 1 stud along y: the selection probes the stud's wall at the
    thread's major radius halfway up, within the thread's height of it."""

    def test_probes_the_wall_within_the_threads_height(self) -> None:
        p = spec(
            clearance=None,
            name="Thread",
            hole_lines=(HoleSpan(Vec3(0.0, 5.588, 0.0), Vec3(0.0, 0.826, 0.0)),),
            thread=ThreadSpec(5.974, 0.6135, 1.0, "Right", "External", 2),
            kind="thread_mill",
        )
        wcs = Frame(Vec3(0, 0, 0), Vec3(1, 0, 0), Vec3(0, 1, 0))
        [op] = ops.thread_mill(p, wcs)
        selection = op.selection
        assert isinstance(selection, CylinderSelection)
        assert selection.tolerance == 0.6135
        [pt] = selection.points
        assert math.isclose(pt.y, (5.588 + 0.826) / 2)
        assert math.isclose(math.hypot(pt.x, pt.z), 5.974 / 2)


def test_text_escapes_what_ends_a_fusion_string() -> None:
    cases = {
        "plain": "'plain'",
        "with 'FlatSynth d7'": r"'with \'FlatSynth d7\''",
        "a\\b": r"'a\\b'",
        "ends\\": r"'ends\\'",
        "": "''",
    }
    for value, expression in cases.items():
        assert ops.text(value) == expression
