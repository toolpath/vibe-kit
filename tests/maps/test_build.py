"""PartMaps on plate A: every map forward and reverse, evidence, staleness, storage."""

from __future__ import annotations

import json
from collections.abc import Hashable
from dataclasses import replace

import pytest

from camkit.engine import Action, Plan, Records, TrimmedFeature
from camkit.errors import CamKitError
from camkit.fusion.records import CamTree, SetupRecord
from camkit.geometry import RigidTransform, Vec3
from camkit.ids import (
    ActionId,
    FeatureTag,
    NativeOperationId,
    RegionIndex,
    ToolKey,
    ToolLibraryId,
)
from camkit.maps import (
    FeatureFaces,
    LinkMap,
    MapKeys,
    NativeRecord,
    PartMaps,
    ToolMatch,
    build_part_maps,
    match_regions,
)
from camkit.maps.persist import from_json, to_json
from camkit.workspace.tools import LibrarySnapshot, ToolBinding, bind_tool

from . import plate

FACING_ROUGH = ActionId("d1707c6d-9ffe-4aab-927c-2bca6d3b4c02")
ADAPTIVE = ActionId("46f397af-1b48-4516-810f-9cfd4d0d9e54")
FLOOR = ActionId("3ecc9cd0-d463-4957-84a8-57f497203e1f")
WALL = ActionId("dde439e6-70e1-44a9-94b0-b382811c2989")
DRILL_6 = ActionId("dab6f49d-827b-4e64-b06e-196357f4cfad")
DRILL_5 = ActionId("e68cfbdd-8062-4a9e-a6b0-731aae7a4460")
ENDMILL = ToolKey("f16fc51603b85bc2")
DRILL_6_KEY = ToolKey("9febe7b3dc4b2837")
GUID_DRILL_6 = "112b2bd8-b91c-5e06-ad8c-77af020ab65a"
GUID_ENDMILL = "9a6853dc-022b-59c7-a831-9606b303068e"
MOVED = RigidTransform.from_matrix4(
    (1, 0, 0, 100.0, 0, 1, 0, 0.0, 0, 0, 1, 5.0, 0, 0, 0, 1)
)


def keys(**changes: object) -> MapKeys:
    base = MapKeys(
        occurrence_path="",
        body_revision="95d5e7ba-7330-4f09-a036-15282ebbc8e4",
        placement="identity",
        report_id="93fde222-7337-4334-b74c-8fe1a864c194",
        preparation_id="c21fdbd2887ebd6c",
        kernel_version="0.36.0",
        plan_id="71dc3d2f-621b-50fd-8741-8ab28bdcb75a",
        mesh_sha256="m",
        library_sha256=None,
        document_tools_sha256=None,
        cam_export_sha256=None,
        operations_sha256=None,
        plan_sha256="plan",
        region_method="kit_probe",
    )
    return replace(base, **changes)  # type: ignore[arg-type]


def tool_matches(
    plan: Plan, document_bytes: bytes = plate.LIBRARY_BYTES
) -> list[ToolMatch]:
    snap = LibrarySnapshot.of(plate.LIBRARY_BYTES, ToolLibraryId(plate.LIBRARY_ID))
    doc = plate.document_library(document_bytes)
    out = []
    for t in plan.tools:
        got = bind_tool(t, snap, doc)
        out.append(
            ToolMatch(t.key, got.document_index, None)
            if isinstance(got, ToolBinding)
            else ToolMatch(t.key, None, got.code, got.message)
        )
    return out


