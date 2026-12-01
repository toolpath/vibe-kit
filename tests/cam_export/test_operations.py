"""Translators that need no export file: open walls, heights, threads, tools.

Ported from toolpath/f360-experiments ``tests/test_operations.py``.
"""

from __future__ import annotations

import math
from dataclasses import replace

from camkit.cam_export.records import (
    MillingTool,
    ThreadTip,
    ToolGeometry,
    ToolKind,
    ToolThread,
)
from camkit.cam_export.translate import operations as ops
from camkit.cam_export.translate.operations import (
    CurveSelection,
    CylinderSelection,
    ParamValue,
)
from camkit.cam_export.translate.passes import (
    Chain,
    HeightRef,
    HoleSpan,
    PassFeeds,
    PassSpec,
    Polyline,
    ThreadSpec,
)
from camkit.cam_export.translate.tools import fusion_tool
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


def wcs_heights(**zs: float) -> dict[str, ParamValue]:
    return {
        k: v for height, z in zs.items() for k, v in ops.from_wcs(height, z).items()
    }


def restated_from(
    zs: dict[str, float], refs: dict[str, HeightRef]
) -> dict[str, HeightRef]:
    return {h: r for h, (_, r) in ops.restate_heights(wcs_heights(**zs), refs).items()}


class TestRestatedReferences:
    STOCK_TOP = HeightRef("StockTop", 6.35, None)
    FLOOR = HeightRef("FeatureBottom", 2.0, Vec3(1.0, 2.0, 2.0))

    def test_each_height_reads_from_the_reference_it_is_reckoned_from(self) -> None:
        zs = {
            "clearanceHeight": 7.85,
            "retractHeight": 7.85,
            "feedHeight": 2.5254,
            "topHeight": 2.0254,
            "bottomHeight": 2.0,
        }
        refs = {"clearance": self.STOCK_TOP, "top": self.FLOOR, "bottom": self.FLOOR}
        assert restated_from(zs, refs) == {
            "clearanceHeight": self.STOCK_TOP,
            "retractHeight": self.STOCK_TOP,
            "feedHeight": self.FLOOR,
            "topHeight": self.FLOOR,
            "bottomHeight": self.FLOOR,
        }

    def test_a_feed_height_at_the_retract_height_reads_as_the_retract(self) -> None:
        part_top = HeightRef("PartTop", 4.0, None)
        zs = {"retractHeight": 7.85, "feedHeight": 7.85, "topHeight": 4.0}
        refs = {"clearance": self.STOCK_TOP, "top": part_top, "bottom": self.FLOOR}
        assert restated_from(zs, refs) == {
            "retractHeight": self.STOCK_TOP,
            "feedHeight": self.STOCK_TOP,
            "topHeight": part_top,
        }

    def test_a_height_level_with_one_that_stays_wcs_z_stays_with_it(self) -> None:
        # A reference Fusion has no mode for (the typed reader refuses unknown
        # references, so build one by hand).
        unknown = replace(self.STOCK_TOP, z=7.0)
        object.__setattr__(unknown, "reference", "FixtureTop")
        zs = {"retractHeight": 7.85, "feedHeight": 7.85, "bottomHeight": 2.0}
        refs = {"clearance": unknown, "bottom": self.FLOOR}
        assert restated_from(zs, refs) == {"bottomHeight": self.FLOOR}

    def test_a_hole_cycles_retract_reads_from_the_nearer_reference(self) -> None:
        hole_top = HeightRef("FeatureTop", 10.0, Vec3(1.0, 2.0, 10.0))
        stock_top = HeightRef("StockTop", 19.35, None)
        refs = {"clearance": stock_top, "top": hole_top}
        zs = {
            "clearanceHeight": 20.0,
            "retractHeight": 14.5,
            "feedHeight": 10.0,
            "topHeight": 10.0,
        }
        restated = restated_from(zs, refs)
        assert restated["retractHeight"] == hole_top
        assert (
            restated["clearanceHeight"],
            restated["feedHeight"],
            restated["topHeight"],
        ) == (stock_top, hole_top, hole_top)
        assert (
            restated_from(dict(zs, retractHeight=19.0), refs)["retractHeight"]
            == stock_top
        )

    def test_a_reference_whose_point_does_not_match_its_mode_is_not_read(self) -> None:
        pointless = HeightRef("FeatureTop", 10.0, None)
        pointed = HeightRef("PartTop", 10.0, Vec3(0.0, 0.0, 10.0))
        for reference in (pointless, pointed):
            assert restated_from({"topHeight": 10.0}, {"top": reference}) == {}


