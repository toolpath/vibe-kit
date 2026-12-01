"""Ids, inputs and keys the part maps are built from and stored with."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Literal

from camkit._json import JSONValue, fingerprint, integer, obj, opt, string
from camkit._json import field as required
from camkit.geometry import Frame, Vec3
from camkit.ids import ActionId, FeatureTag, ToolKey

from .evidence import Evidence

MAPS_VERSION = 2
"""Bumped when a change could link differently; stored maps of another
version are recomputed."""


@dataclass(frozen=True, slots=True, order=True)
class LibraryEntryRef:
    """An entry of an uploaded Fusion tool library (``data[entry]``)."""

    tool_library_id: str
    entry: int
    guid: str | None

    def __str__(self) -> str:
        return f"library {self.tool_library_id[:8]} entry {self.entry}"


@dataclass(frozen=True, slots=True, order=True)
class DocumentToolRef:
    """A tool of the live Fusion document library."""

    index: int
    guid: str | None
    number: int | None
    description: str | None

    def __str__(self) -> str:
        num = f" #{self.number}" if self.number is not None else ""
        return f"document tool [{self.index}]{num} {self.description or ''}".rstrip()


# ------------------------------------------------------------------- inputs


@dataclass(frozen=True, slots=True)
class FeatureFaces:
    """A kit binder's outcome for one feature (``status == "bound"`` links)."""

    tag: FeatureTag
    faces: tuple[int, ...]
    status: str
    binder: str
    """``holes`` or ``pockets``."""
    note: str = ""


@dataclass(frozen=True, slots=True)
class NativeRecord:
    """A workspace mutation record: which native objects an action became."""

    plan_id: str
    setup_idx: int
    action_id: str
    """The plan action the record was last matched to (empty for the setup)."""
    native_ids: tuple[int, ...]
    state: str
    pass_key: str = ""
    """The record's logical key: the export pass operation (empty for the
    setup); ``action:<id>`` for a record made before schema 6."""


@dataclass(frozen=True, slots=True)
class ToolMatch:
    """``bind_tool``'s outcome for one plan tool (no presets, any type)."""

    tool_key: ToolKey
    document_index: int | None
    code: str | None
    """``None`` when bound, else ``missing_tool``/``tool_changed``/
    ``library_changed``."""
    note: str = ""


# -------------------------------------------------------------------- keys


@dataclass(frozen=True, slots=True)
class MapKeys:
    """What a set of maps was computed from. Any change makes them stale."""

    occurrence_path: str
    body_revision: str
    placement: str
    report_id: str
    preparation_id: str | None
    kernel_version: str
    plan_id: str
    mesh_sha256: str | None
    library_sha256: str | None
    document_tools_sha256: str | None
    cam_export_sha256: str | None
    operations_sha256: str | None
    plan_sha256: str
    """The plan's content: setups, action ids, tool keys and tags (a re-mint
    keeps the plan id but changes the action ids)."""
    region_method: str
    """How regions were matched to faces: ``kit_probe`` or ``analytic_probe``."""
    maps_version: int = MAPS_VERSION

    def to_json(self) -> dict[str, JSONValue]:
        return {k: v for k, v in asdict(self).items()}

    @classmethod
    def from_json(cls, value: object) -> MapKeys:
        d = obj(value, "map_keys")

        def text(key: str) -> str | None:
            return opt(d, key, "map_keys", string)

        def need(key: str) -> str:
            return required(d, key, "map_keys", string)

        return cls(
            occurrence_path=need("occurrence_path"),
            body_revision=need("body_revision"),
            placement=need("placement"),
            report_id=need("report_id"),
            preparation_id=text("preparation_id"),
            kernel_version=need("kernel_version"),
            plan_id=need("plan_id"),
            mesh_sha256=text("mesh_sha256"),
            library_sha256=text("library_sha256"),
            document_tools_sha256=text("document_tools_sha256"),
            cam_export_sha256=text("cam_export_sha256"),
            operations_sha256=text("operations_sha256"),
            plan_sha256=need("plan_sha256"),
            region_method=need("region_method"),
            maps_version=required(d, "maps_version", "map_keys", integer),
        )

    def digest(self) -> str:
        return fingerprint(self.to_json())

    def region_digest(self) -> str:
        """The keys region -> face matches depend on (not plan, tools or ops)."""
        return fingerprint(
            {
                "occurrence_path": self.occurrence_path,
                "body_revision": self.body_revision,
                "report_id": self.report_id,
                "mesh_sha256": self.mesh_sha256,
                "region_method": self.region_method,
                "maps_version": self.maps_version,
            }
        )

    def differences(self, other: MapKeys) -> tuple[str, ...]:
        """Names of the keys that differ."""
        a, b = self.to_json(), other.to_json()
        return tuple(k for k in a if a[k] != b.get(k))


# -------------------------------------------------------- support geometry

type SupportKind = Literal[
    "machined_faces",
    "containment",
    "walls",
    "outlines",
    "edges",
    "bounds",
    "holes",
    "stock_box",
    "wcs",
    "tool_axis",
]


@dataclass(frozen=True, slots=True)
class SupportGeometry:
    """Geometry the Engine used to make an action, in Fusion world space (mm).

    ``points_world`` is a polyline (curves: vertices and arc midpoints), a
    box's eight corners, or hole (top, bottom) pairs. ``faces`` are the
    Fusion faces a machined-face sheet matched. ``support_id`` is stable for
    one plan and export: ``<plan>/<action>/<kind>/<n>``.
    """

    support_id: str
    action_id: ActionId
    kind: SupportKind
    source: str
    points_world: tuple[Vec3, ...]
    closed: bool
    faces: tuple[int, ...]
    frame_world: Frame | None
    direction_world: Vec3 | None
    evidence: Evidence

    def line(self) -> str:
        what = (
            f"faces {list(self.faces)}"
            if self.faces
            else f"{len(self.points_world)} points"
            if self.points_world
            else "frame"
            if self.frame_world is not None
            else "direction"
        )
        return f"{self.support_id} {self.kind} from {self.source}: {what}"


__all__ = [
    "MAPS_VERSION",
    "DocumentToolRef",
    "FeatureFaces",
    "LibraryEntryRef",
    "MapKeys",
    "NativeRecord",
    "SupportGeometry",
    "SupportKind",
    "ToolMatch",
]
