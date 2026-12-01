"""Typed, immutable records decoded from the Fusion add-in.

Lengths are mm. Transforms are rigid component-to-world maps with mm
translation. Collections give ``len()``, iteration, lookup by their stable ID and
a bounded ``summary(limit=10)``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from camkit._json import (
    JSONValue,
    arr,
    boolean,
    fingerprint,
    integer,
    items,
    number,
    obj,
    opt,
    sha256_hex,
    string,
    to_json_value,
)
from camkit._json import field as required
from camkit.errors import FusionError
from camkit.geometry import Frame, RigidTransform, Vec3
from camkit.ids import DataFileId, DocumentHandle, InstanceId, NativeOperationId


def _raw(value: object, path: str) -> object:
    return value


def _vec(value: object, path: str) -> Vec3:
    values = items(value, path, number)
    return Vec3.of(values, field=path)


def _matrix(value: object, path: str) -> tuple[float, ...]:
    values = items(value, path, number)
    if len(values) != 16:
        raise FusionError("host_error", f"{path}: expected 16 numbers")
    return values


def _summary(title: str, total: int, ids: Sequence[str], limit: int) -> str:
    shown = list(ids[: max(0, limit)])
    more = f", ... {total - len(shown)} more" if total > len(shown) else ""
    return f"{title}: {total} [{', '.join(shown)}{more}]"


def document_handle(instance: InstanceId, session_handle: str) -> DocumentHandle:
    """The public handle binding one add-in instance and its session document."""
    return DocumentHandle(f"{instance}/{session_handle}")


def split_document_handle(handle: str) -> tuple[InstanceId, str]:
    """``(instance id, session handle)`` of a :func:`document_handle`."""
    instance, sep, session = handle.partition("/")
    if not sep or not instance or not session.startswith("session:"):
        raise FusionError("stale_document", f"Not a Fusion document handle: {handle!r}")
    return InstanceId(instance), session


# -- document context -------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DataFileRef:
    """A saved document's lineage id and version."""

    id: DataFileId
    version_id: str
    version_number: int

    @classmethod
    def decode(cls, value: object, path: str) -> DataFileRef:
        d = obj(value, path)
        return cls(
            DataFileId(required(d, "id", path, string)),
            required(d, "version_id", path, string),
            required(d, "version_number", path, integer),
        )


@dataclass(frozen=True, slots=True)
class DocumentRef:
    """The identity of the document a call read or acted on."""

    handle: DocumentHandle
    session_handle: str
    name: str
    is_saved: bool
    is_modified: bool
    data_file: DataFileRef | None

    @classmethod
    def decode(cls, instance: InstanceId, value: object, path: str) -> DocumentRef:
        d = obj(value, path)
        session = required(d, "session_handle", path, string)
        return cls(
            handle=document_handle(instance, session),
            session_handle=session,
            name=required(d, "name", path, string),
            is_saved=required(d, "is_saved", path, boolean),
            is_modified=required(d, "is_modified", path, boolean),
            data_file=opt(d, "data_file", path, DataFileRef.decode),
        )


@dataclass(frozen=True, slots=True)
class CaptureTarget:
    """A leaf occurrence with one solid body, or a single-solid root ('' path)."""

    occurrence_path: str
    is_root: bool
    component_name: str
    body_name: str
    body_revision: str
    transform_mm: tuple[float, ...] = field(repr=False)
    """Row-major 4x4 component-to-world matrix, translation in mm."""

    @property
    def transform(self) -> RigidTransform:
        """Component (part) space to world space."""
        return RigidTransform.from_matrix4(self.transform_mm)

    @classmethod
    def decode(cls, value: object, path: str) -> CaptureTarget:
        d = obj(value, path)
        return cls(
            occurrence_path=required(d, "occurrence_path", path, string),
            is_root=required(d, "is_root", path, boolean),
            component_name=required(d, "component_name", path, string),
            body_name=required(d, "body_name", path, string),
            body_revision=required(d, "body_revision", path, string),
            transform_mm=required(d, "transform_mm", path, _matrix),
        )


@dataclass(frozen=True, slots=True)
class TargetList:
    """Eligible capture targets, keyed by occurrence path."""

    items: tuple[CaptureTarget, ...]
    total: int
    truncated: bool

    def __len__(self) -> int:
        return len(self.items)

    def __iter__(self) -> Iterator[CaptureTarget]:
        return iter(self.items)

    def __getitem__(self, occurrence_path: str) -> CaptureTarget:
        for t in self.items:
            if t.occurrence_path == occurrence_path:
                return t
        raise KeyError(occurrence_path)

    def summary(self, limit: int = 10) -> str:
        ids = [t.occurrence_path or "<root>" for t in self.items]
        return _summary("targets", self.total, ids, limit)


