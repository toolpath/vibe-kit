"""Region geometry and the regions nearest a point, from the analysis mesh.

The cube is vibe-kit's (``tests/test_region_mesh.py``): 10 mm on a side, two
triangles a face, regions -Z, +Z, -Y, +Y, -X, +X."""

from __future__ import annotations

from array import array
from collections.abc import Sequence

import pytest

from camkit.engine.mesh import AnalysisMesh
from camkit.engine.records import Region
from camkit.errors import EngineError
from camkit.geometry import Vec3
from camkit.ids import RegionIndex, ReportId
from camkit.maps.placement import RegionHit, nearest_regions, region_geometries

type Point = tuple[float, float, float]
type Quad = tuple[Point, Point, Point, Point]

S = 10.0
CUBE: list[Quad] = [
    ((0, 0, 0), (0, S, 0), (S, S, 0), (S, 0, 0)),
    ((0, 0, S), (S, 0, S), (S, S, S), (0, S, S)),
    ((0, 0, 0), (S, 0, 0), (S, 0, S), (0, 0, S)),
    ((0, S, 0), (0, S, S), (S, S, S), (S, S, 0)),
    ((0, 0, 0), (0, 0, S), (0, S, S), (0, S, 0)),
    ((S, 0, 0), (S, S, 0), (S, S, S), (S, 0, S)),
]


def mesh_of(faces: Sequence[Sequence[Quad]]) -> tuple[AnalysisMesh, list[Region]]:
    """A region per entry of ``faces``, each quad two triangles."""
    flat: list[float] = []
    regions: list[Region] = []
    start = 0
    for k, quads in enumerate(faces):
        for a, b, c, d in quads:
            for t in ((a, b, c), (a, c, d)):
                flat += [float(v) for p in t for v in p]
        end = start + 2 * len(quads)
        regions.append(Region(RegionIndex(k), "Plane", 0.0, k, start, end))
        start = end
    return AnalysisMesh(ReportId("r"), "stl", "0" * 64, array("d", flat)), regions


MESH, REGIONS = mesh_of([[q] for q in CUBE])


def nearest(
    point: Point, mesh: AnalysisMesh = MESH, regions: list[Region] = REGIONS
) -> tuple[RegionHit, ...]:
    return nearest_regions(mesh, regions, Vec3(*point))


def test_each_region_has_its_area_centroid_normal_and_box() -> None:
    g = region_geometries(MESH, REGIONS)
    top = g[RegionIndex(1)]
    assert top.area_mm2 == pytest.approx(100.0)
    assert top.centroid.as_tuple() == pytest.approx((5, 5, 10))
    assert top.normal == Vec3(0, 0, 1) and top.flatness == pytest.approx(1.0)
    assert (top.lower, top.upper) == (Vec3(0, 0, 10), Vec3(10, 10, 10))
    assert g[RegionIndex(4)].normal == Vec3(-1, 0, 0)


def test_a_point_on_the_surface_finds_its_region() -> None:
    assert (nearest((9, 1, 10))[0].region, nearest((9, 1, 10))[0].distance_mm) == (
        1,
        0.0,
    )
    assert nearest((10, 9, 0.5))[0].region == 5
    assert nearest((10, 9, 0.5))[0].distance_mm == pytest.approx(0.0)
    above = nearest((5, 5, 12))[0]
    assert above.region == 1 and above.distance_mm == pytest.approx(2.0)


def test_a_corner_names_its_three_regions_in_index_order() -> None:
    hits = nearest((10, 10, 10))
    assert [h.region for h in hits[:3]] == [1, 3, 5]
    assert [h.distance_mm for h in hits[:3]] == pytest.approx([0.0, 0.0, 0.0])
    assert len(hits) == 5


def test_the_centroid_distance_is_given_beside_the_surface_distance() -> None:
    hit = nearest((5, 5.2, 10))[0]
    assert hit.region == 1
    assert hit.distance_mm == pytest.approx(0.0)
    assert hit.centroid_distance_mm == pytest.approx(0.2)


def test_a_ring_is_found_by_its_surface_not_its_centroid() -> None:
    """A square ring on z 0 (its centroid in the hole) and a small square at z
    2 over its left side: a point on the ring is the ring's, though the
    square's centroid is the nearer."""
    ring: list[Quad] = [
        ((0, 0, 0), (10, 0, 0), (10, 3, 0), (0, 3, 0)),
        ((0, 7, 0), (10, 7, 0), (10, 10, 0), (0, 10, 0)),
        ((0, 3, 0), (3, 3, 0), (3, 7, 0), (0, 7, 0)),
        ((7, 3, 0), (10, 3, 0), (10, 7, 0), (7, 7, 0)),
    ]
    square: Quad = ((0, 4, 2), (2, 4, 2), (2, 6, 2), (0, 6, 2))
    mesh, regions = mesh_of([ring, [square]])
    g = region_geometries(mesh, regions)
    assert g[RegionIndex(0)].centroid.as_tuple() == pytest.approx((5, 5, 0))
    first, second = nearest((1, 5, 0), mesh, regions)
    assert (first.region, second.region) == (0, 1)
    assert (first.distance_mm, first.centroid_distance_mm) == pytest.approx((0, 4))
    assert (second.distance_mm, second.centroid_distance_mm) == pytest.approx((2, 2))


def test_a_region_without_triangles_is_left_out() -> None:
    empty = Region(RegionIndex(9), "Plane", 1.0, 9, 12, 12)
    regions = [*REGIONS, empty]
    assert RegionIndex(9) not in region_geometries(MESH, regions)
    assert 9 not in [
        h.region for h in nearest_regions(MESH, regions, Vec3(0, 0, 0), limit=10)
    ]


def test_a_region_outside_the_mesh_is_a_mesh_mismatch() -> None:
    far = Region(RegionIndex(9), "Plane", 1.0, 9, 12, 40)
    with pytest.raises(EngineError) as e:
        region_geometries(MESH, [*REGIONS, far])
    assert e.value.code == "mesh_mismatch"