def cam_tree(plan: Plan, document_bytes: bytes = plate.LIBRARY_BYTES) -> CamTree:
    doc = plate.document_library(document_bytes)

    def tool(index: int) -> dict[str, object]:
        t = doc.tools[index]
        return {
            "description": t.description,
            "number": t.number,
            "type": t.type,
            "diameter_mm": t.diameter_mm,
            "guid": t.guid,
            "json_sha256": doc.entry_sha256(index),
        }

    def node(
        n: int,
        kind: str,
        name: str,
        setup: int | None,
        attrs: dict[str, str],
        t: int | None,
    ) -> dict[str, object]:
        state = {"is_suppressed": False}
        return {
            "kind": kind,
            "operation_id": n,
            "name": name,
            "path": name if setup is None else f"S / {name}",
            "order": len(rows),
            "setup_id": setup,
            "setup_name": None if setup is None else "S",
            "strategy": None if kind == "setup" else "adaptive2d",
            "tool": None if t is None else tool(t),
            "state": state,
            "attributes": attrs,
        }

    pid = str(plan.plan_id)
    rows: list[dict[str, object]] = []
    rows.append(
        node(
            2,
            "setup",
            "S",
            None,
            {"logical_id": f"{pid}/setup/0", "workspace_id": "w"},
            None,
        )
    )
    rows.append(
        node(
            3,
            "operation",
            "adaptive",
            2,
            {"logical_id": f"{pid}/setup/0/{ADAPTIVE}", "workspace_id": "w"},
            4,
        )
    )
    rows.append(node(5, "operation", "drill by hand", 2, {}, 1))
    rows.append(node(6, "operation", "endmill by hand", 2, {}, 4))
    rows.append(
        node(
            7,
            "operation",
            "other plan",
            2,
            {"logical_id": f"other/setup/0/{ADAPTIVE}", "workspace_id": "w"},
            4,
        )
    )
    return CamTree.decode_pages(
        [{"session_handle": "s", "total": len(rows), "nodes": rows}]
    )


def build(
    plan: Plan | None = None,
    *,
    placement: RigidTransform | None = None,
    export: bool = True,
    bindings: tuple[FeatureFaces, ...] = (),
    document_bytes: bytes = plate.LIBRARY_BYTES,
    natives: tuple[NativeRecord, ...] = (),
    setups: tuple[SetupRecord, ...] = (),
) -> PartMaps:
    r = plate.report()
    p = plan or plate.plan(r)
    samples, hits, faces = plate.live()
    regions = match_regions(r, samples, hits, faces)
    return build_part_maps(
        keys=keys(),
        report=r,
        plan=p,
        faces=faces,
        regions=regions,
        placement=placement or RigidTransform.identity(),
        export=plate.export() if export else None,
        bindings=bindings,
        tool_matches=tool_matches(p, document_bytes),
        document_tools=plate.document_library(document_bytes),
        cam_tree=cam_tree(p, document_bytes),
        fusion_setups=setups,
        natives=natives,
        workspace_id="w",
    )


@pytest.fixture(scope="module")
def maps() -> PartMaps:
    return build()


def test_features_regions_and_faces_both_ways(maps: PartMaps) -> None:
    pocket = FeatureTag(plate.POCKET)
    assert set(maps.feature_regions.targets_of(pocket)) == {
        RegionIndex(i) for i in range(10, 19)
    }
    assert set(maps.feature_faces.targets_of(pocket)) == set(range(2, 11))
    assert {x.confidence for x in maps.feature_faces.forward(pocket)} == {"high"}
    # face 10 (the pocket floor) -> its region, feature and the actions on it
    assert maps.region_faces.sources_of(10) == (RegionIndex(10),)
    assert pocket in maps.feature_faces.sources_of(10)
    on_floor = set(maps.action_faces.sources_of(10))
    assert {ADAPTIVE, FLOOR, WALL} <= on_floor
    # through holes: both tags hold regions 6 and 7 -> faces 14 and 13
    assert set(maps.action_faces.targets_of(DRILL_6)) == {13, 14}
    assert set(maps.action_faces.targets_of(DRILL_5)) == {11, 12}
    # the facing actions hold the top (region 1 -> face 19)
    assert maps.action_faces.targets_of(FACING_ROUGH) == (19,)