@dataclass(frozen=True, slots=True)
class SelectionSummary:
    count: int
    occurrence_paths: tuple[str, ...]
    truncated: bool


@dataclass(frozen=True, slots=True)
class DocumentContext:
    """What is open in one Fusion session."""

    instance_id: InstanceId
    document: DocumentRef
    has_cam: bool
    workspace_id: str | None
    selection: SelectionSummary
    targets: TargetList
    default_target: str | None
    """Occurrence path of the default capture target ('' = root), or None."""
    default_reason: str
    occurrence_walk_complete: bool

    @property
    def handle(self) -> DocumentHandle:
        return self.document.handle

    @classmethod
    def decode(cls, instance: InstanceId, value: object) -> DocumentContext:
        d = obj(value, "context")
        sel = obj(required(d, "selection", "context", _raw), "context.selection")
        rows = items(
            required(sel, "items", "context.selection", _raw), "selection.items", obj
        )
        paths = tuple(
            p for p in (r.get("occurrence_path") for r in rows) if isinstance(p, str)
        )
        return cls(
            instance_id=instance,
            document=DocumentRef.decode(
                instance, d.get("document"), "context.document"
            ),
            has_cam=required(d, "has_cam", "context", boolean),
            workspace_id=opt(d, "workspace_id", "context", string),
            selection=SelectionSummary(
                required(sel, "count", "context.selection", integer),
                paths,
                required(sel, "truncated", "context.selection", boolean),
            ),
            targets=TargetList(
                items(
                    required(d, "targets", "context", _raw),
                    "context.targets",
                    CaptureTarget.decode,
                ),
                required(d, "targets_total", "context", integer),
                required(d, "targets_truncated", "context", boolean),
            ),
            default_target=opt(d, "default_target", "context", string),
            default_reason=required(d, "default_reason", "context", string),
            occurrence_walk_complete=required(
                d, "occurrence_walk_complete", "context", boolean
            ),
        )

    def summary(self, limit: int = 10) -> str:
        saved = "saved" if self.document.is_saved else "unsaved"
        default = (
            "none" if self.default_target is None else self.default_target or "<root>"
        )
        return (
            f"{self.document.name!r} ({saved}) in {self.instance_id}; default target "
            f"{default} ({self.default_reason}); {self.targets.summary(limit)}"
        )


@dataclass(frozen=True, slots=True)
class Capture:
    """One exported STEP of a target component in its own coordinates."""

    document: DocumentRef
    target: CaptureTarget
    bbox_min: Vec3
    bbox_max: Vec3
    """Component-space body bounding box, mm."""
    export_frame: str
    file_path: Path
    size_bytes: int

    @classmethod
    def decode(cls, instance: InstanceId, value: object) -> Capture:
        d = obj(value, "capture")
        box = obj(
            required(d, "bounding_box_mm", "capture", _raw), "capture.bounding_box_mm"
        )
        return cls(
            document=DocumentRef.decode(
                instance, d.get("document"), "capture.document"
            ),
            target=CaptureTarget.decode(d, "capture"),
            bbox_min=required(box, "min", "bounding_box_mm", _vec),
            bbox_max=required(box, "max", "bounding_box_mm", _vec),
            export_frame=required(d, "export_frame", "capture", string),
            file_path=Path(required(d, "file_path", "capture", string)),
            size_bytes=required(d, "size_bytes", "capture", integer),
        )


# -- faces ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Edge:
    """One edge of a face loop, in component space (mm)."""

    curve_type: str
    start: Vec3 | None
    end: Vec3 | None
    length_mm: float
    opposed_to_edge: bool
    adjacent_face_index: int | None
    center: Vec3 | None = None
    """Arc or circle center."""
    normal: Vec3 | None = None
    """Arc or circle plane normal (unit)."""
    radius_mm: float | None = None
    mid: Vec3 | None = None
    """A point halfway along an arc or circle edge: with ``start`` and ``end``
    it fixes which way an arc runs."""

    @classmethod
    def decode(cls, value: object, path: str) -> Edge:
        d = obj(value, path)
        kind = required(d, "curve_type", path, string)
        detail = d.get(kind) if kind in ("arc", "circle") else None
        center = normal = radius = None
        if detail is not None:
            c = obj(detail, f"{path}.{kind}")
            center = required(c, "center_mm", path, _vec)
            normal = required(c, "normal", path, _vec)
            radius = required(c, "radius_mm", path, number)
        return cls(
            curve_type=kind,
            start=opt(d, "start_mm", path, _vec),
            end=opt(d, "end_mm", path, _vec),
            length_mm=required(d, "length_mm", path, number),
            opposed_to_edge=required(d, "opposed_to_edge", path, boolean),
            adjacent_face_index=opt(d, "adjacent_face_index", path, integer),
            center=center,
            normal=normal,
            radius_mm=radius,
            mid=opt(d, "mid_mm", path, _vec),
        )


