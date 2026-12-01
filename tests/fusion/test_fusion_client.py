"""The public Fusion client decodes typed records from the host payloads."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from fusion_fakes import FakeHost, error, ok

from camkit.errors import FusionError, InvalidInput
from camkit.fusion import Fusion, document_handle
from camkit.geometry import Vec3
from camkit.ids import InstanceId

ROTATED = [
    0.0,
    -1.0,
    0.0,
    10.0,
    1.0,
    0.0,
    0.0,
    20.0,
    0.0,
    0.0,
    1.0,
    5.0,
    0.0,
    0.0,
    0.0,
    1.0,
]
SESSION = "session:" + "ab" * 16


def _target(path: str) -> dict[str, object]:
    return {
        "occurrence_path": path,
        "is_root": path == "",
        "component_name": "Plate",
        "body_name": "Body1",
        "body_revision": "rev-1",
        "transform_mm": ROTATED,
    }


def _document() -> dict[str, object]:
    return {
        "name": "Plate v3",
        "session_handle": SESSION,
        "is_saved": True,
        "is_modified": False,
        "data_file": {
            "id": "urn:adsk.wipprod:dm.lineage:x",
            "version_id": "v",
            "version_number": 3,
        },
    }


def _context(args: dict[str, object]) -> dict[str, object]:
    return ok(
        {
            "document": _document(),
            "has_cam": True,
            "workspace_id": "FusionSolidEnvironment",
            "selection": {
                "count": 1,
                "items": [{"object_type": "x", "occurrence_path": "Plate:1"}],
                "truncated": False,
            },
            "targets": [_target("Plate:1")],
            "targets_total": 1,
            "targets_truncated": False,
            "occurrence_walk_complete": True,
            "default_target": "Plate:1",
            "default_reason": "selected eligible occurrence",
        }
    )


def _face(i: int) -> dict[str, object]:
    edge = {
        "curve_type": "circle",
        "start_mm": [1.0, 0.0, 0.0],
        "end_mm": [1.0, 0.0, 0.0],
        "circle": {
            "center_mm": [0.0, 0.0, 0.0],
            "normal": [0.0, 0.0, 1.0],
            "radius_mm": 1.0,
        },
        "length_mm": 6.283185307179586,
        "opposed_to_edge": False,
        "adjacent_face_index": (i + 1) % 3,
    }
    return {
        "face_index": i,
        "surface_type": "cylinder",
        "cylinder": {
            "origin_mm": [0.0, 0.0, 0.0],
            "axis": [0.0, 0.0, 1.0],
            "radius_mm": 2.5,
        },
        "area_mm2": 12.5,
        "is_param_reversed": True,
        "point_mm": [2.5, 0.0, 1.0],
        "normal_at_point": [-1.0, 0.0, 0.0],
        "loops": [{"is_outer": True, "edges": [edge]}],
    }


def _int(value: object) -> int:
    assert isinstance(value, int)
    return value


def _faces(args: dict[str, object]) -> dict[str, object]:
    offset, limit = _int(args["offset"]), min(_int(args["limit"]), 2)
    rows = [_face(i) for i in range(offset, min(3, offset + limit))]
    return ok(
        {
            "occurrence_path": args["target"],
            "body_name": "Body1",
            "body_revision": "rev-1",
            "total": 3,
            "offset": offset,
            "faces": rows,
        }
    )


LIBRARY = json.dumps(
    {
        "data": [
            {
                "guid": "g-1",
                "type": "flat end mill",
                "description": "6mm",
                "unit": "millimeters",
                "geometry": {"DC": 6},
                "post-process": {"number": 1},
            },
            {
                "guid": "g-2",
                "type": "drill",
                "description": "1/4",
                "unit": "inches",
                "geometry": {"DC": 0.25},
                "post-process": {"number": 2},
            },
        ]
    }
)


def _library(args: dict[str, object]) -> dict[str, object]:
    digest = hashlib.sha256(LIBRARY.encode()).hexdigest()
    return ok(
        {
            "source": args["source"],
            "url": args.get("url"),
            "tool_count": 2,
            "sha256": digest,
            "json": LIBRARY,
        }
    )


def _operations(args: dict[str, object]) -> dict[str, object]:
    row = {
        "operation_id": 7,
        "found": True,
        "name": "Drill1",
        "strategy": "drill",
        "setup_name": "Setup1",
        "setup_id": 3,
        "tool": {
            "description": "6mm",
            "number": 1,
            "type": "drill",
            "diameter_mm": 6.0,
            "guid": "g-1",
            "json_sha256": "d",
        },
        "preset_name": None,
        "parameters": {
            "tool_spindleSpeed": {
                "expression": "5000 rpm",
                "value": 5000.0,
                "value_type": 4,
                "is_editable": True,
            },
            "nope": {"missing": True},
        },
        "selected_faces": [
            {
                "occurrence_path": "Plate:1",
                "body_name": "Body1",
                "body_revision": "rev-1",
                "face_index": 4,
            }
        ],
        "selected_other_count": 0,
        "state": {"operation_state": 3, "has_toolpath": False},
        "attributes": {"logical_id": "L1"},
    }
    return ok({"operations": [row, {"operation_id": 99, "found": False}]})


@pytest.fixture
def host(tmp_path: Path) -> Iterator[FakeHost]:
    fake = FakeHost()
    fake.tools.update(
        kit_context=_context,
        kit_faces=_faces,
        kit_tool_library=_library,
        kit_operation_read=_operations,
    )
    fake.tools["kit_mark_owned"] = lambda args: ok(
        {"attributes": {k: str(v) for k, v in args.items() if k.endswith("_id")}}
    )
    fake.publish(tmp_path)
    yield fake
    fake.__exit__()  # also when a test never entered it


def test_context_capture_targets_and_handle(host: FakeHost, tmp_path: Path) -> None:
    with host, Fusion.connect(runtime_dir=tmp_path) as fusion:
        ctx = fusion.context()
    assert ctx.handle == f"{host.instance}/{SESSION}"
    assert (
        ctx.document.data_file is not None
        and ctx.document.data_file.version_number == 3
    )
    target = ctx.targets["Plate:1"]
    assert target.transform.point(Vec3(1, 0, 0)) == Vec3(10, 21, 5)
    assert ctx.default_target == "Plate:1"
    assert "1 [Plate:1]" in ctx.targets.summary()


def test_faces_reads_every_page(host: FakeHost, tmp_path: Path) -> None:
    with host, Fusion.connect(runtime_dir=tmp_path) as fusion:
        faces = fusion.faces("Plate:1", "rev-1")
    assert [f.index for f in faces] == [0, 1, 2]
    assert len([c for c in host.calls if c[0] == "kit_faces"]) == 2
    face = faces[1]
    assert face.radius_mm == 2.5 and face.axis == Vec3(0, 0, 1)
    edge = face.loops[0].edges[0]
    assert edge.radius_mm == 1.0 and edge.adjacent_face_index == 2
    assert faces.summary(limit=1).startswith(
        "faces of Plate:1/Body1: 3 [0:cylinder, ... 2 more]"
    )


def test_tool_library_bytes_and_summary(host: FakeHost, tmp_path: Path) -> None:
    with host, Fusion.connect(runtime_dir=tmp_path) as fusion:
        lib = fusion.document_tools()
    assert lib.json_bytes == LIBRARY.encode()
    assert lib["g-2"].diameter_mm == pytest.approx(6.35)
    assert [t.number for t in lib] == [1, 2]
    assert "LIBRARY" not in repr(lib) and "data" not in repr(lib)


def test_operation_read_back(host: FakeHost, tmp_path: Path) -> None:
    with host, Fusion.connect(runtime_dir=tmp_path) as fusion:
        ops = fusion.operations([7, 99], ["tool_spindleSpeed", "nope"])
    op = ops[7]
    assert ops.missing == (99,)
    assert (
        op.parameters["nope"].missing
        and op.parameters["tool_spindleSpeed"].value == 5000.0
    )
    assert op.selected_faces[0].face_index == 4 and op.attributes["logical_id"] == "L1"


def test_writes_pass_expect_document_and_refuse_foreign_handles(
    host: FakeHost, tmp_path: Path
) -> None:
    with host, Fusion.connect(runtime_dir=tmp_path) as fusion:
        handle = document_handle(fusion.instance_id, SESSION)
        attrs = fusion.mark_owned(
            7, workspace_id="w", logical_id="l", mutation_id="m", document=handle
        )
        assert attrs == {
            "operation_id": "7",
            "workspace_id": "w",
            "logical_id": "l",
            "mutation_id": "m",
        }
        assert host.calls[-1][1]["expect_document"] == SESSION
        other = document_handle(InstanceId("another-instance"), SESSION)
        with pytest.raises(FusionError) as e:
            fusion.call("cam_generate", {}, document=other)
        assert e.value.code == "stale_document"


def test_operation_read_asks_for_all_parameters_only_when_told(
    host: FakeHost, tmp_path: Path
) -> None:
    with host, Fusion.connect(runtime_dir=tmp_path) as fusion:
        fusion.operations([7])
        fusion.operations([7], all_parameters=True)
    reads = [args for name, args in host.calls if name == "kit_operation_read"]
    assert "all_parameters" not in reads[0]
    assert reads[1]["all_parameters"] is True


def test_arc_edge_keeps_its_mid_point() -> None:
    from camkit.fusion import Edge

    edge = Edge.decode(
        {
            "curve_type": "arc",
            "start_mm": [1.0, 0.0, 0.0],
            "end_mm": [0.0, 1.0, 0.0],
            "mid_mm": [0.7071, 0.7071, 0.0],
            "arc": {
                "center_mm": [0.0, 0.0, 0.0],
                "normal": [0.0, 0.0, 1.0],
                "radius_mm": 1.0,
                "start_mm": [1.0, 0.0, 0.0],
                "end_mm": [0.0, 1.0, 0.0],
            },
            "length_mm": 1.5707963,
            "opposed_to_edge": False,
            "adjacent_face_index": 1,
        },
        "edge",
    )
    assert edge.start == Vec3(1, 0, 0) and edge.end == Vec3(0, 1, 0)
    assert edge.mid == Vec3(0.7071, 0.7071, 0.0)


def _setup_reply(args: dict[str, object]) -> dict[str, object]:
    return ok(
        {
            "setup_id": 2,
            "name": args["name"],
            "wcs": {
                "matrix_mm": [1.0, 0, 0, 40, 0, 0, -1, 13, 0, 1, 0, 30, 0, 0, 0, 1],
                "origin_mm": [40.0, 13.0, 30.0],
                "x_axis": [1.0, 0.0, 0.0],
                "y_axis": [0.0, 0.0, 1.0],
                "z_axis": [0.0, -1.0, 0.0],
            },
            "stock": {
                "wcs_lower_mm": [-25.0, -20.0, -12.0],
                "wcs_upper_mm": [25.0, 20.0, 0.0],
                "world_lower_mm": [15.0, 13.0, 10.0],
                "world_upper_mm": [65.0, 25.0, 50.0],
            },
            "expressions": {"wcs_orientation_mode": "'axesZX'"},
            "models": [
                {
                    "occurrence_path": "Plate:1",
                    "body_name": "Body1",
                    "body_revision": "rev-1",
                }
            ],
            "origin_box_point": "top center",
            "orientation": {"z_from": {"kind": "face", "index": 10}},
        }
    )


def test_create_setup_sends_one_stock_box_and_reads_models(
    host: FakeHost, tmp_path: Path
) -> None:
    from camkit.errors import InvalidInput
    from camkit.geometry import Frame

    host.tools["kit_setup_create"] = _setup_reply
    wcs = Frame(Vec3(40, 13, 30), Vec3(1, 0, 0), Vec3(0, -1, 0))
    with host, Fusion.connect(runtime_dir=tmp_path) as fusion:
        target = fusion.context().targets["Plate:1"]
        handle = document_handle(fusion.instance_id, SESSION)
        setup = fusion.create_setup(
            "S",
            target,
            wcs=wcs,
            stock_wcs_lower=Vec3(-25, -20, -12),
            stock_wcs_upper=Vec3(25, 20, 0),
            document=handle,
        )
        fusion.create_setup(
            "S",
            target,
            wcs=wcs,
            stock_lower=Vec3(15, 13, 10),
            stock_upper=Vec3(65, 25, 50),
            document=handle,
        )
        with pytest.raises(InvalidInput):
            fusion.create_setup(
                "S",
                target,
                wcs=wcs,
                stock_lower=Vec3(15, 13, 10),
                stock_wcs_upper=Vec3(25, 20, 0),
                document=handle,
            )
    sent = [args for name, args in host.calls if name == "kit_setup_create"]
    assert len(sent) == 2
    assert "stock_lower_mm" not in sent[0] and sent[0]["stock_wcs_lower_mm"] == [
        -25.0,
        -20.0,
        -12.0,
    ]
    assert "stock_wcs_lower_mm" not in sent[1] and sent[1]["stock_upper_mm"] == [
        65.0,
        25.0,
        50.0,
    ]
    assert setup.wcs_z_axis == Vec3(0, -1, 0)
    assert [m.occurrence_path for m in setup.models] == ["Plate:1"]
    assert setup.orientation == {"z_from": {"kind": "face", "index": 10}}


def _node(
    order: int, kind: str, oid: int, name: str, **extra: object
) -> dict[str, object]:
    setup = kind == "operation"
    return {
        "kind": kind,
        "order": order,
        "operation_id": oid,
        "name": name,
        "path": f"Setup1 / {name}" if setup else name,
        "setup_id": 2 if setup else None,
        "setup_name": "Setup1" if setup else None,
        "strategy": "drill" if setup else None,
        "tool": None,
        "state": {"is_suppressed": False},
        "attributes": {},
        **extra,
    }


TREE = [
    _node(0, "setup", 2, "Setup1", attributes={"workspace_id": "w"}),
    _node(1, "operation", 3, "Drill1", attributes={"workspace_id": "w"}),
    _node(2, "operation", 4, "Drill1", state={"operation_state": 2}),
]


def _tree_pages(totals: list[int], session: str = SESSION) -> FakeHost:
    def listing(args: dict[str, object]) -> dict[str, object]:
        offset, limit = _int(args["offset"]), min(_int(args["limit"]), 2)
        assert _int(args["limit"]) == 200
        end = min(len(TREE), offset + limit)
        return ok(
            {
                "session_handle": session,
                "total": totals.pop(0) if totals else len(TREE),
                "offset": offset,
                "next_offset": end if end < len(TREE) else None,
                "nodes": TREE[offset:end],
            }
        )

    fake = FakeHost()
    fake.tools.update(kit_operation_list=listing)
    return fake


def test_operation_list_reads_every_page_with_ids(tmp_path: Path) -> None:
    host = _tree_pages([])
    host.publish(tmp_path)
    with host, Fusion.connect(runtime_dir=tmp_path) as fusion:
        handle = document_handle(fusion.instance_id, SESSION)
        tree = fusion.operation_list(document=handle)
    assert len([c for c in host.calls if c[0] == "kit_operation_list"]) == 2
    assert [n.operation_id for n in tree] == [2, 3, 4]
    assert [n.operation_id for n in tree.named("Drill1")] == [3, 4]
    assert [n.operation_id for n in tree.operations(2)] == [3, 4]
    assert tree[3].marked and not tree[4].marked and tree[4].is_suppressed
    assert [n.operation_id for n in tree.unmarked()] == [4]
    assert tree.at("Setup1 / Drill1") == (tree[3], tree[4])
    assert tree.summary(limit=1) == (
        "cam nodes (* kit-marked): 3 [setup:2:Setup1*, ... 2 more]"
    )


def test_operation_list_refuses_a_changed_or_foreign_listing(tmp_path: Path) -> None:
    host = _tree_pages([3, 4])
    host.publish(tmp_path)
    with host, Fusion.connect(runtime_dir=tmp_path) as fusion:
        with pytest.raises(FusionError) as e:
            fusion.operation_list()
        assert e.value.code == "listing_changed"
        other = document_handle(fusion.instance_id, "session:" + "cd" * 16)
        with pytest.raises(FusionError) as e:
            fusion.operation_list(document=other)
        assert e.value.code == "stale_document"


def _setup_payload(setup_id: int) -> dict[str, object]:
    return {
        "setup_id": setup_id,
        "name": "Setup1",
        "wcs": {
            "origin_mm": [40.0, 13.0, 30.0],
            "x_axis": [1.0, 0.0, 0.0],
            "y_axis": [0.0, 0.0, 1.0],
            "z_axis": [0.0, -1.0, 0.0],
            "matrix_mm": [1, 0, 0, 40, 0, 0, -1, 13, 0, 1, 0, 30, 0, 0, 0, 1],
        },
        "stock": {
            "wcs_lower_mm": [-25.0, -20.0, -12.0],
            "wcs_upper_mm": [25.0, 20.0, 0.0],
            "world_lower_mm": [15.0, 13.0, 10.0],
            "world_upper_mm": [65.0, 25.0, 50.0],
        },
        "expressions": {"job_stockMode": "'fixedbox'"},
        "models": [
            {
                "occurrence_path": "Plate:1",
                "body_name": "Body1",
                "body_revision": "rev-1",
            }
        ],
        "session_handle": SESSION,
        "stock_mode": "fixedbox",
        "has_machine": True,
        "machine": {"description": None, "vendor": "Haas", "model": "VF-2"},
        "is_active": True,
        "is_suppressed": False,
        "operation_ids": [3, 4],
        "attributes": {"workspace_id": "w"},
    }


def test_setup_by_id_or_name(host: FakeHost, tmp_path: Path) -> None:
    def read(args: dict[str, object]) -> dict[str, object]:
        if args.get("name") == "Twice":
            message = "2 setups are named 'Twice' (ids 2, 5); read one by setup_id."
            return error(
                message,
                {"error": message, "code": "ambiguous_name", "setup_ids": "2, 5"},
            )
        return ok(_setup_payload(_int(args.get("setup_id", 2))))

    host.tools["kit_setup_read"] = read
    with host, Fusion.connect(runtime_dir=tmp_path) as fusion:
        by_id = fusion.setup(2)
        by_name = fusion.setup("Setup1")
        with pytest.raises(FusionError) as e:
            fusion.setup("Twice")
        with pytest.raises(InvalidInput):
            fusion.setup(True)
    assert e.value.code == "ambiguous_name"
    assert e.value.details["setup_ids"] == "2, 5"
    assert [args for name, args in host.calls if name == "kit_setup_read"][:2] == [
        {"setup_id": 2},
        {"name": "Setup1"},
    ]
    assert by_id == by_name
    assert by_id.wcs.z_axis == Vec3(0.0, -1.0, 0.0)
    assert by_id.stock_lower == Vec3(15.0, 13.0, 10.0)
    assert by_id.operation_ids == (3, 4) and by_id.has_machine is True
    assert by_id.machine is not None and by_id.machine.vendor == "Haas"
    assert by_id.models[0].occurrence_path == "Plate:1"
    assert by_id.stock_mode == "fixedbox" and by_id.attributes == {"workspace_id": "w"}
    assert "2 ops" in by_id.summary() and "machine" in by_id.summary()