class TestRestateHeights:
    STOCK_TOP = HeightRef("StockTop", 25.399861267309, None)
    FLOOR = HeightRef("FeatureBottom", 4.445, Vec3(1.0, 2.0, 4.445))

    def test_each_wcs_height_is_restated_from_its_reference_at_its_z(self) -> None:
        optional = {
            **ops.from_wcs("clearanceHeight", 28.907861),
            **ops.from_wcs("retractHeight", 28.907861),
            **ops.from_wcs("topHeight", 4.4704),
            **ops.from_wcs("bottomHeight", 4.445),
            "fineStepdown": ops.mm(1.0),
        }
        refs = {"clearance": self.STOCK_TOP, "top": self.FLOOR, "bottom": self.FLOOR}
        assert ops.restate_heights(optional, refs) == {
            "clearanceHeight": (28.907861, self.STOCK_TOP),
            "retractHeight": (28.907861, self.STOCK_TOP),
            "topHeight": (4.4704, self.FLOOR),
            "bottomHeight": (4.445, self.FLOOR),
        }

    def test_a_height_fusion_measures_its_own_way_is_left_as_it_is(self) -> None:
        optional = {
            "clearanceHeight_mode": ops.choice("from retract height"),
            "clearanceHeight_offset": ops.mm(10),
            **ops.from_wcs("retractHeight", 15.0),
        }
        top = HeightRef("PartTop", 10.0, None)
        assert ops.restate_heights(optional, {"clearance": top, "top": top}) == {
            "retractHeight": (15.0, top)
        }

    def test_an_export_stating_no_references_restates_nothing(self) -> None:
        assert ops.restate_heights(ops.from_wcs("topHeight", 4.0), {}) == {}

    def test_a_height_reads_its_offset_from_tp_rs_z_of_its_reference(self) -> None:
        assert ops.from_reference("clearanceHeight", 28.907861, self.STOCK_TOP) == {
            "clearanceHeight_mode": ops.choice("from stock top"),
            "clearanceHeight_offset": ops.mm(3.508),
        }
        assert ops.from_reference("bottomHeight", 4.445, self.FLOOR) == {}


class TestReferenceOffset:
    def test_the_offset_keeps_the_z_from_where_fusion_places_the_reference(
        self,
    ) -> None:
        assert ops.offset_from(-0.000139, -0.000277) == 0.000138
        assert ops.offset_from(28.907861, 25.39986126730924) == 3.508

    def test_an_offset_that_rounds_to_nothing_reads_zero(self) -> None:
        assert ops.mm(ops.offset_from(23.495, 23.4950000004)) == "0.000000 mm"

    def test_a_height_lands_at_its_z_within_mm_rounding(self) -> None:
        assert ops.lands_at(28.90786126730924, 28.907861)
        assert not ops.lands_at(6.858139 + 2 * 1e-5, 6.858139)

    def test_a_reference_fusion_places_elsewhere_is_not_tp_rs(self) -> None:
        top = HeightRef("StockTop", 6.35, None)
        assert ops.places_alike(top, 6.35 + 0.01 / 2)
        assert not ops.places_alike(top, 6.35 + 2 * 0.01)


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


def tool(kind: ToolKind, **geometry: object) -> MillingTool:
    g = ToolGeometry(
        diameter=6.0,
        bottom_diameter=6.0,
        flute_length=12.0,
        length_below_holder=30.0,
        flutes=3,
        shaft=(),
        holder=(),
        corner_radius=None,
        full_cone_deg=None,
        taper_deg=None,
        rounding_radius=None,
        number_of_teeth=None,
        thread_tip=None,
        thread=None,
    )
    shaped = replace(g, **geometry)  # type: ignore[arg-type]
    return MillingTool(ToolKey("0123456789abcdef"), f"a {kind}", kind, shaped)


class TestTools:
    def test_a_tool_takes_the_number_it_is_given(self) -> None:
        assert fusion_tool(tool("FlatEndmill"), 3)["post-process"] == {"number": 3}

    def test_a_radius_mill_is_ground_to_its_rounding_radius(self) -> None:
        t = tool(
            "CornerRoundingMill", diameter=8.0, bottom_diameter=4.0, rounding_radius=2.0
        )
        g = fusion_tool(t, 1)["geometry"]
        assert isinstance(g, dict) and g["RE"] == 2.0

    def test_a_thread_mill_states_its_teeth_form_and_tip(self) -> None:
        thread = ToolThread(1.0, 60.0, 0.0, None)
        flat = tool(
            "ThreadMill",
            thread=thread,
            number_of_teeth=4,
            thread_tip=ThreadTip("Flat", 0.1, None),
        )
        g = fusion_tool(flat, 1)["geometry"]
        assert isinstance(g, dict)
        keys = (
            "NT",
            "TP",
            "thread-profile-angle",
            "thread-tip-type",
            "thread-tip-width",
        )
        assert {k: g[k] for k in keys} == {
            "NT": 4,
            "TP": 1.0,
            "thread-profile-angle": 60.0,
            "thread-tip-type": "flat",
            "thread-tip-width": 0.1,
        }
        rounded = replace(
            flat,
            geometry=replace(flat.geometry, thread_tip=ThreadTip("Round", None, 0.05)),
        )
        g = fusion_tool(rounded, 1)["geometry"]
        assert isinstance(g, dict)
        assert (g["thread-tip-type"], g["thread-tip-radius"]) == ("round", 0.05)
        assert "thread-tip-width" not in g

    def test_a_left_hand_tap_turns_the_other_way(self) -> None:
        left = tool("CuttingTap", thread=ToolThread(1.0, 60.0, 0.0, "Left"))
        t = fusion_tool(left, 1)
        g = t["geometry"]
        assert isinstance(g, dict)
        assert (t["type"], g["HAND"]) == ("tap left hand", False)
        right = tool("CuttingTap", thread=ToolThread(1.0, 60.0, 0.0, "Right"))
        t = fusion_tool(right, 1)
        g = t["geometry"]
        assert isinstance(g, dict)
        assert (t["type"], g["HAND"]) == ("tap right hand", True)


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