@dataclass(frozen=True, slots=True)
class Loop:
    is_outer: bool
    edges: tuple[Edge, ...]

    @classmethod
    def decode(cls, value: object, path: str) -> Loop:
        d = obj(value, path)
        return cls(
            required(d, "is_outer", path, boolean),
            items(required(d, "edges", path, _raw), f"{path}.edges", Edge.decode),
        )


@dataclass(frozen=True, slots=True)
class Face:
    """One B-rep face in component (part) space, mm.

    ``origin`` is the plane, cylinder, cone, sphere or torus origin; ``normal``
    the plane normal; ``axis`` the cylinder, cone or torus axis.
    ``normal_at_point`` comes from the face evaluator at ``point``.
    """

    index: int
    surface_type: str
    area_mm2: float
    is_param_reversed: bool
    point: Vec3
    normal_at_point: Vec3 | None
    loops: tuple[Loop, ...] = field(repr=False)
    origin: Vec3 | None = None
    normal: Vec3 | None = None
    axis: Vec3 | None = None
    radius_mm: float | None = None
    half_angle_deg: float | None = None
    major_radius_mm: float | None = None
    minor_radius_mm: float | None = None

    @property
    def outer_loop(self) -> Loop | None:
        return next((loop for loop in self.loops if loop.is_outer), None)

    @classmethod
    def decode(cls, value: object, path: str) -> Face:
        d = obj(value, path)
        kind = required(d, "surface_type", path, string)
        detail = obj(d[kind], f"{path}.{kind}") if isinstance(d.get(kind), dict) else {}
        return cls(
            index=required(d, "face_index", path, integer),
            surface_type=kind,
            area_mm2=required(d, "area_mm2", path, number),
            is_param_reversed=required(d, "is_param_reversed", path, boolean),
            point=required(d, "point_mm", path, _vec),
            normal_at_point=opt(d, "normal_at_point", path, _vec),
            loops=items(required(d, "loops", path, _raw), f"{path}.loops", Loop.decode),
            origin=opt(detail, "origin_mm", path, _vec),
            normal=opt(detail, "normal", path, _vec),
            axis=opt(detail, "axis", path, _vec),
            radius_mm=opt(detail, "radius_mm", path, number),
            half_angle_deg=opt(detail, "half_angle_deg", path, number),
            major_radius_mm=opt(detail, "major_radius_mm", path, number),
            minor_radius_mm=opt(detail, "minor_radius_mm", path, number),
        )


@dataclass(frozen=True, slots=True)
class FaceSet:
    """Every face of one target body at one revision, keyed by face index."""

    occurrence_path: str
    body_name: str
    body_revision: str
    faces: tuple[Face, ...] = field(repr=False)

    def __len__(self) -> int:
        return len(self.faces)

    def __iter__(self) -> Iterator[Face]:
        return iter(self.faces)

    def __getitem__(self, face_index: int) -> Face:
        face = self.faces[face_index] if 0 <= face_index < len(self.faces) else None
        if face is None or face.index != face_index:
            face = next((f for f in self.faces if f.index == face_index), None)
        if face is None:
            raise KeyError(face_index)
        return face

    def of_type(self, surface_type: str) -> tuple[Face, ...]:
        return tuple(f for f in self.faces if f.surface_type == surface_type)

    def summary(self, limit: int = 10) -> str:
        ids = [f"{f.index}:{f.surface_type}" for f in self.faces]
        where = self.occurrence_path or "<root>"
        return _summary(
            f"faces of {where}/{self.body_name}", len(self.faces), ids, limit
        )


# -- tool libraries ---------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LibraryTool:
    """One tool entry of a Fusion tool library (best-effort read of its JSON)."""

    index: int
    number: int | None
    description: str | None
    type: str | None
    diameter_mm: float | None
    guid: str | None


def _library_tool(index: int, value: object) -> LibraryTool:
    d = value if isinstance(value, dict) else {}
    post = d.get("post-process")
    geometry = d.get("geometry")
    number_raw = post.get("number") if isinstance(post, dict) else None
    dc = geometry.get("DC") if isinstance(geometry, dict) else None
    unit = d.get("unit")
    diameter: float | None = None
    if isinstance(dc, int | float) and not isinstance(dc, bool):
        inches = isinstance(unit, str) and unit.lower().startswith("inch")
        diameter = float(dc) * (25.4 if inches else 1.0)
    number_val = (
        int(number_raw)
        if isinstance(number_raw, int | float) and not isinstance(number_raw, bool)
        else None
    )

    def text(key: str) -> str | None:
        v = d.get(key)
        return v if isinstance(v, str) else None

    return LibraryTool(
        index, number_val, text("description"), text("type"), diameter, text("guid")
    )


