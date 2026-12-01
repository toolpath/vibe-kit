"""Region -> face matching: plate A (recorded live and analytic) and synthetic cases."""

from __future__ import annotations

from dataclasses import replace

import pytest

from camkit.engine import Records, Region, Report
from camkit.engine.mesh import decode_glb, decode_stl
from camkit.errors import EngineError
from camkit.fusion.probe import ProbeHit
from camkit.fusion.records import Face, FaceSet
from camkit.geometry import Vec3
from camkit.ids import FeatureTag, RegionIndex
from camkit.maps import (
    RegionSample,
    analytic_probe,
    match_regions,
    sample_regions,
)

from . import plate


def test_glb_and_stl_meshes_agree_triangle_for_triangle() -> None:
    stl = decode_stl((plate.MAPS / "plate_a_analysis.stl").read_bytes())
    glb = decode_glb((plate.MAPS / "plate_a_analysis.glb").read_bytes())
    assert len(stl) == len(glb) == 9 * 1822
    assert max(abs(a - b) for a, b in zip(stl, glb, strict=True)) < 1e-6


def test_ascii_stl() -> None:
    text = (
        "solid t\nfacet normal 0 0 1\nouter loop\nvertex 0 0 0\nvertex 1 0 0\n"
        "vertex 0 1 0\nendloop\nendfacet\nendsolid t\n"
    )
    assert list(decode_stl(text.encode())) == [0, 0, 0, 1, 0, 0, 0, 1, 0]


def test_mesh_must_be_the_reports() -> None:
    r = plate.report()
    m = plate.mesh()
    m.check(r)
    with pytest.raises(EngineError) as e:
        m.check(replace(r, mesh_triangle_count=5))
    assert e.value.code == "mesh_mismatch"
    bad = Region(RegionIndex(0), "Plane", 1.0, 0, 1800, 1900)
    with pytest.raises(EngineError):
        list(m.triangles(bad))


def test_sampling_is_bounded_deterministic_and_area_weighted() -> None:
    r, m = plate.report(), plate.mesh()
    a = sample_regions(r, m)
    assert a == sample_regions(r, m)
    for region in r.regions:
        mine = [s for s in a if s.region == region.idx]
        assert 1 <= len(mine) <= 24
        assert sum(s.weight_mm2 for s in mine) == pytest.approx(
            region.area_mm2, rel=1e-6
        )
    small = sample_regions(r, m, max_total=63)
    assert {s.region for s in small} == {g.idx for g in r.regions}
    assert len(small) <= 63


def test_plate_a_live_probe_maps_every_region_to_one_face() -> None:
    samples, hits, faces = plate.live()
    assert faces.body_revision.startswith("95d5e7ba")
    matches = match_regions(plate.report(), samples, hits, faces)
    assert len(matches) == 21
    assert {m.region: m.face for m in matches} == plate.EXPECTED_FACE
    assert all(m.confidence == "high" for m in matches)
    links = matches.links()
    assert links.counts() == {"high": 21}
    for region, face in plate.EXPECTED_FACE.items():
        assert links.sources_of(face) == (region,)
        assert links.targets_of(region) == (face,)


def test_plate_a_analytic_probe_agrees_but_caps_at_medium() -> None:
    r, m, faces = plate.report(), plate.mesh(), plate.kit_faces()
    samples = sample_regions(r, m)
    hits = analytic_probe(faces, [s.point for s in samples])
    matches = match_regions(
        r, samples, hits, faces, method="analytic_probe", ceiling="medium"
    )
    assert {x.region: x.face for x in matches} == plate.EXPECTED_FACE
    assert {x.confidence for x in matches} == {"medium"}


def test_plate_a_recorded_facts_agree_with_the_ground_truth() -> None:
    """The expected map is consistent with the plan, report and bindings."""
    p = plate.plan()
    pocket = p.feature(FeatureTag(plate.POCKET)).region_idxs
    assert {plate.EXPECTED_FACE[i] for i in pocket} == set(range(2, 11))
    holes = {
        plate.EXPECTED_FACE[i]
        for t in plate.THROUGH_HOLES
        for i in p.feature(FeatureTag(t)).region_idxs
    }
    assert holes == {13, 14}
    blind = {
        plate.EXPECTED_FACE[i]
        for i in p.feature(FeatureTag(plate.BLIND_HOLE)).region_idxs
    }
    assert blind == {11, 12}
    faces = plate.kit_faces()
    for region in plate.report().regions:
        face = faces[plate.EXPECTED_FACE[region.idx]]
        assert face.surface_type == region.shape_kind.lower()
        assert region.area_mm2 == pytest.approx(face.area_mm2, rel=0.005)


# ------------------------------------------------------------- synthetic


def _plane(index: int, area: float = 100.0) -> Face:
    return Face(
        index=index,
        surface_type="plane",
        area_mm2=area,
        is_param_reversed=False,
        point=Vec3(0, 0, 0),
        normal_at_point=Vec3(0, 0, 1),
        loops=(),
        origin=Vec3(0, 0, 0),
        normal=Vec3(0, 0, 1),
    )