def _inverse_holds[S: Hashable, T: Hashable](m: LinkMap[S, T]) -> None:
    inverse = m.inverse()
    forward = {(x.source, x.target, x.confidence) for x in m}
    backward = {(x.target, x.source, x.confidence) for x in inverse}
    assert forward == backward
    for x in m:
        assert x in m.reverse(x.target)
        assert any(y.target == x.source for y in inverse.forward(x.target))


def test_reverse_is_the_exact_inverse_of_forward(maps: PartMaps) -> None:
    _inverse_holds(maps.feature_regions)
    _inverse_holds(maps.action_features)
    _inverse_holds(maps.action_tools)
    _inverse_holds(maps.region_faces)
    _inverse_holds(maps.tool_document)
    exact = [x for x in maps.feature_regions if x.confidence == "exact"]
    assert exact and all(
        x.source in maps.feature_regions.sources_of(x.target, "exact") for x in exact
    )


def test_sheets_are_high_evidence_for_the_pocket_actions(maps: PartMaps) -> None:
    for action in (ADAPTIVE, FLOOR, WALL):
        links = maps.action_faces.forward(action)
        assert {x.target for x in links} == set(range(2, 11))
        assert all("sheet_geometry" in x.methods for x in links)
        assert {x.confidence for x in links} == {"high"}
    # without the export only the union of feature regions (medium) remains
    bare = build(export=False)
    assert {x.confidence for x in bare.action_faces.forward(ADAPTIVE)} == {"medium"}
    assert any("cam_export" in m for m in bare.missing)


def test_face_view_answers_what_machines_a_face(maps: PartMaps) -> None:
    v = maps.face(10)
    assert v.ids("region") == ("10",)
    assert plate.POCKET in v.ids("feature")
    assert {str(ADAPTIVE), str(FLOOR), str(WALL)} <= set(v.ids("action"))
    assert "3" in v.ids("operation")  # the owned adaptive operation
    assert any(s.endswith("machined_faces/0") for s in v.ids("support"))
    text = v.summary()
    assert "face 10 (plane" in text and "AdaptiveRough" in text
    assert json.loads(json.dumps(v.to_json()))["subject"].startswith("face 10")


def test_binder_evidence_layers_on_top(maps: PartMaps) -> None:
    bound = FeatureFaces(
        FeatureTag(plate.POCKET), tuple(range(2, 11)), "bound", "pockets"
    )
    m = build(bindings=(bound,))
    for x in m.feature_faces.forward(FeatureTag(plate.POCKET)):
        assert set(x.methods) == {"composed", "datasheet_binding"}
    walls_only = FeatureFaces(FeatureTag(plate.BLIND_HOLE), (11,), "bound", "holes")
    m = build(bindings=(walls_only,))
    [x] = [
        y
        for y in m.feature_faces.forward(FeatureTag(plate.BLIND_HOLE))
        if y.target == 11
    ]
    assert "subset" in x.evidence[-1].note or "subset" in x.evidence[0].note
    assert not any("disagrees" in n for n in m.notes)
    wrong = FeatureFaces(FeatureTag(plate.BLIND_HOLE), (3,), "bound", "holes")
    m = build(bindings=(wrong,))
    assert any("binder faces [3] disagrees" in n for n in m.notes)