@dataclass(frozen=True, slots=True)
class ToolLibrary:
    """A tool library's exact Fusion JSON plus a typed summary of its tools."""

    source: str
    url: str | None
    json_bytes: bytes = field(repr=False)
    sha256: str
    tools: tuple[LibraryTool, ...] = field(repr=False)

    def __len__(self) -> int:
        return len(self.tools)

    def __iter__(self) -> Iterator[LibraryTool]:
        return iter(self.tools)

    def __getitem__(self, guid: str) -> LibraryTool:
        for t in self.tools:
            if t.guid == guid:
                return t
        raise KeyError(guid)

    def summary(self, limit: int = 10) -> str:
        ids = [
            f"#{t.number}" if t.number is not None else f"[{t.index}]"
            for t in self.tools
        ]
        return _summary(f"{self.source} tool library", len(self.tools), ids, limit)

    def entry_sha256(self, index: int) -> str:
        """SHA-256 of entry ``index``'s canonical JSON (sorted keys, compact).

        The host checks a document tool against this before using it.
        """
        parsed: object = json.loads(self.json_bytes)
        entries = parsed.get("data") if isinstance(parsed, dict) else None
        if not isinstance(entries, list) or not 0 <= index < len(entries):
            raise KeyError(index)
        return fingerprint(entries[index])

    @classmethod
    def decode(cls, value: object) -> ToolLibrary:
        d = obj(value, "library")
        text = required(d, "json", "library", string)
        data = text.encode("utf-8")
        digest = sha256_hex(data)
        if digest != required(d, "sha256", "library", string):
            raise FusionError(
                "host_error", "The tool library JSON did not match its digest"
            )
        try:
            parsed: object = json.loads(text)
        except ValueError as e:
            raise FusionError("host_error", "The tool library is not valid JSON") from e
        entries = parsed.get("data") if isinstance(parsed, dict) else None
        tools = tuple(
            _library_tool(i, t)
            for i, t in enumerate(entries if isinstance(entries, list) else [])
        )
        return cls(
            source=required(d, "source", "library", string),
            url=opt(d, "url", "library", string),
            json_bytes=data,
            sha256=digest,
            tools=tools,
        )


@dataclass(frozen=True, slots=True)
class LibraryRef:
    location: str
    name: str
    url: str


@dataclass(frozen=True, slots=True)
class LibraryList:
    """Available tool libraries, keyed by URL."""

    items: tuple[LibraryRef, ...]
    truncated: bool

    def __len__(self) -> int:
        return len(self.items)

    def __iter__(self) -> Iterator[LibraryRef]:
        return iter(self.items)

    def __getitem__(self, url: str) -> LibraryRef:
        for ref in self.items:
            if ref.url == url:
                return ref
        raise KeyError(url)

    def summary(self, limit: int = 10) -> str:
        ids = [f"{r.location}:{r.name}" for r in self.items]
        more = " (truncated)" if self.truncated else ""
        return _summary("tool libraries" + more, len(self.items), ids, limit)

    @classmethod
    def decode(cls, value: object) -> LibraryList:
        d = obj(value, "libraries")

        def ref(v: object, p: str) -> LibraryRef:
            r = obj(v, p)
            return LibraryRef(
                required(r, "location", p, string),
                required(r, "name", p, string),
                required(r, "url", p, string),
            )

        return cls(
            items(required(d, "libraries", "libraries", _raw), "libraries", ref),
            required(d, "truncated", "libraries", boolean),
        )


# -- operations -------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ParameterReading:
    """A CAM parameter's expression and value; ``value_mm`` for lengths."""

    name: str
    missing: bool
    expression: str | None = None
    value: JSONValue = None
    value_mm: float | None = None
    is_editable: bool | None = None

    @classmethod
    def decode(cls, name: str, value: object, path: str) -> ParameterReading:
        d = obj(value, path)
        if d.get("missing") is True:
            return cls(name, True)
        return cls(
            name=name,
            missing=False,
            expression=opt(d, "expression", path, string),
            value=to_json_value(d.get("value"), f"{path}.value"),
            value_mm=opt(d, "value_mm", path, number),
            is_editable=opt(d, "is_editable", path, boolean),
        )


@dataclass(frozen=True, slots=True)
class FaceRef:
    """A selected face resolved to (occurrence path, body, revision, face index)."""

    occurrence_path: str
    body_name: str
    body_revision: str
    face_index: int | None

    @classmethod
    def decode(cls, value: object, path: str) -> FaceRef:
        d = obj(value, path)
        return cls(
            required(d, "occurrence_path", path, string),
            required(d, "body_name", path, string),
            required(d, "body_revision", path, string),
            opt(d, "face_index", path, integer),
        )