def _report(*regions: Region) -> Report:
    base = plate.report()
    return replace(base, regions=Records(regions, key=lambda g: g.idx, label="region"))


def _samples(region: int, n: int, weight: float = 10.0) -> list[RegionSample]:
    return [RegionSample(RegionIndex(region), Vec3(i, 0, 0), weight) for i in range(n)]


def test_one_face_split_into_regions_of_one_origin_is_high() -> None:
    faces = FaceSet("", "b", "r", (_plane(0, 100.0), _plane(1, 50.0)))
    rep = _report(
        Region(RegionIndex(0), "Plane", 60.0, 7),
        Region(RegionIndex(1), "Plane", 40.0, 7),
    )
    samples = _samples(0, 6) + _samples(1, 4)
    hits = [ProbeHit(0, 0.0)] * 10
    matches = match_regions(rep, samples, hits, faces)
    assert [m.face for m in matches] == [0, 0]
    assert {m.confidence for m in matches} == {"high"}
    assert any("split from one face" in n for n in matches[RegionIndex(0)].notes)
    links = matches.links()
    assert links.sources_of(0) == (RegionIndex(0), RegionIndex(1))


def test_regions_of_several_origins_on_one_face_are_medium() -> None:
    faces = FaceSet("", "b", "r", (_plane(0, 100.0),))
    rep = _report(
        Region(RegionIndex(0), "Plane", 60.0, 1),
        Region(RegionIndex(1), "Plane", 40.0, 2),
    )
    matches = match_regions(
        rep, _samples(0, 3) + _samples(1, 3), [ProbeHit(0, 0.0)] * 6, faces
    )
    assert {m.confidence for m in matches} == {"medium"}


def test_a_region_across_two_faces_is_ambiguous_with_both_candidates() -> None:
    faces = FaceSet("", "b", "r", (_plane(0, 50.0), _plane(1, 50.0)))
    rep = _report(Region(RegionIndex(0), "Plane", 100.0, 0))
    hits = [ProbeHit(0, 0.0)] * 5 + [ProbeHit(1, 0.0)] * 5
    [m] = match_regions(rep, _samples(0, 10), hits, faces)
    assert m.confidence == "ambiguous"
    assert set(m.faces) == {0, 1}
    assert m.face is None
    links = match_regions(rep, _samples(0, 10), hits, faces).links()
    assert {x.confidence for x in links.forward(RegionIndex(0))} == {"ambiguous"}


def test_an_unmatched_region_has_no_link_and_is_listed() -> None:
    faces = FaceSet("", "b", "r", (_plane(0),))
    rep = _report(
        Region(RegionIndex(0), "Plane", 100.0, 0),
        Region(RegionIndex(1), "Plane", 100.0, 1),
    )
    hits = [ProbeHit(0, 0.0)] * 3 + [ProbeHit(None, None)] * 3
    matches = match_regions(rep, _samples(0, 3) + _samples(1, 3), hits, faces)
    assert matches[RegionIndex(1)].confidence == "none"
    assert matches.links().unmatched_sources() == (RegionIndex(1),)


def test_shape_mismatch_and_far_samples_weaken_a_match() -> None:
    cyl = replace(_plane(0), surface_type="cylinder")
    faces = FaceSet("", "b", "r", (cyl,))
    rep = _report(Region(RegionIndex(0), "Plane", 100.0, 0))
    [m] = match_regions(rep, _samples(0, 4), [ProbeHit(0, 0.0)] * 4, faces)
    assert m.confidence == "low"
    faces = FaceSet("", "b", "r", (_plane(0),))
    [m] = match_regions(rep, _samples(0, 4), [ProbeHit(0, 0.3)] * 4, faces)
    assert m.confidence == "medium"


def test_area_disagreement_caps_at_medium() -> None:
    faces = FaceSet("", "b", "r", (_plane(0, 200.0),))
    rep = _report(Region(RegionIndex(0), "Plane", 100.0, 0))
    [m] = match_regions(rep, _samples(0, 4), [ProbeHit(0, 0.0)] * 4, faces)
    assert m.confidence == "medium"
    assert any("sum to" in n for n in m.notes)


def test_a_face_the_face_set_lacks_is_never_high() -> None:
    """A probe answer naming a face the set does not hold (another revision's)
    can be checked for neither shape nor area: it was linked at high."""
    faces = FaceSet("", "b", "r", (_plane(0, 100.0),))
    rep = _report(Region(RegionIndex(0), "Plane", 100.0, 0))
    [m] = match_regions(rep, _samples(0, 4), [ProbeHit(7, 0.0)] * 4, faces)
    assert m.faces == (7,)
    assert m.confidence == "low"
    assert any("not in the face set" in n for n in m.notes)