def test_trimmed_features_map_through_their_regions() -> None:
    p = plate.plan()
    trimmed = TrimmedFeature(
        FeatureTag("feedface"),
        "wall",
        Vec3(0, 0, 1),
        (RegionIndex(11), RegionIndex(12)),
        FeatureTag(plate.POCKET),
    )
    setup = p.setups.at(0)
    extra = Action(
        ActionId("trim-1"),
        7,
        0,
        "Finish",
        "t",
        (FeatureTag("feedface"),),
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
    p = replace(
        p,
        setups=Records([setup], key=lambda s: s.idx, label="setup"),
        trimmed_features=Records(
            [trimmed], key=lambda t: t.tag, label="trimmed feature"
        ),
    )
    m = build(p)
    assert set(m.feature_faces.targets_of(FeatureTag("feedface"))) == {9, 8}
    assert set(m.action_faces.targets_of(ActionId("trim-1"))) == {9, 8}
    assert "trimmed" in m.feature(FeatureTag("feedface")).subject


def test_tools_forward_and_reverse_with_fusion_drift(maps: PartMaps) -> None:
    [entry] = maps.tool_entries.forward(DRILL_6_KEY)
    assert (entry.target.entry, entry.target.guid, entry.confidence) == (
        1,
        GUID_DRILL_6,
        "exact",
    )
    [doc] = maps.tool_document.forward(DRILL_6_KEY)
    assert (doc.target.index, doc.confidence) == (1, "exact")
    v = maps.tool(GUID_ENDMILL)  # reverse: a Fusion tool to plan keys and actions
    assert v.ids("tool") == (str(ENDMILL),)
    assert {str(ADAPTIVE), str(FLOOR), str(WALL)} <= set(v.ids("action"))
    # Fusion rewrites tip-diameter and GRADE by itself: identity still holds
    data = json.loads(plate.LIBRARY_BYTES)
    for e in data["data"]:
        e.setdefault("geometry", {})["tip-diameter"] = 0
        e["GRADE"] = "Mill Generic"
    drifted = build(document_bytes=json.dumps(data).encode())
    assert {x.confidence for x in drifted.tool_document} == {"exact"}
    # a real change (diameter) leaves a low, GUID-only candidate
    data["data"][1]["geometry"]["DC"] = 6.5
    changed = build(document_bytes=json.dumps(data).encode())
    [doc] = changed.tool_document.forward(DRILL_6_KEY)
    assert doc.confidence == "low" and "tool_changed" in doc.evidence[0].note


def test_operations_by_ownership_record_and_tool(maps: PartMaps) -> None:
    [owned] = maps.action_operations.forward(ADAPTIVE)
    assert (owned.target, owned.confidence, owned.methods) == (
        3,
        "exact",
        ("ownership",),
    )
    assert maps.operation(7).ids("action") == ()  # another plan's marker
    assert maps.operation(7).ids("tool") == (str(ENDMILL),)
    assert maps.setup_setups.targets_of(0) == (2,)
    [hand] = maps.action_operations.reverse(NativeOperationId(5))
    assert (hand.source, hand.confidence) == (DRILL_6, "low")
    endmill = maps.action_operations.reverse(NativeOperationId(6))
    # the four endmill actions not already realized by an owned operation
    assert len(endmill) == 4 and {x.confidence for x in endmill} == {"ambiguous"}
    assert ADAPTIVE not in {x.source for x in endmill}
    rec = NativeRecord(str(plate.plan().plan_id), 0, str(DRILL_5), (99,), "applied")
    m = build(natives=(rec,))
    [gone] = m.action_operations.forward(DRILL_5)
    assert (gone.target, gone.confidence) == (99, "low")  # recorded, not in the tree
    assert maps.operation(3).ids("face")  # faces of the action it makes


def test_operations_of_re_minted_action_ids() -> None:
    """Plate A, observed: ops owned through action ids the plan no longer lists
    (re-minted by the toolpath calculation) match again by setup, tool and
    strategy, at medium."""
    p = plate.plan()
    tree = cam_tree(p)
    pid = str(p.plan_id)
    rows = [
        {
            **_row(n),
            "attributes": {"logical_id": f"{pid}/setup/0/{old}", "workspace_id": "w"},
            "strategy": strategy,
        }
        for n, old, strategy in (
            (tree[5], "9d2bf0fb-d175-46f4-95ce-c9cf0499de18", "drill"),
            (tree[6], "0da4ed2a-1a52-4fd7-ac76-959deeb4d4be", "adaptive2d"),
        )
    ]
    rows = [_row(tree[2]), *rows]
    for i, r in enumerate(rows):
        r["order"] = i
    m = build_part_maps(
        keys=keys(),
        report=p.report,
        plan=p,
        regions=match_regions(p.report, *plate.live()),
        tool_matches=tool_matches(p),
        document_tools=plate.document_library(),
        cam_tree=CamTree.decode_pages(
            [{"session_handle": "s", "total": 3, "nodes": rows}]
        ),
        workspace_id="w",
    )
    [drill] = m.action_operations.reverse(NativeOperationId(5))
    assert (drill.source, drill.confidence) == (DRILL_6, "medium")
    [adaptive] = m.action_operations.reverse(NativeOperationId(6))
    assert (adaptive.source, adaptive.confidence) == (ADAPTIVE, "medium")
    assert "strategy adaptive2d" in adaptive.evidence[0].note
    assert any("re-minted" in n for n in m.notes)


def _row(n: object) -> dict[str, object]:
    from camkit.fusion.records import CamNode

    assert isinstance(n, CamNode)
    return {
        "kind": n.kind,
        "operation_id": n.operation_id,
        "name": n.name,
        "path": n.path,
        "order": n.order,
        "setup_id": n.setup_id,
        "setup_name": n.setup_name,
        "strategy": n.strategy,
        "tool": None
        if n.tool is None
        else {
            "description": n.tool.description,
            "number": n.tool.number,
            "type": n.tool.type,
            "diameter_mm": n.tool.diameter_mm,
            "guid": n.tool.guid,
            "json_sha256": n.tool.json_sha256,
        },
        "state": dict(n.state),
        "attributes": dict(n.attributes),
    }


def test_unmarked_setup_by_direction() -> None:
    raw = json.loads((plate.PLATE / "setup_read.json").read_text())
    raw["setup_id"] = 40
    raw["attributes"] = {}
    rec = SetupRecord.decode(raw, "setup")
    m = build(setups=(rec,))
    links = m.setup_setups.forward(0)
    assert {(x.target, x.methods[0]) for x in links} >= {(40, "direction")}


def test_support_geometry_in_world_space() -> None:
    m = build(placement=MOVED)
    items = m.support.of(ADAPTIVE)
    kinds = {s.kind for s in items}
    assert {"tool_axis", "wcs", "stock_box", "containment", "machined_faces"} <= kinds
    [wcs] = [s for s in items if s.kind == "wcs"]
    assert wcs.frame_world is not None and wcs.frame_world.origin == Vec3(
        100.0, 0.0, 5.0
    )
    [box] = [s for s in items if s.kind == "stock_box"]
    assert len(box.points_world) == 8 and min(p.x for p in box.points_world) > 70
    [faces] = [s for s in items if s.kind == "machined_faces"]
    assert faces.faces == tuple(range(2, 11)) and faces.evidence.confidence == "high"
    [cont] = [s for s in items if s.kind == "containment"]
    assert cont.closed and len(cont.points_world) >= 100
    assert all(s.support_id.startswith(f"{m.keys.plan_id}/{ADAPTIVE}/") for s in items)
    drills = [s for s in m.support.of(DRILL_6) if s.kind == "holes"]
    assert len(drills) == 2 and all(len(s.points_world) == 2 for s in drills)


def test_stale_keys_are_refused(maps: PartMaps) -> None:
    assert maps.stale(keys()) == ()
    assert maps.require_fresh(keys()) is maps
    newer = keys(body_revision="other", plan_id="p2")
    assert maps.stale(newer) == ("body_revision", "plan_id")
    with pytest.raises(CamKitError) as e:
        maps.require_fresh(newer)
    assert e.value.code == "stale_map"
    assert keys().digest() != newer.digest()
    assert keys().region_digest() == keys(plan_id="p2").region_digest()
    assert keys().region_digest() != keys(body_revision="x").region_digest()


def test_storage_round_trip(maps: PartMaps) -> None:
    again = from_json(json.loads(json.dumps(to_json(maps))))
    assert again.summary() == maps.summary()
    assert again.face(10) == maps.face(10)
    assert again.action(str(ADAPTIVE)) == maps.action(str(ADAPTIVE))
    assert again.tool(GUID_ENDMILL) == maps.tool(GUID_ENDMILL)
    assert len(again.support) == len(maps.support)
    assert again.keys == maps.keys


def test_unknown_ids_never_raise(maps: PartMaps) -> None:
    assert maps.region(999).related == ()
    assert maps.face(999).related == ()
    assert maps.feature("nope").related == ()
    assert maps.action("nope").related == ()
    assert maps.operation(12345).related == ()
    assert maps.tool("nope").related == ()
    assert "21 regions (21 high)" in maps.summary()


def test_a_same_tool_operation_of_another_strategy_is_not_medium() -> None:
    """An operation owned through a re-minted action id, with the 6 mm drill's
    tool but an adaptive strategy, had one candidate (the drill action) and was
    linked at medium without its strategy being checked."""
    p = plate.plan()
    tree = cam_tree(p)
    pid = str(p.plan_id)
    rows = [
        _row(tree[2]),
        {
            **_row(tree[5]),
            "attributes": {
                "logical_id": f"{pid}/setup/0/9d2bf0fb-d175-46f4-95ce-c9cf0499de18",
                "workspace_id": "w",
            },
            "strategy": "adaptive2d",
        },
    ]
    for i, r in enumerate(rows):
        r["order"] = i
    m = build_part_maps(
        keys=keys(),
        report=p.report,
        plan=p,
        regions=match_regions(p.report, *plate.live()),
        tool_matches=tool_matches(p),
        document_tools=plate.document_library(),
        cam_tree=CamTree.decode_pages(
            [{"session_handle": "s", "total": 2, "nodes": rows}]
        ),
        workspace_id="w",
    )
    [link] = m.action_operations.reverse(NativeOperationId(5))
    assert (link.source, link.confidence) == (DRILL_6, "low")
    assert "fits no intent" in link.evidence[0].note


# Plate A as placed live: turned 90 deg about world X, moved (40, 15, 30)
# (``placed_drill_readback.json``, the setup Fusion made of it).
PLACED = RigidTransform.from_matrix4(
    (1, 0, 0, 40.0, 0, 0, -1, 15.0, 0, 1, 0, 30.0, 0, 0, 0, 1)
)


def test_support_geometry_and_setups_on_the_placed_plate() -> None:
    from camkit.fusion.records import OperationList

    raw = json.loads((plate.PLATE / "placed_drill_readback.json").read_text())
    read_back = next(iter(OperationList.decode(raw))).setup
    assert read_back is not None
    # Unmarked (the fixture tree owns setup 2 already).
    fusion_setup = replace(read_back, setup_id=NativeOperationId(40))
    m = build(placement=PLACED, setups=(fusion_setup,))
    items = m.support.of(ADAPTIVE)
    [wcs] = [s for s in items if s.kind == "wcs"]
    assert wcs.frame_world is not None
    # Part +Z is world -Y on the placed plate, as Fusion's own setup reads it.
    assert wcs.frame_world.z_axis.angle_deg_to(fusion_setup.wcs_z_axis) < 1e-6
    assert wcs.frame_world.x_axis.angle_deg_to(fusion_setup.wcs_x_axis) < 1e-6
    assert wcs.frame_world.origin.distance_to(Vec3(40, 15, 30)) < 1e-9
    [axis] = [s for s in items if s.kind == "tool_axis"]
    assert axis.direction_world is not None
    assert axis.direction_world.angle_deg_to(Vec3(0, -1, 0)) < 1e-6
    # The stock box lands on Fusion's own world box of the stock.
    [box] = [s for s in items if s.kind == "stock_box"]
    lo = Vec3(
        *(min(c) for c in zip(*(p.as_tuple() for p in box.points_world), strict=True))
    )
    hi = Vec3(
        *(max(c) for c in zip(*(p.as_tuple() for p in box.points_world), strict=True))
    )
    assert fusion_setup.stock_lower is not None and fusion_setup.stock_upper is not None
    assert lo.distance_to(fusion_setup.stock_lower) < 1e-6
    assert hi.distance_to(fusion_setup.stock_upper) < 1e-6
    # A hole runs down the part's -Z: world +Y on the placed plate.
    [hole, *_] = [s for s in m.support.of(DRILL_6) if s.kind == "holes"]
    top, bottom = hole.points_world
    assert (bottom - top).normalized().angle_deg_to(Vec3(0, 1, 0)) < 1e-6
    # The unmarked Fusion setup joins plan setup 0 by its turned direction.
    assert {(x.target, x.methods[0]) for x in m.setup_setups.forward(0)} >= {
        (fusion_setup.setup_id, "direction")
    }
    unplaced = build(setups=(fusion_setup,))
    assert fusion_setup.setup_id not in unplaced.setup_setups.targets_of(0, "ambiguous")


def test_a_copied_tool_sharing_a_guid_is_never_bound_above_ambiguous() -> None:
    data = json.loads(plate.LIBRARY_BYTES)
    copy = json.loads(json.dumps(data["data"][4]))  # the endmill, GUID kept
    copy["geometry"]["DC"] = 12.0
    data["data"].append(copy)
    m = build(document_bytes=json.dumps(data).encode())
    links = m.tool_document.forward(ENDMILL)
    assert {x.target.index for x in links} == {4, len(data["data"]) - 1}
    assert {x.confidence for x in links} == {"ambiguous"}
    assert {x.confidence for x in m.tool_operations.forward(ENDMILL)} <= {"ambiguous"}


@pytest.mark.parametrize("seed", range(5))
def test_random_link_maps_answer_both_ways_and_survive_storage(seed: int) -> None:
    """Property: every link is found from both ends at its confidence, the
    inverse holds the same links, and storage keeps them."""
    import random

    from camkit.maps.evidence import CONFIDENCES, Evidence, Link
    from camkit.maps.persist import _map, _map_of, _str_key

    rng = random.Random(seed)
    sources = [f"s{i}" for i in range(rng.randint(1, 12))]
    links = [
        Link(
            rng.choice(sources),
            rng.randint(0, 20),
            tuple(
                Evidence.of(
                    "composed", rng.choice(CONFIDENCES), f"n{k}", d=rng.random()
                )
                for k in range(rng.randint(1, 3))
            ),
        )
        for _ in range(rng.randint(0, 40))
    ]
    m = LinkMap(links, label="random", sources=sources)
    for x in links:
        best = min((e.confidence for e in x.evidence), key=CONFIDENCES.index)
        forward = {y.target: y for y in m.forward(x.source)}
        assert x.target in forward
        assert CONFIDENCES.index(forward[x.target].confidence) <= CONFIDENCES.index(
            best
        )
        assert x.source in {y.source for y in m.reverse(x.target)}
    _inverse_holds(m)
    stored = _map_of(
        json.loads(json.dumps(_map(m, _str_key, lambda t: t))),
        "m",
        lambda v, p: str(v),
        lambda v, p: int(str(v)),
    )
    assert {(x.source, x.target, x.confidence) for x in stored} == {
        (x.source, x.target, x.confidence) for x in m
    }
    assert stored.unmatched_sources() == m.unmatched_sources()


def test_an_unreadable_sheet_costs_its_own_links_not_the_maps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sheet the STEP reader cannot follow raised out of the whole build."""
    real = plate.export()
    broken = replace(real, entries={**real.entries, "surfaces/1.step": b"garbage"})
    monkeypatch.setattr(plate, "export", lambda: broken)
    m = build()
    [sheet] = [s for s in m.support.of(ADAPTIVE) if s.kind == "machined_faces"]
    assert sheet.faces == () and sheet.evidence.confidence == "none"
    assert "sheet unreadable" in sheet.evidence.note
    # The union of the pocket's regions still joins the action to its faces.
    assert set(m.action_faces.targets_of(ADAPTIVE)) == set(range(2, 11))
    assert {x.confidence for x in m.action_faces.forward(ADAPTIVE)} == {"medium"}