@dataclass(frozen=True, slots=True)
class OperationTool:
    description: str
    number: int | None
    type: str | None
    diameter_mm: float | None
    guid: str | None
    json_sha256: str

    @classmethod
    def decode(cls, value: object, path: str) -> OperationTool:
        d = obj(value, path)
        kind = d.get("type")
        return cls(
            required(d, "description", path, string),
            opt(d, "number", path, integer),
            kind if isinstance(kind, str) else None,
            opt(d, "diameter_mm", path, number),
            opt(d, "guid", path, string),
            required(d, "json_sha256", path, string),
        )


def _attributes(value: object, path: str) -> Mapping[str, str]:
    d = obj(value, path)
    return {k: string(v, f"{path}.{k}") for k, v in d.items()}


@dataclass(frozen=True, slots=True)
class OperationRecord:
    """Read-back of one native operation."""

    operation_id: NativeOperationId
    name: str
    strategy: str
    setup_name: str | None
    setup_id: NativeOperationId | None
    tool: OperationTool | None
    preset_name: str | None
    parameters: Mapping[str, ParameterReading] = field(repr=False)
    selected_faces: tuple[FaceRef, ...] = field(repr=False)
    selected_other_count: int
    state: Mapping[str, JSONValue] = field(repr=False)
    """Upstream ``op_state_facts`` (operation_state, has_toolpath, ...)."""
    attributes: Mapping[str, str]
    setup: SetupRecord | None = None
    """The parent setup's WCS and stock, read back with the operation."""

    @classmethod
    def decode(cls, value: object, path: str) -> OperationRecord:
        d = obj(value, path)
        params = obj(required(d, "parameters", path, _raw), f"{path}.parameters")
        state = obj(required(d, "state", path, _raw), f"{path}.state")
        setup_id = opt(d, "setup_id", path, integer)
        return cls(
            operation_id=NativeOperationId(required(d, "operation_id", path, integer)),
            name=required(d, "name", path, string),
            strategy=required(d, "strategy", path, string),
            setup_name=opt(d, "setup_name", path, string),
            setup_id=NativeOperationId(setup_id) if setup_id is not None else None,
            tool=opt(d, "tool", path, OperationTool.decode),
            preset_name=opt(d, "preset_name", path, string),
            parameters={
                k: ParameterReading.decode(k, v, f"{path}.parameters.{k}")
                for k, v in params.items()
            },
            selected_faces=items(
                required(d, "selected_faces", path, _raw),
                f"{path}.selected_faces",
                FaceRef.decode,
            ),
            selected_other_count=required(d, "selected_other_count", path, integer),
            state={k: to_json_value(v, f"{path}.state.{k}") for k, v in state.items()},
            attributes=required(d, "attributes", path, _attributes),
            setup=opt(d, "setup", path, SetupRecord.decode),
        )


@dataclass(frozen=True, slots=True)
class OperationList:
    """Operation read-backs keyed by native operation id; ``missing`` were not found."""

    items: tuple[OperationRecord, ...]
    missing: tuple[NativeOperationId, ...]

    def __len__(self) -> int:
        return len(self.items)

    def __iter__(self) -> Iterator[OperationRecord]:
        return iter(self.items)

    def __getitem__(self, operation_id: int) -> OperationRecord:
        for op in self.items:
            if op.operation_id == operation_id:
                return op
        raise KeyError(operation_id)

    def summary(self, limit: int = 10) -> str:
        ids = [f"{op.operation_id}:{op.name}" for op in self.items]
        gone = f"; missing {list(self.missing)}" if self.missing else ""
        return _summary("operations", len(self.items), ids, limit) + gone

    @classmethod
    def decode(cls, value: object) -> OperationList:
        rows = arr(obj(value, "operations").get("operations"), "operations")
        found: list[OperationRecord] = []
        missing: list[NativeOperationId] = []
        for i, row in enumerate(rows):
            r = obj(row, f"operations[{i}]")
            if r.get("found") is True:
                found.append(OperationRecord.decode(r, f"operations[{i}]"))
            else:
                missing.append(
                    NativeOperationId(
                        required(r, "operation_id", f"operations[{i}]", integer)
                    )
                )
        return cls(tuple(found), tuple(missing))


@dataclass(frozen=True, slots=True)
class OwnedNode:
    """A setup or operation carrying ``toolpath.camkit`` attributes."""

    kind: str
    operation_id: NativeOperationId
    name: str
    setup_name: str | None
    attributes: Mapping[str, str]

    @classmethod
    def decode(cls, value: object, path: str) -> OwnedNode:
        d = obj(value, path)
        return cls(
            required(d, "kind", path, string),
            NativeOperationId(required(d, "operation_id", path, integer)),
            required(d, "name", path, string),
            opt(d, "setup_name", path, string),
            required(d, "attributes", path, _attributes),
        )


