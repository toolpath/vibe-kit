"""Holds: several export setups in one Fusion setup, each pass in a tool
orientation of its own setup's WCS. Known answers on a pyramid (from its base,
then its four slanted faces) and a box faced from +Z and +X.

Ported from vibe-kit ``tests/test_holds.py``.
"""

from __future__ import annotations

import math

import pytest

from camkit.cam_export.translate.holds import (
    Hold,
    check_holds,
    fusion_setups,
    hold_frame,
)
from camkit.errors import InvalidInput
from camkit.geometry import Frame, Vec3

S = 1 / math.sqrt(5)


def milling(
    z: tuple[float, float, float],
    x: tuple[float, float, float],
    origin: tuple[float, float, float] = (0.0, 0.0, 0.0),
) -> Frame:
    return Frame(Vec3(*origin), Vec3(*x), Vec3(*z))


PYRAMID = [
    milling((0, -1, 0), (1, 0, 0)),
    milling((0, S, 2 * S), (1, 0, 0)),
    milling((-2 * S, S, 0), (S, 2 * S, 0)),
    milling((0, S, -2 * S), (1, 0, 0)),
    milling((2 * S, S, 0), (S, -2 * S, 0)),
]
BOX = [milling((0, 0, 1), (1, 0, 0)), milling((1, 0, 0), (0, 1, 0), (40, 0, 0))]


def hold(*setups: int, direction: tuple[float, float, float] | None = None) -> Hold:
    return Hold(tuple(setups), None if direction is None else Vec3(*direction))


def refused(holds: list[Hold], setups: list[Frame] = PYRAMID) -> str:
    with pytest.raises(InvalidInput) as caught:
        check_holds(holds, setups)
    assert caught.value.code == "hold_invalid"
    return caught.value.message


def assert_frame(
    frame: Frame,
    origin: tuple[float, ...],
    x: tuple[float, ...],
    z: tuple[float, ...],
) -> None:
    for got, want in ((frame.origin, origin), (frame.x_axis, x), (frame.z_axis, z)):
        assert got.as_tuple() == pytest.approx(want, abs=1e-12)


class TestCheckHolds:
    def test_holds_naming_setups_once_are_taken(self) -> None:
        check_holds([], PYRAMID)
        check_holds([hold(1, 2, 3, 4, direction=(0, 1, 0)), hold(0)], PYRAMID)

    def test_a_setup_the_plan_has_not_is_refused(self) -> None:
        assert "setup 5" in refused([hold(1, 5)])
        assert "setup -1" in refused([hold(-1)])
        assert "no setups" in refused([hold()])

    def test_a_setup_in_two_holds_is_refused(self) -> None:
        assert "in hold 0 and in hold 1" in refused([hold(1, 2), hold(2, 3)])
        assert "in hold 0 and in hold 0" in refused([hold(1, 1)])

    def test_a_setup_past_the_milling_setups_is_refused(self) -> None:
        # A turned part's lathe setups are no plan setups a hold can name.
        assert "setups 0 to 1" in refused([hold(0, 2)], BOX)

    def test_setups_out_of_plan_order_are_refused(self) -> None:
        # Review r1: (0, 3) ran setup 3 before 1 and 2, (3, 1) setup 1 after
        # 2, though tp-rs planned each on the stock the earlier ones left.
        assert "consecutive plan setups in ascending order" in refused([hold(0, 3)])
        assert "for example [1, 2]" in refused([hold(1, 3)])
        assert "consecutive" in refused([hold(3, 1)])
        check_holds([hold(2, 3, 4)], PYRAMID)

    def test_a_direction_not_of_unit_length_is_refused(self) -> None:
        assert "unit length" in refused([hold(1, direction=(0, 2, 0))])
        check_holds([hold(1, direction=(0, 1 + 1e-7, 0))], PYRAMID)


