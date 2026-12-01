"""Colour by feature on plate A: each face by the feature type its regions are
machined as, from the maps (no Fusion)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from camkit.engine import Action, Plan, Records, TrimmedFeature
from camkit.errors import CamKitError
from camkit.fusion.records import FaceSet
from camkit.geometry import Vec3
from camkit.ids import ActionId, FeatureTag, RegionIndex
from camkit.maps import Evidence, Link, LinkMap, PartMaps
from camkit.maps.colours import (
    APPEARANCE_PREFIX,
    PALETTE,
    plan_feature_colours,
    region_types,
)

from . import plate
from .test_build import ENDMILL, build


@pytest.fixture(scope="module")
def maps() -> PartMaps:
    return build()


def faces() -> FaceSet:
    return plate.live()[2]


def with_trimmed(p: Plan, tag: str, kind: str, regions: tuple[int, ...]) -> Plan:
    """``p`` with one more action, last, for a trimmed feature on ``regions``."""
    trimmed = TrimmedFeature(
        FeatureTag(tag),
        kind,
        Vec3(0, 0, 1),
        tuple(RegionIndex(r) for r in regions),
        FeatureTag(plate.POCKET),
    )
    setup = p.setups.at(0)
    extra = Action(
        ActionId("trim-1"),
        7,
        0,
        "Finish",
        "t",
        (FeatureTag(tag),),
        ENDMILL,
        None,
        None,
        None,
        None,
    )
    setup = replace(
        setup,
        actions=Records(
            [*setup.actions, extra], key=lambda a: a.action_id, label="action"
        ),
    )
    return replace(
        p,
        setups=Records([setup], key=lambda s: s.idx, label="setup"),
        trimmed_features=Records(
            [trimmed], key=lambda t: t.tag, label="trimmed feature"
        ),
    )


def test_each_region_is_machined_as_the_last_action_to_cut_it() -> None:
    """vibe-kit ``test_a_region_is_machined_as_the_last_action_to_cut_it``: a
    trimmed wall finished after the pocket takes regions 11 and 12."""
    p = plate.plan(plate.report())
    types = region_types(p)
    assert types[RegionIndex(1)] == "face"
    assert {types[RegionIndex(r)] for r in range(10, 19)} == {"pocket"}
    assert (types[RegionIndex(6)], types[RegionIndex(8)]) == (
        "through_hole",
        "blind_hole",
    )
    assert RegionIndex(2) not in types  # a side the plan refused
    later = region_types(with_trimmed(p, "feedface", "wall", (11, 12)))
    assert (later[RegionIndex(11)], later[RegionIndex(12)]) == ("wall", "wall")
    assert later[RegionIndex(13)] == "pocket"


def test_plate_a_faces_take_their_regions_types(maps: PartMaps) -> None:
    """Plate A's regions number its faces in reverse (face = 20 - region)."""
    c = plan_feature_colours(maps, plate.plan(plate.report()), faces())
    assert c.faces[19] == "face"
    assert {c.faces[f] for f in range(2, 11)} == {"pocket"}
    assert (c.faces[13], c.faces[14], c.faces[11], c.faces[12]) == (
        "through_hole",
        "through_hole",
        "blind_hole",
        "blind_hole",
    )
    assert c.uncut == (0, 1, 15, 16, 17, 18, 20)
    assert (c.mixed, c.unmapped) == ((), ())
    assert sum(n for _, n in c.legend().values()) == len(c.faces) == 14
    assert c.face_count == 21


def test_a_trimmed_feature_colours_its_faces(maps: PartMaps) -> None:
    p = with_trimmed(plate.plan(plate.report()), "feedface", "wall", (11, 12))
    c = plan_feature_colours(build(p), p, faces())
    assert (c.faces[9], c.faces[8], c.faces[7]) == ("wall", "wall", "pocket")


def test_the_palette_is_by_sorted_type(maps: PartMaps) -> None:
    c = plan_feature_colours(maps, plate.plan(plate.report()), faces())
    assert list(c.palette) == ["blind_hole", "face", "pocket", "through_hole"]
    assert [c.palette[t] for t in c.palette] == list(PALETTE[:4])
    args = c.fusion_args()
    assert args["prefix"] == APPEARANCE_PREFIX
    assert args["faces"] == {
        "blind_hole": [11, 12],
        "face": [19],
        "pocket": [2, 3, 4, 5, 6, 7, 8, 9, 10],
        "through_hole": [13, 14],
    }
    rgb = args["rgb"]
    assert isinstance(rgb, dict) and rgb["face"] == [255, 127, 14]  # orange


def _relinked(maps: PartMaps, *extra: tuple[int, int, str]) -> PartMaps:
    """``maps`` with more region -> face links, (region, face, confidence);
    an existing link of the same pair is replaced."""
    pairs = {(r, f) for r, f, _ in extra}
    links = [x for x in maps.region_faces if (x.source, x.target) not in pairs]
    links += [
        Link(RegionIndex(r), f, (Evidence.of("mesh_probe", c, "test"),))  # type: ignore[arg-type]
        for r, f, c in extra
    ]
    return replace(maps, region_faces=LinkMap(links, label="region -> face"))


def test_mixed_faces_take_their_largest_machined_region(maps: PartMaps) -> None:
    """Face 18 (region 2, a refused side) also holds the top (region 1, the
    facing): it takes the top's type, and is not mixed (review r1: an uncut
    region has no type). Face 10 (the pocket floor, region 10) also holds the
    blind hole's bottom (region 8, smaller): it stays a pocket, and is mixed."""
    m = _relinked(maps, (1, 18, "high"), (8, 10, "high"))
    c = plan_feature_colours(m, plate.plan(plate.report()), faces())
    assert (c.faces[18], c.faces[10]) == ("face", "pocket")
    assert c.mixed == (10,)
    assert 18 not in c.uncut
    # Review r2: face 18 is partly uncut (region 2), and the summary says so.
    assert c.partly_uncut == (18,)
    assert "partly uncut: 1 coloured faces also have a region" in c.summary()


def test_faces_below_the_floor_are_left_alone_and_counted(maps: PartMaps) -> None:
    m = _relinked(maps, (1, 19, "medium"), (10, 10, "ambiguous"))
    p = plate.plan(plate.report())
    c = plan_feature_colours(m, p, faces())
    assert 19 not in c.faces and 10 not in c.faces
    assert c.unmapped == (10, 19)
    assert "2 with no region at high" in c.summary()
    low = plan_feature_colours(m, p, faces(), floor="medium")
    assert low.faces[19] == "face" and low.unmapped == (10,)


def test_faces_of_another_revision_are_refused(maps: PartMaps) -> None:
    other = replace(faces(), body_revision="other")
    with pytest.raises(CamKitError) as e:
        plan_feature_colours(maps, plate.plan(plate.report()), other)
    assert e.value.code == "stale_map"