@dataclass(frozen=True, slots=True)
class OwnedList:
    """Owned setups and operations. Several may share a native id only across kinds."""

    items: tuple[OwnedNode, ...]

    def __len__(self) -> int:
        return len(self.items)

    def __iter__(self) -> Iterator[OwnedNode]:
        return iter(self.items)

    def __getitem__(self, operation_id: int) -> OwnedNode:
        for node in self.items:
            if node.operation_id == operation_id:
                return node
        raise KeyError(operation_id)

    def by_logical_id(self, logical_id: str) -> tuple[OwnedNode, ...]:
        return tuple(
            n for n in self.items if n.attributes.get("logical_id") == logical_id
        )

    def summary(self, limit: int = 10) -> str:
        ids = [f"{n.kind}:{n.operation_id}:{n.name}" for n in self.items]
        return _summary("owned", len(self.items), ids, limit)

    @classmethod
    def decode(cls, value: object) -> OwnedList:
        d = obj(value, "owned")
        return cls(
            items(required(d, "owned", "owned", _raw), "owned", OwnedNode.decode)
        )


@dataclass(frozen=True, slots=True)
class CamNode:
    """One setup or operation of the CAM tree, listed with its native id.

    ``path`` is the ``Setup / ... / operation`` address upstream CAM tools
    accept; ``order`` is the position in the whole tree walk. Operation ids
    grow as Fusion creates objects, so a higher id was created later.
    ``setup_id``/``setup_name`` are the parent setup (``None`` for a setup).
    """

    kind: str
    operation_id: NativeOperationId
    name: str
    path: str
    order: int
    setup_id: NativeOperationId | None
    setup_name: str | None
    strategy: str | None
    tool: OperationTool | None
    state: Mapping[str, JSONValue] = field(repr=False)
    """Operations: ``operation_state``, ``is_suppressed``, ``is_generating``,
    ``has_toolpath``, ``is_toolpath_valid``, ``has_error``, ``has_warning``.
    Setups: ``is_suppressed``, ``is_active``."""
    attributes: Mapping[str, str]
    tool_unreadable: bool = False

    @property
    def marked(self) -> bool:
        """Carries ``toolpath.camkit`` attributes (of any workspace)."""
        return bool(self.attributes)

    @property
    def is_suppressed(self) -> bool:
        return self.state.get("is_suppressed") is True or (
            self.state.get("operation_state") == 2
        )

    @classmethod
    def decode(cls, value: object, path: str) -> CamNode:
        d = obj(value, path)
        state = obj(required(d, "state", path, _raw), f"{path}.state")
        setup_id = opt(d, "setup_id", path, integer)
        return cls(
            kind=required(d, "kind", path, string),
            operation_id=NativeOperationId(required(d, "operation_id", path, integer)),
            name=required(d, "name", path, string),
            path=required(d, "path", path, string),
            order=required(d, "order", path, integer),
            setup_id=None if setup_id is None else NativeOperationId(setup_id),
            setup_name=opt(d, "setup_name", path, string),
            strategy=opt(d, "strategy", path, string),
            tool=opt(d, "tool", path, OperationTool.decode),
            state={k: to_json_value(v, f"{path}.state.{k}") for k, v in state.items()},
            attributes=required(d, "attributes", path, _attributes),
            tool_unreadable=d.get("tool_unreadable") is True,
        )