class TestHoldFrame:
    def test_a_direction_no_setup_shares_takes_the_world_axis_least_along_it(
        self,
    ) -> None:
        frame = hold_frame(hold(1, 2, 3, 4, direction=(0, 1, 0)), PYRAMID)
        assert_frame(frame, (0, 0, 0), (1, 0, 0), (0, 1, 0))
        tilted = (0, S, 2 * S)
        # Least along the world's x, which is square to it already.
        frame = hold_frame(hold(1, direction=tilted), BOX)
        assert_frame(frame, (40, 0, 0), (1, 0, 0), tilted)
        frame = hold_frame(hold(0, direction=(S, 2 * S, 0)), BOX)
        assert_frame(frame, (0, 0, 0), (0, 0, 1), (S, 2 * S, 0))
        # Least along the world's y, square to it already.
        frame = hold_frame(hold(0, direction=(S, 0, 2 * S)), BOX)
        assert_frame(frame, (0, 0, 0), (0, 1, 0), (S, 0, 2 * S))
        # Not square to it already: made so.
        d = (S, S * 0.5, math.sqrt(1 - 1.25 * S * S))
        frame = hold_frame(hold(0, direction=d), BOX)
        assert frame.x_axis.dot(Vec3(*d)) == pytest.approx(0.0, abs=1e-12)
        assert frame.x_axis.length() == pytest.approx(1.0, abs=1e-12)
        assert frame.x_axis.y > 0.9

    def test_a_direction_a_setup_shares_takes_that_setups_x(self) -> None:
        frame = hold_frame(hold(0, 1, direction=(1, 0, 0)), BOX)
        # The first setup's origin, the second's axes.
        assert_frame(frame, (0, 0, 0), (0, 1, 0), (1, 0, 0))

    def test_no_direction_takes_the_first_setups_wcs(self) -> None:
        frame = hold_frame(hold(1, 0), BOX)
        assert_frame(frame, (40, 0, 0), (0, 1, 0), (1, 0, 0))


class TestFusionSetups:
    def test_without_holds_each_setup_is_its_own(self) -> None:
        out = fusion_setups(BOX)
        assert [g.members for g in out] == [(0,), (1,)]
        assert all(g.name is None and g.wcs is None and g.hold is None for g in out)
        assert [g.oriented for g in out] == [(), ()]

    def test_the_pyramids_slanted_faces_go_into_one_setup_from_its_base(
        self,
    ) -> None:
        out = fusion_setups(PYRAMID, [hold(1, 2, 3, 4, direction=(0, 1, 0))])
        assert [g.members for g in out] == [(0,), (1, 2, 3, 4)]
        assert [g.name for g in out] == [None, "setup 1 +Y 3+2"]
        assert [g.hold for g in out] == [None, 0]
        assert out[1].oriented == (1, 2, 3, 4)
        assert out[1].wcs is not None
        assert out[1].wcs.z_axis == Vec3(0, 1, 0)

    def test_setups_stand_in_the_order_of_their_first_members(self) -> None:
        out = fusion_setups(PYRAMID, [hold(3, 4), hold(2)])
        assert [g.members for g in out] == [(0,), (1,), (2,), (3, 4)]
        assert [g.hold for g in out] == [None, None, 1, 0]
        # A hold of one in its own WCS is its setup as without holds.
        assert out[2].name is None
        assert out[3].name == "setup 3 [0.000, 0.447, -0.894] 3+2"

    def test_a_holds_name_does_not_depend_on_the_holds_before_it(self) -> None:
        # Review r1: "3 +Y 3+2" became "2 +Y 3+2" when a hold was added in
        # front, and Fusion kept the old name.
        alone = fusion_setups(PYRAMID, [hold(3, 4, direction=(0, 1, 0))])
        after = fusion_setups(PYRAMID, [hold(0, 1), hold(3, 4, direction=(0, 1, 0))])
        assert alone[-1].name == after[-1].name == "setup 3 +Y 3+2"

    def test_only_members_off_the_setups_frame_get_a_tool_orientation(
        self,
    ) -> None:
        [g] = fusion_setups(BOX, [hold(0, 1, direction=(0, 0, 1))])
        assert (g.name, g.oriented) == ("setup 0 +Z 3+2", (1,))
        # Along the setup's axes, but from another origin, its heights would
        # read off.
        moved = [BOX[0], milling((0, 0, 1), (1, 0, 0), (0, 0, 5))]
        [g] = fusion_setups(moved, [hold(0, 1)])
        assert g.oriented == (1,)
        same = [BOX[0], milling((0, 0, 1), (1, 0, 0))]
        [g] = fusion_setups(same, [hold(0, 1)])
        assert (g.name, g.oriented) == ("setup 0 +Z 3+2", ())

    def test_a_hold_of_one_turned_to_another_direction_is_oriented(self) -> None:
        [_, g] = fusion_setups(BOX, [hold(1, direction=(0, 0, 1))])
        assert (g.name, g.oriented) == ("setup 1 +Z 3+2", (1,))