@dataclass(frozen=True, slots=True)
class CamTree:
    """Every setup and operation of one document's CAM tree, in tree order.

    Look nodes up by native id (``tree[3]``), by name (:meth:`named`, which
    can return several) or by path (:meth:`at`).
    """

    session_handle: str | None
    items: tuple[CamNode, ...]

    def __len__(self) -> int:
        return len(self.items)

    def __iter__(self) -> Iterator[CamNode]:
        return iter(self.items)

    def __getitem__(self, operation_id: int) -> CamNode:
        for node in self.items:
            if node.operation_id == operation_id:
                return node
        raise KeyError(operation_id)

    def get(self, operation_id: int) -> CamNode | None:
        return next((n for n in self.items if n.operation_id == operation_id), None)

    @property
    def setups(self) -> tuple[CamNode, ...]:
        return tuple(n for n in self.items if n.kind == "setup")

    def operations(self, setup_id: int | None = None) -> tuple[CamNode, ...]:
        """Every operation, or those of one setup."""
        return tuple(
            n
            for n in self.items
            if n.kind == "operation" and (setup_id is None or n.setup_id == setup_id)
        )

    def named(
        self, name: str, *, kind: str | None = None, setup_id: int | None = None
    ) -> tuple[CamNode, ...]:
        """Nodes named exactly ``name`` (optionally of one kind or setup)."""
        return tuple(
            n
            for n in self.items
            if n.name == name
            and (kind is None or n.kind == kind)
            and (setup_id is None or n.setup_id == setup_id)
        )

    def at(self, path: str) -> tuple[CamNode, ...]:
        """Nodes at ``path`` (two siblings can share one)."""
        return tuple(n for n in self.items if n.path == path)

    def unmarked(self) -> tuple[CamNode, ...]:
        return tuple(n for n in self.items if not n.marked)

    def summary(self, limit: int = 10) -> str:
        ids = [
            f"{n.kind}:{n.operation_id}:{n.path}{'*' if n.marked else ''}"
            for n in self.items
        ]
        return _summary("cam nodes (* kit-marked)", len(self.items), ids, limit)

    @classmethod
    def decode_pages(cls, pages: Sequence[object]) -> CamTree:
        """Join ``kit_operation_list`` pages, refusing a listing that changed
        between pages (``listing_changed``): another total or document, or a
        gap or overlap in ``order``."""
        rows: list[CamNode] = []
        handle: str | None = None
        total: int | None = None
        for i, page in enumerate(pages):
            d = obj(page, f"operation_list[{i}]")
            here = opt(d, "session_handle", "operation_list", string)
            count = required(d, "total", "operation_list", integer)
            if i == 0:
                handle, total = here, count
            elif (here, count) != (handle, total):
                raise FusionError(
                    "listing_changed",
                    "The CAM tree or active document changed while it was listed",
                )
            nodes = items(
                required(d, "nodes", "operation_list", _raw),
                f"operation_list[{i}].nodes",
                CamNode.decode,
            )
            for node in nodes:
                if node.order != len(rows):
                    raise FusionError(
                        "listing_changed", "The CAM tree listing has a gap or overlap"
                    )
                rows.append(node)
        if total is not None and len(rows) != total:
            raise FusionError("listing_changed", "The CAM tree listing is incomplete")
        return cls(handle, tuple(rows))


# -- tool import, setups and operations created by the kit ----------------------


@dataclass(frozen=True, slots=True)
class ImportedTool:
    """One tool of an imported library: ``added`` now or already ``present``."""

    entry: int
    guid: str
    status: str
    index: int
    json_sha256: str

    @classmethod
    def decode(cls, value: object, path: str) -> ImportedTool:
        d = obj(value, path)
        return cls(
            required(d, "entry", path, integer),
            required(d, "guid", path, string),
            required(d, "status", path, string),
            required(d, "index", path, integer),
            required(d, "json_sha256", path, string),
        )


@dataclass(frozen=True, slots=True)
class ToolImport:
    """The document library after an import, by entry of the imported file."""

    tools: tuple[ImportedTool, ...]
    tool_count: int
    library_sha256: str

    def summary(self, limit: int = 10) -> str:
        ids = [f"{t.entry}->{t.index}:{t.status}" for t in self.tools]
        return _summary("imported tools", len(self.tools), ids, limit)

    @classmethod
    def decode(cls, value: object) -> ToolImport:
        d = obj(value, "import")
        return cls(
            items(required(d, "tools", "import", _raw), "tools", ImportedTool.decode),
            required(d, "tool_count", "import", integer),
            required(d, "library_sha256", "import", string),
        )


def _opt_vec(value: object, path: str) -> Vec3 | None:
    if not isinstance(value, list) or any(v is None for v in value):
        return None
    return _vec(value, path)


@dataclass(frozen=True, slots=True)
class ModelRef:
    """A setup model body on its design path ('' = root component)."""

    occurrence_path: str
    body_name: str
    body_revision: str

    @classmethod
    def decode(cls, value: object, path: str) -> ModelRef:
        d = obj(value, path)
        return cls(
            required(d, "occurrence_path", path, string),
            required(d, "body_name", path, string),
            required(d, "body_revision", path, string),
        )


@dataclass(frozen=True, slots=True)
class MachineRef:
    """The labels of the machine assigned to a setup."""

    description: str | None
    vendor: str | None
    model: str | None

    @classmethod
    def decode(cls, value: object, path: str) -> MachineRef:
        d = obj(value, path)
        return cls(
            opt(d, "description", path, string),
            opt(d, "vendor", path, string),
            opt(d, "model", path, string),
        )


def _ids(value: object, path: str) -> tuple[NativeOperationId, ...]:
    return tuple(NativeOperationId(i) for i in items(value, path, integer))


@dataclass(frozen=True, slots=True)
class SetupRecord:
    """A setup's effective WCS and stock, read back from Fusion (world mm).

    ``stock_lower``/``stock_upper`` are the world-axis box around the stock;
    Fusion reports the bounds in WCS coordinates (``stock_wcs_*``). The fields
    after ``orientation`` come from :meth:`Fusion.setup` only; other reads
    leave them ``None``.
    """

    setup_id: NativeOperationId
    name: str
    wcs_origin: Vec3
    wcs_x_axis: Vec3
    wcs_z_axis: Vec3
    wcs_matrix_mm: tuple[float, ...] = field(repr=False)
    stock_lower: Vec3 | None
    stock_upper: Vec3 | None
    stock_wcs_lower: Vec3 | None
    stock_wcs_upper: Vec3 | None
    expressions: Mapping[str, str | None] = field(repr=False)
    origin_box_point: str | None = None
    models: tuple[ModelRef, ...] = ()
    """The setup's model bodies as read back (empty from older hosts)."""
    orientation: Mapping[str, JSONValue] | None = field(default=None, repr=False)
    """How the WCS axes were set at creation: ``None`` for Fusion's model
    orientation, else the target-body geometry used for Z and X."""
    stock_mode: str | None = None
    """``job_stockMode``: ``fixedbox``, ``default`` (relative box), ``solid``..."""
    has_machine: bool | None = None
    """Whether a machine is assigned (``None``: not read or unreadable)."""
    machine: MachineRef | None = None
    operation_ids: tuple[NativeOperationId, ...] | None = None
    """Native ids of every operation under the setup, in tree order."""
    attributes: Mapping[str, str] | None = None
    """``toolpath.camkit`` attributes of the setup."""
    is_active: bool | None = None

    @property
    def wcs(self) -> Frame:
        return Frame(self.wcs_origin, self.wcs_x_axis, self.wcs_z_axis)

    def summary(self) -> str:
        def v(p: Vec3) -> str:
            return "(" + ", ".join(f"{c:.6g}" for c in p) + ")"

        o, z = v(self.wcs_origin), v(self.wcs_z_axis)
        stock = (
            "stock unread"
            if self.stock_lower is None or self.stock_upper is None
            else f"stock {self.stock_mode or '?'} "
            f"{v(self.stock_lower)}..{v(self.stock_upper)} mm"
        )
        machine = {None: "machine ?", True: "machine", False: "no machine"}[
            self.has_machine
        ]
        ops = "" if self.operation_ids is None else f", {len(self.operation_ids)} ops"
        return (
            f"setup {self.setup_id} {self.name!r}: WCS origin {o} Z {z}; {stock}; "
            f"{len(self.models)} model(s); {machine}{ops}"
        )

    @classmethod
    def decode(cls, value: object, path: str) -> SetupRecord:
        d = obj(value, path)
        wcs = obj(required(d, "wcs", path, _raw), f"{path}.wcs")
        stock = obj(required(d, "stock", path, _raw), f"{path}.stock")
        exprs = obj(required(d, "expressions", path, _raw), f"{path}.expressions")
        return cls(
            setup_id=NativeOperationId(required(d, "setup_id", path, integer)),
            name=required(d, "name", path, string),
            wcs_origin=required(wcs, "origin_mm", path, _vec),
            wcs_x_axis=required(wcs, "x_axis", path, _vec),
            wcs_z_axis=required(wcs, "z_axis", path, _vec),
            wcs_matrix_mm=required(wcs, "matrix_mm", path, _matrix),
            stock_lower=_opt_vec(stock.get("world_lower_mm"), f"{path}.stock"),
            stock_upper=_opt_vec(stock.get("world_upper_mm"), f"{path}.stock"),
            stock_wcs_lower=_opt_vec(stock.get("wcs_lower_mm"), f"{path}.stock"),
            stock_wcs_upper=_opt_vec(stock.get("wcs_upper_mm"), f"{path}.stock"),
            expressions={
                k: v if isinstance(v, str) else None for k, v in exprs.items()
            },
            origin_box_point=opt(d, "origin_box_point", path, string),
            models=items(d.get("models", []), f"{path}.models", ModelRef.decode),
            orientation=_orientation(d.get("orientation"), f"{path}.orientation"),
            stock_mode=opt(d, "stock_mode", path, string),
            has_machine=opt(d, "has_machine", path, boolean),
            machine=opt(d, "machine", path, MachineRef.decode),
            operation_ids=opt(d, "operation_ids", path, _ids),
            attributes=opt(d, "attributes", path, _attributes),
            is_active=opt(d, "is_active", path, boolean),
        )


def _orientation(value: object, path: str) -> Mapping[str, JSONValue] | None:
    if not isinstance(value, dict):
        return None
    return {k: to_json_value(v, f"{path}.{k}") for k, v in obj(value, path).items()}
