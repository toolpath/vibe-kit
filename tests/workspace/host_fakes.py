"""An in-memory Fusion host running the executor's handlers, and plate A as
records.

``ExecHost`` answers the calls apply, verify and reconcile make (no HTTP):
``kit_exec_prepare`` (owned setup, helper geometry, drawings, sheets),
``kit_exec_operation`` (strict writes, optional writes a strategy lacks,
selection, ownership stamped in the same call, read-back with mismatches),
``kit_exec_toolpath_stats``, ``kit_mark_owned``, ``cam_edit_operation``,
``cam_generate``/``cam_get_status`` (a future per launch),
``kit_operation_list`` and ``kit_setup_read``, with one-shot fault injection
(refusals, timeouts after creation, a crash between creation and stamping, a
tab switch). Plate A is the recorded fixture: its analysis
(``maps/plate_a_part.json``), its top-first plan 71dc3d2f and that plan's CAM
export (``cam_export/plate_a_top*``), with the fixture shop library.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from toolpath.generated.models import PartResponse, PlanResponse

from camkit._json import JSONValue
from camkit.cam_export import CamExport
from camkit.cam_export import read as read_export
from camkit.cam_export.translate import OperationSpec, ParameterWrite
from camkit.cam_export.translate.holds import Hold
from camkit.engine import (
    FusionToolSource,
    Plan,
    PlanTool,
    Report,
    SynthesizedToolSource,
    ToolAssembly,
    _decode,
)
from camkit.errors import FusionError
from camkit.fusion import exec as ex
from camkit.fusion.client import read_operation_list, read_setup
from camkit.fusion.records import (
    CamTree,
    CaptureTarget,
    DocumentContext,
    OperationList,
    OwnedList,
    SetupRecord,
    ToolImport,
    ToolLibrary,
)
from camkit.geometry import Frame, RigidTransform, Vec3
from camkit.ids import (
    DataFileId,
    DocumentHandle,
    InstanceId,
    ToolKey,
    ToolLibraryId,
    WorkspaceId,
)
from camkit.workspace.preview import Overrides, Preview, ShopView, build
from camkit.workspace.state import Artifacts, WorkspaceState

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "plate"
LIBRARY_BYTES = (ROOT / "examples" / "fixture" / "shop-library.json").read_bytes()
LIB = ToolLibraryId("lib-1")
PLATE_LIB = ToolLibraryId("92a58884-3d8b-4d7f-b0bc-d4967576a011")
WS = WorkspaceId("ws-1")
DATA_FILE = DataFileId("urn:adsk.wipprod:dm.lineage:plate")
INSTANCE = InstanceId("inst-1")
SESSION = "session:" + "ab" * 16
STEP_SHA = "f" * 64
REVISION = "95d5e7ba-0000-4000-8000-000000000001"
ADAPTIVE_WARNING = (
    "Top height is below the stock in the cutting area. First stepdown might "
    "exceed Maximum Roughing Stepdown.\n"
)

# Plate A's export passes, in order (signature prefixes).
FACING, POCKET = "8d551bf6db7931e8", "95c4ad6e00e89c2e"
ENDMILL, DRILL6, DRILL5 = "f16fc51603b85bc2", "9febe7b3dc4b2837", "2a98821ad5ece5d1"
FACING_ROUGH = f"facing.1.{ENDMILL}.{FACING}"
ADAPTIVE = f"adaptive.1.{ENDMILL}.{POCKET}"
FINISH_FACING = f"facing.2.{ENDMILL}.{FACING}"
FLOOR = f"floor.1.{ENDMILL}.{POCKET}"
WALL = f"wall.1.{ENDMILL}.{POCKET}"
THROUGH = f"drill.1.{DRILL6}.3d3c2feb2d3fd8e6+dd36dbf383759577"
BLIND = f"drill.2.{DRILL5}.3c3886665135981c"
SIGNATURES = (FACING_ROUGH, ADAPTIVE, FINISH_FACING, FLOOR, WALL, THROUGH, BLIND)

# Parameters a strategy lacks (live, Fusion 2706.1.17, executor notes).
LACKS: Mapping[str, frozenset[str]] = {
    "face": frozenset(
        {"useShaftAndHolder", "smoothingFilter", "legacySmoothingFilterTolerance"}
    ),
    "adaptive": frozenset({"feedHeight_mode", "feedHeight_offset"}),
    "flat": frozenset(
        {
            "feedHeight_mode",
            "feedHeight_offset",
            "allowRapidRetract",
            "keepToolDown",
            "legacySmoothingFilterTolerance",
        }
    ),
    "contour2d": frozenset(
        {
            "useShaftAndHolder",
            "useShaft",
            "shaftClearance",
            "useHolder",
            "holderClearance",
        }
    ),
    "drill": frozenset({"allowRapidRetract", "smoothingFilter", "tool_rampAngle"}),
}
DISABLED: Mapping[str, Mapping[str, JSONValue]] = {
    "contour2d": {"numberOfFinishingStepovers": 1}
}
"""Disabled parameters: the write is taken, the value reads its own."""

# --------------------------------------------------------------------------
# Tools (also used by test_tools)

ENTRY_TOOLS: Mapping[int, tuple[str, str, float, int]] = {
    0: ("Fixture spot drill 6mm 90deg", "SpotDrill", 6.0, 1),
    1: ("Fixture drill 6mm", "DrillBit", 6.0, 2),
    2: ("Fixture drill 5mm", "DrillBit", 5.0, 3),
    3: ("Fixture drill 4mm", "DrillBit", 4.0, 4),
    4: ("Fixture flat end mill 6mm", "FlatEndmill", 6.0, 5),
    5: ("Fixture flat end mill 12mm", "FlatEndmill", 12.0, 6),
}


def library_entries() -> list[dict[str, object]]:
    return cast(list[dict[str, object]], json.loads(LIBRARY_BYTES)["data"])


def plan_tool(entry: int, *, key: str | None = None, guid: bool = True) -> PlanTool:
    name, kind, diameter, number = ENTRY_TOOLS[entry]
    g = str(library_entries()[entry]["guid"]) if guid else None
    return PlanTool(
        key=ToolKey(key or f"t{entry}"),
        source=FusionToolSource(LIB, entry, g),
        assembly=ToolAssembly(
            name, kind, "solid", diameter, 10.0, 2, None, 30.0, None, number
        ),
    )


SYNTHESIZED = PlanTool(
    ToolKey("ts"),
    SynthesizedToolSource(),
    ToolAssembly("Synth", "DrillBit", "solid", 6.0, 10, 2, None, 30, None, None),
)


def library_with(entry: int, dotted: str, value: object) -> bytes:
    """The fixture library with one field of one entry changed."""
    lib = json.loads(LIBRARY_BYTES)
    node = lib["data"][entry]
    *path, last = dotted.split(".")
    for p in path:
        node = node[p]
    node[last] = value
    return json.dumps(lib).encode()


# --------------------------------------------------------------------------
# Plate A records


def report() -> Report:
    raw = json.loads((FIXTURES / "maps" / "plate_a_part.json").read_text())
    return _decode.report(PartResponse.from_dict(raw), source_digest=STEP_SHA)


def plan(
    *,
    remint: bool = False,
    plan_id: str | None = None,
    preparation_id: str | None = None,
) -> Plan:
    """Plate A's plan 71dc3d2f; ``remint`` gives every action a new id, as the
    Engine did when the plan's toolpaths were calculated; ``plan_id`` makes it
    another plan; ``preparation_id`` another preparation than the report's."""
    raw = json.loads((FIXTURES / "cam_export" / "plate_a_top_plan.json").read_text())
    if plan_id is not None:
        raw["planId"] = plan_id
    if preparation_id is not None:
        raw["planSpec"]["preparationId"] = preparation_id
    if remint:
        for s in raw["setups"]:
            for a in s["actions"]:
                a["actionId"] = str(uuid.uuid4())
    return _decode.plan(PlanResponse.from_dict(raw), report=report())


def export() -> CamExport:
    return read_export(FIXTURES / "cam_export" / "plate_a_top.zip")


@dataclass(frozen=True, slots=True)
class FakeSource:
    capture_id: int = 1
    document_id: DataFileId = DATA_FILE
    document_version: str = "ver-3"
    occurrence_path: str = ""
    body_name: str = "Body1"
    body_revision: str = REVISION
    placement: RigidTransform = field(default_factory=RigidTransform.identity)
    digest: str = STEP_SHA


def workspace_state(root: Path, library: bytes = LIBRARY_BYTES) -> WorkspaceState:
    state = WorkspaceState.open(root)
    state.initialize(data_file_id=DATA_FILE, document_name="Plate")
    artifact = Artifacts(root / "artifacts").put(library, ".json")
    state.record_library_snapshot(
        PLATE_LIB, digest=hashlib.sha256(library).hexdigest(), artifact=artifact
    )
    step = Artifacts(root / "artifacts").put(b"ISO-10303-21;", ".step")
    state.add_capture(
        host="fusion",
        document_id=DATA_FILE,
        document_version="ver-3",
        occurrence_path="",
        body_name="Body1",
        body_revision=REVISION,
        placement=RigidTransform.identity(),
        export_settings="{}",
        step_sha256=STEP_SHA,
        artifact=step,
        document_modified=False,
    )
    return state


def make_preview(
    host: ExecHost,
    state: WorkspaceState,
    *,
    the_plan: Plan | None = None,
    max_rpm: int | None = None,
    presets: Mapping[str, tuple[str, ...]] | None = None,
    overrides: Overrides | None = None,
    frame: Frame | None = None,
    assume_independent: Sequence[str] = (),
    the_export: CamExport | None = None,
    setup: int = 0,
    holds: Sequence[Hold] = (),
) -> Preview:
    p = the_plan or plan()
    return build(
        host=host,
        state=state,
        workspace_id=WS,
        live=host.context(),
        source=FakeSource(),
        plan=p,
        setup=p.setups[setup],
        export=the_export or export(),
        holds=holds,
        frame=frame,
        shop=ShopView(
            max_rpm=max_rpm,
            presets=presets if presets is not None else {},
            sources={"machine": "shop.toml"},
        ),
        overrides=overrides,
        assume_independent=assume_independent,
    )


# --------------------------------------------------------------------------
# The host


@dataclass
class FakeOp:
    operation_id: int
    name: str
    strategy: str
    setup_id: int
    tool_index: int
    tool_sha: str
    preset: str | None
    params: dict[str, dict[str, JSONValue]] = field(default_factory=dict)
    attributes: dict[str, str] = field(default_factory=dict)
    state: dict[str, JSONValue] = field(default_factory=dict)


@dataclass
class FakeSetup:
    setup_id: int
    name: str
    wcs: Frame
    lower: Vec3
    upper: Vec3
    attributes: dict[str, str] = field(default_factory=dict)
    stock_mode: str = "fixedbox"
    children: list[int] = field(default_factory=list)
    """Operation and note ids in CAM tree order."""


@dataclass
class FakeNote:
    operation_id: int
    setup_id: int
    name: str
    text: str
    attributes: dict[str, str]


def _no_toolpath() -> dict[str, JSONValue]:
    return {
        "operation_state": 3,
        "has_toolpath": False,
        "is_toolpath_valid": False,
        "is_generating": False,
        "is_suppressed": False,
        "has_error": False,
        "has_warning": False,
        "machining_time": None,
        "nonfinite_toolpath": False,
    }


def _expression(value: JSONValue) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _reading(value: JSONValue) -> dict[str, JSONValue]:
    """A parameter reading as the add-in reports it."""
    text = _expression(value)
    out: dict[str, JSONValue] = {"expression": text, "is_editable": True}
    if isinstance(value, bool | int):
        out["value"] = value
    elif text.endswith(" mm"):
        mm = float(text.split()[0])
        out.update({"value": mm / 10, "value_mm": mm, "value_type": 1})
    elif text.startswith("'"):
        out["value"] = text.strip("'")
    else:
        out["value"] = text
    return out


class ExecHost:
    """The apply ``Host`` port over an in-memory CAM document."""

    def __init__(self, *, library: bytes = LIBRARY_BYTES) -> None:
        self.revision = REVISION
        self.session = SESSION
        self.document_name = "CAM Kit integration plate"
        self.library = library
        self.cam = True
        """False: a part opened from STEP, with no Manufacture data yet."""
        self.has_machine: bool | None = False
        self.setups: dict[int, FakeSetup] = {}
        self.ops: dict[int, FakeOp] = {}
        self.helper = False
        self.drawings: set[str] = set()
        self.sheets: set[str] = set()
        self.next_id = 2
        self.calls: list[str] = []
        self.faults: dict[str, list[Callable[[dict[str, JSONValue]], None]]] = {}
        self.refusals: dict[str, str] = {}
        """Spec strategy or name -> refusal code for ``kit_exec_operation``."""
        self.generations: dict[str, int] = {}
        self.listing_ok = True
        self.notes: dict[str, FakeNote] = {}
        """Kit notes (Manual NC comments) by logical id."""
        self.orientations: dict[str, JSONValue] = {}
        """Operation name -> the tool orientation it was made with."""
        self.flags: dict[str, Callable[[FakeOp], tuple[bool, str | None]]] = {}
        """Operation name prefix -> (has a path, warning) once generated, from
        its parameters: Fusion's verdict on it."""
        self.slow: set[str] = set()
        """Operation name prefixes that stay generating on every poll."""

    # -- fault injection -----------------------------------------------------

    def on(self, tool: str, action: Callable[[dict[str, JSONValue]], None]) -> None:
        """Run ``action(arguments)`` once at the start of the next ``tool`` call."""
        self.faults.setdefault(tool, []).append(action)

    def switch_document(self) -> None:
        self.session = "session:" + "cd" * 16
        self.document_name = "Other part"

    def count(self, tool: str) -> int:
        return sum(1 for c in self.calls if c == tool)

    def op_named(self, prefix: str) -> FakeOp:
        hits = [o for o in self.ops.values() if o.name.startswith(prefix)]
        assert len(hits) == 1, [o.name for o in self.ops.values()]
        return hits[0]

    def _guard(self, document: DocumentHandle | str | None) -> None:
        if document is not None and str(document).split("/", 1)[1] != self.session:
            raise FusionError("stale_document", "The active document changed.")

    # -- reads ---------------------------------------------------------------

    @property
    def instance_id(self) -> InstanceId:
        return INSTANCE

    @property
    def handle(self) -> DocumentHandle:
        return DocumentHandle(f"{INSTANCE}/{SESSION}")

    def context(self, *, max_targets: int = 200) -> DocumentContext:
        self.calls.append("context")
        target = {
            "occurrence_path": "",
            "is_root": True,
            "component_name": "Plate",
            "body_name": "Body1",
            "body_revision": self.revision,
            "transform_mm": list(RigidTransform.identity().to_matrix4()),
        }
        return DocumentContext.decode(
            INSTANCE,
            {
                "document": {
                    "name": self.document_name,
                    "session_handle": self.session,
                    "is_saved": True,
                    "is_modified": False,
                    "data_file": {
                        "id": DATA_FILE,
                        "version_id": "ver-3",
                        "version_number": 3,
                    },
                },
                "has_cam": self.cam,
                "workspace_id": "CAMEnvironment",
                "selection": {"count": 0, "items": [], "truncated": False},
                "targets": [target],
                "targets_total": 1,
                "targets_truncated": False,
                "occurrence_walk_complete": True,
                "default_target": "",
                "default_reason": "single-solid root",
            },
        )

    def document_tools(self) -> ToolLibrary:
        self.calls.append("document_tools")
        if not self.cam:
            raise FusionError("no_cam_product", "This document has no CAM product.")
        return ToolLibrary.decode(
            {
                "source": "document",
                "url": None,
                "json": self.library.decode(),
                "sha256": hashlib.sha256(self.library).hexdigest(),
            }
        )

    def _tool_row(self, op: FakeOp) -> dict[str, object]:
        entry = json.loads(self.library)["data"][op.tool_index]
        return {
            "description": entry["description"],
            "number": entry["post-process"]["number"],
            "type": entry["type"],
            "diameter_mm": entry["geometry"]["DC"],
            "guid": entry["guid"],
            "json_sha256": op.tool_sha,
        }

    def _op_row(self, op: FakeOp, names: Sequence[str] | None) -> dict[str, object]:
        setup = self.setups.get(op.setup_id)
        wanted = (
            op.params
            if names is None
            else {n: op.params.get(n, {"missing": True}) for n in names}
        )
        return {
            "found": True,
            "operation_id": op.operation_id,
            "name": op.name,
            "strategy": op.strategy,
            "setup_name": None if setup is None else setup.name,
            "setup_id": op.setup_id,
            "tool": self._tool_row(op),
            "preset_name": op.preset,
            "parameters": wanted,
            "selected_faces": [],
            "selected_other_count": 1,
            "state": {"name": op.name, "strategy": op.strategy, **op.state},
            "attributes": dict(op.attributes),
            "setup": None if setup is None else self._setup_row(setup),
        }

    def operations(
        self,
        operation_ids: Sequence[int],
        parameter_names: Sequence[str] = (),
        *,
        all_parameters: bool = False,
    ) -> OperationList:
        self.calls.append("operations")
        rows: list[object] = []
        for i in operation_ids:
            op = self.ops.get(int(i))
            if op is None:
                rows.append({"found": False, "operation_id": int(i)})
            else:
                rows.append(
                    self._op_row(op, None if all_parameters else list(parameter_names))
                )
        return OperationList.decode({"operations": rows})

    def find_owned(self) -> OwnedList:
        self.calls.append("find_owned")
        rows: list[object] = []
        for s in self.setups.values():
            if s.attributes:
                rows.append(
                    {
                        "kind": "setup",
                        "operation_id": s.setup_id,
                        "name": s.name,
                        "setup_name": None,
                        "attributes": dict(s.attributes),
                    }
                )
        for op in self.ops.values():
            if op.attributes:
                rows.append(
                    {
                        "kind": "operation",
                        "operation_id": op.operation_id,
                        "name": op.name,
                        "setup_name": self.setups[op.setup_id].name,
                        "attributes": dict(op.attributes),
                    }
                )
        for note in self.notes.values():
            rows.append(
                {
                    "kind": "operation",
                    "operation_id": note.operation_id,
                    "name": note.name,
                    "setup_name": self.setups[note.setup_id].name,
                    "attributes": dict(note.attributes),
                }
            )
        return OwnedList.decode({"owned": rows})

    def operation_list(
        self, *, document: DocumentHandle | str | None = None
    ) -> CamTree:
        return read_operation_list(self, document=document)

    def setup(self, setup: int | str) -> SetupRecord:
        return read_setup(self, setup)

    # -- the executor (as Fusion's own methods delegate) -----------------------

    def prepare_setup(
        self,
        name: str,
        target: CaptureTarget,
        *,
        wcs: Frame,
        stock_lower: Vec3,
        stock_upper: Vec3,
        owner: ex.Ownership,
        specs: Sequence[OperationSpec] = (),
        sheets: Mapping[str, bytes] | None = None,
        document: DocumentHandle | str,
        setup_id: int | None = None,
        stock_mode: ex.StockMode = "box",
        previous_setup_id: int | None = None,
    ) -> ex.PreparedSetup:
        return ex.prepare_setup(
            self,
            name,
            target,
            wcs=wcs,
            stock_lower=stock_lower,
            stock_upper=stock_upper,
            owner=owner,
            specs=specs,
            sheets=sheets,
            document=document,
            setup_id=setup_id,
            stock_mode=stock_mode,
            previous_setup_id=previous_setup_id,
        )

    def replace_notes(
        self,
        setup_id: int,
        notes: Sequence[ex.Note],
        *,
        workspace_id: str,
        mutation_id: str,
        document: DocumentHandle | str,
    ) -> tuple[ex.NoteRow, ...]:
        return ex.replace_notes(
            self,
            setup_id,
            notes,
            workspace_id=workspace_id,
            mutation_id=mutation_id,
            document=document,
        )

    def execute_operation(
        self,
        setup_id: int,
        target: CaptureTarget,
        spec: OperationSpec,
        *,
        tool: ex.ExecTool,
        owner: ex.Ownership,
        preset: str | None = None,
        feeds: Sequence[ParameterWrite] = (),
        document: DocumentHandle | str,
        before: int | None = None,
    ) -> ex.OperationOutcome:
        return ex.execute_operation(
            self,
            setup_id,
            target,
            spec,
            tool=tool,
            owner=owner,
            preset=preset,
            feeds=feeds,
            document=document,
            before=before,
        )

    def mark_owned(
        self,
        operation_id: int,
        *,
        kind: str = "operation",
        workspace_id: str,
        logical_id: str,
        mutation_id: str,
        document: DocumentHandle | str | None = None,
    ) -> Mapping[str, str]:
        self.calls.append("mark_owned")
        self._guard(document)
        node: FakeOp | FakeSetup = (
            self.setups[operation_id] if kind == "setup" else self.ops[operation_id]
        )
        node.attributes = {
            "workspace_id": workspace_id,
            "logical_id": logical_id,
            "mutation_id": mutation_id,
        }
        return dict(node.attributes)

    # -- host tools ------------------------------------------------------------

    def import_tools(
        self, library_json: bytes | str, *, document: DocumentHandle | str
    ) -> ToolImport:
        """Add the tools whose GUID the library lacks, like the host: a GUID
        present with other JSON is a conflict, and an added tool's ``GRADE``
        is rewritten as Fusion does."""
        self.calls.append("kit_tool_library_import")
        self._guard(document)
        if not self.cam:
            raise FusionError("no_cam_product", "This document has no CAM product.")
        text = library_json if isinstance(library_json, str) else library_json.decode()
        have = json.loads(self.library)
        stored = {t.get("guid"): t for t in have["data"]}
        rows: list[dict[str, object]] = []
        for i, tool in enumerate(json.loads(text)["data"]):
            status = "present" if tool["guid"] in stored else "added"
            if status == "present" and stored[tool["guid"]] != tool:
                raise FusionError(
                    "tool_conflict", f"Tool {tool['guid']} is present with other JSON"
                )
            if status == "added":
                have["data"].append({**tool, "GRADE": "Mill Generic"})
            index = [t.get("guid") for t in have["data"]].index(tool["guid"])
            rows.append(
                {
                    "entry": i,
                    "guid": tool["guid"],
                    "status": status,
                    "index": index,
                    "json_sha256": "",
                }
            )
        self.library = json.dumps(have).encode()
        return ToolImport.decode(
            {
                "tools": rows,
                "tool_count": len(have["data"]),
                "library_sha256": hashlib.sha256(self.library).hexdigest(),
            }
        )

    def call(
        self,
        tool: str,
        arguments: Mapping[str, JSONValue] | None = None,
        *,
        document: DocumentHandle | str | None = None,
        timeout_s: float | None = None,
    ) -> JSONValue:
        self.calls.append(tool)
        args = dict(arguments or {})
        hooks = self.faults.get(tool)
        if hooks:
            hooks.pop(0)(args)
        if tool == "view_switch_workspace":
            self.cam = self.cam or args.get("workspace") == "manufacture"
            return {"ok": True}
        if tool == "kit_exec_prepare":
            self._guard(document)
            return cast(JSONValue, self._prepare(args))
        if tool == "kit_exec_operation":
            self._guard(document)
            return cast(JSONValue, self._operation(args))
        if tool == "kit_exec_notes":
            self._guard(document)
            return cast(JSONValue, self._notes(args))
        if tool == "kit_exec_toolpath_stats":
            ids = cast(list[int], args["operation_ids"])
            return cast(JSONValue, {"operations": [self._stats(i) for i in ids]})
        if tool == "cam_edit_operation":
            self._guard(document)
            op = self._by_name(str(args["operation"]))
            params = args.get("parameters")
            if isinstance(params, dict):
                for k, e in params.items():
                    op.params[k] = _reading(str(e))
            return {"ok": True}
        if tool == "cam_generate":
            self._guard(document)
            op = self._by_name(str(args["target"]))
            handle = f"gen{len(self.generations) + 1}"
            self.generations[handle] = op.operation_id
            op.state["is_generating"] = True
            return {"launched": True, "handle": handle}
        if tool == "cam_get_status":
            asked = args.get("handle")
            if isinstance(asked, str):
                if asked not in self.generations:
                    raise FusionError("host_error", f"No generation {asked}")
                name = self.ops[self.generations[asked]].name
                if any(name.startswith(p) for p in self.slow):
                    return {"handle": asked, "completed": False}
                self._finish(self.generations.pop(asked))
                return {"handle": asked, "completed": True}
            return {"handle": None, "completed": True}
        if tool == "kit_operation_list":
            if not self.listing_ok:
                raise FusionError("host_error", "listing unavailable")
            nodes = self._tree_rows()
            offset, limit = int(str(args["offset"])), int(str(args["limit"]))
            page = nodes[offset : offset + limit]
            end = offset + len(page)
            return cast(
                JSONValue,
                {
                    "session_handle": self.session,
                    "total": len(nodes),
                    "offset": offset,
                    "next_offset": end if end < len(nodes) else None,
                    "nodes": page,
                },
            )
        if tool == "kit_setup_read":
            return cast(JSONValue, self._setup_read(args))
        raise FusionError("host_incompatible", f"unknown tool {tool}")

    def _new_id(self) -> int:
        self.next_id += 1
        return self.next_id - 1

    def _prepare(self, args: dict[str, JSONValue]) -> dict[str, object]:
        if args["revision"] != self.revision:
            raise FusionError("revision_changed", "body revision changed")
        name = str(args["name"])
        owner = {
            "workspace_id": str(args["workspace_id"]),
            "logical_id": str(args["logical_id"]),
            "mutation_id": str(args["mutation_id"]),
        }
        adopted = args.get("setup_id")
        if adopted is not None:
            # As the add-in: stamp an existing setup, create nothing.
            found = self.setups.get(int(cast(int, adopted)))
            if found is None:
                raise FusionError("not_found", f"Setup {adopted} is not there")
            if found.name != name:
                raise FusionError("name_mismatch", f"Setup {adopted} is {found.name}")
            if found.attributes and found.attributes != owner:
                raise FusionError("ownership_mismatch", "other markers")
            sid = found.setup_id
        else:
            if any(s.name == name for s in self.setups.values()):
                raise FusionError("name_clash", f"a setup is named {name!r}")
            continuing = args.get("stock_mode") == "continue"
            if continuing:
                last = max(self.setups) if self.setups else None
                if last is None or args.get("previous_setup_id") != last:
                    raise FusionError("previous_setup_not_last", "not the last setup")
            sid = self._new_id()
            wcs = Frame(
                Vec3.of(cast(list[float], args["origin_mm"])),
                Vec3.of(cast(list[float], args["x_axis"])),
                Vec3.of(cast(list[float], args["z_axis"])),
            )
            self.setups[sid] = FakeSetup(
                sid,
                name,
                wcs,
                Vec3.of(cast(list[float], args["stock_wcs_lower_mm"])),
                Vec3.of(cast(list[float], args["stock_wcs_upper_mm"])),
                stock_mode="previoussetup" if continuing else "fixedbox",
            )
            hooks = self.faults.get("kit_exec_prepare:created")
            if hooks:
                hooks.pop(0)(args)  # a crash after creation, before stamping
        self.setups[sid].attributes = owner
        created = not self.helper
        self.helper = True
        rows: list[dict[str, object]] = []
        for d in cast(list[dict[str, JSONValue]], args.get("drawings") or []):
            key = str(d["key"])
            status = "present" if key in self.drawings else "drawn"
            self.drawings.add(key)
            selection = d.get("selection")
            kind = selection["kind"] if isinstance(selection, dict) else "axes"
            rows.append({"key": key, "kind": kind, "status": status})
        sheets = []
        for s in cast(list[dict[str, JSONValue]], args.get("sheets") or []):
            self.sheets.add(str(s["entry"]))
            sheets.append({"entry": s["entry"], "status": "imported", "faces": 9})
        return {
            "setup": self._setup_row(self.setups[sid]),
            "setup_attributes": dict(self.setups[sid].attributes),
            "helper": {
                "name": "Toolpath helper geometry",
                "occurrence_path": "Toolpath helper geometry:1",
                "created": created,
                "visible": False,
                "attributes": {},
            },
            "drawings": rows,
            "sheets": sheets,
            "body_revision_after": self.revision,
        }

    def _operation(self, args: dict[str, JSONValue]) -> dict[str, object]:
        spec = cast(dict[str, JSONValue], args["spec"])
        name, strategy = str(spec["name"]), str(spec["strategy"])
        for k in (strategy, name):
            if k in self.refusals:
                raise FusionError(self.refusals[k], f"refused {name}")
        if args["revision"] != self.revision:
            raise FusionError("revision_changed", "body revision changed")
        setup = self.setups.get(int(cast(int, args["setup_id"])))
        if setup is None:
            raise FusionError("not_found", "no such setup")
        if setup.attributes.get("workspace_id") != args["workspace_id"]:
            raise FusionError("setup_not_owned", "not owned")
        if any(o.name == name for o in self.ops.values()):
            raise FusionError("name_clash", f"An operation named '{name}' exists.")
        index = int(cast(int, args["tool_index"]))
        sha = self.document_tools().entry_sha256(index)
        if sha != args["tool_entry_sha256"]:
            raise FusionError("tool_changed", "the document tool changed")
        selection = spec.get("selection")
        if "tool_orientation" in spec:
            self.orientations[name] = spec["tool_orientation"]
        if isinstance(selection, dict) and selection["kind"] in ("curves", "points"):
            if not self.helper:
                raise FusionError("helper_missing", "call kit_exec_prepare first")
            self.drawings.add(name)
        lacks = LACKS.get(strategy, frozenset())
        disabled = DISABLED.get(strategy, {})
        params: dict[str, dict[str, JSONValue]] = {}
        skipped: list[str] = []
        mismatches: list[dict[str, JSONValue]] = []
        for w in cast(list[dict[str, JSONValue]], spec["writes"]):
            wname = str(w["name"])
            if wname in lacks and w["stage"] == "optional":
                skipped.append(wname)
                continue
            params[wname] = _reading(w["value"])
            if wname in disabled:
                params[wname].update({"is_editable": False, "value": disabled[wname]})
                mismatches.append(
                    {
                        "name": wname,
                        "written": w["value"],
                        "read": disabled[wname],
                        "expression": _expression(w["value"]),
                        "is_editable": False,
                    }
                )
        preset = str(args.get("preset_name") or "") or None
        op = FakeOp(
            self._new_id(),
            name,
            strategy,
            setup.setup_id,
            index,
            sha,
            preset,
            params,
            state=_no_toolpath(),
        )
        self.ops[op.operation_id] = op
        setup.children.append(op.operation_id)
        hooks = self.faults.get("kit_exec_operation:created")
        if hooks:
            hooks.pop(0)(args)  # a crash after creation, before stamping
        op.attributes = {
            "workspace_id": str(args["workspace_id"]),
            "logical_id": str(args["logical_id"]),
            "mutation_id": str(args["mutation_id"]),
        }
        placement = None
        before = args.get("before_id")
        if before is not None:
            # As the add-in: only before a kit operation of the workspace in
            # the same setup; otherwise it stays last.
            anchor = self.ops.get(int(cast(int, before)))
            placement = {"before_id": before, "placed": False, "error": None}
            if (
                anchor is None
                or anchor.setup_id != setup.setup_id
                or anchor.attributes.get("workspace_id") != args["workspace_id"]
                or anchor.operation_id not in setup.children
            ):
                placement["error"] = f"operation {before} is not a kit operation here"
            else:
                setup.children.remove(op.operation_id)
                setup.children.insert(
                    setup.children.index(anchor.operation_id), op.operation_id
                )
                placement["placed"] = True
        hooks = self.faults.get("kit_exec_operation:stamped")
        if hooks:
            hooks.pop(0)(args)  # a timeout after the whole call landed
        return {
            **self._op_row(op, list(params)),
            "placement": placement,
            "is_generation_allowed": True,
            "skipped": skipped,
            "shaft_and_holder_mode": None
            if spec.get("shaft_and_holder_mode") is None
            else "set",
            "selection": None
            if not isinstance(selection, dict)
            else {"kind": selection["kind"], "param": selection["param"]},
            "mismatches": mismatches,
        }

    def _notes(self, args: dict[str, JSONValue]) -> dict[str, object]:
        """As the add-in: keep the same, delete the rest of the workspace's
        notes in the setup, make the missing ones."""
        sid = int(cast(int, args["setup_id"]))
        setup = self.setups.get(sid)
        if (
            setup is None
            or setup.attributes.get("workspace_id") != args["workspace_id"]
        ):
            raise FusionError("setup_not_owned", "not owned")
        wanted = {
            str(n["logical_id"]): (str(n["name"]), str(n["text"]))
            for n in cast(list[dict[str, JSONValue]], args["notes"])
        }
        rows: list[dict[str, object]] = []
        for lid, note in list(self.notes.items()):
            if note.setup_id != sid:
                continue
            if wanted.get(lid) == (note.name, note.text):
                rows.append(
                    {
                        "logical_id": lid,
                        "status": "kept",
                        "operation_id": note.operation_id,
                    }
                )
                continue
            del self.notes[lid]
            setup.children.remove(note.operation_id)
            rows.append(
                {
                    "logical_id": lid,
                    "status": "deleted",
                    "operation_id": note.operation_id,
                }
            )
        for lid, (name, text) in wanted.items():
            if lid in self.notes:
                continue
            note = FakeNote(
                self._new_id(),
                sid,
                name,
                text,
                {
                    "workspace_id": str(args["workspace_id"]),
                    "logical_id": lid,
                    "mutation_id": str(args["mutation_id"]),
                },
            )
            self.notes[lid] = note
            setup.children.append(note.operation_id)
            rows.append(
                {
                    "logical_id": lid,
                    "status": "created",
                    "operation_id": note.operation_id,
                }
            )
        return {"setup_id": sid, "notes": rows}

    def _flag(self, op: FakeOp) -> tuple[bool, str | None]:
        for prefix, judge in self.flags.items():
            if op.name.startswith(prefix):
                return judge(op)
        return True, ADAPTIVE_WARNING if op.strategy == "adaptive" else None

    def _stats(self, operation_id: int) -> dict[str, object]:
        op = self.ops.get(operation_id)
        if op is None:
            return {"operation_id": operation_id, "found": False}
        valid = op.state.get("operation_state") == 0
        return {
            "operation_id": operation_id,
            "found": True,
            "name": op.name,
            "strategy": op.strategy,
            "operation_state": op.state.get("operation_state"),
            "has_toolpath": op.state.get("has_toolpath"),
            "is_toolpath_valid": op.state.get("is_toolpath_valid"),
            "machining_time_s": op.state.get("machining_time"),
            "feed_distance_mm": 100.0 if valid else None,
            "rapid_distance_mm": 10.0 if valid else None,
            "error": None,
            "warning": self._flag(op)[1] if valid else None,
        }

    def _finish(self, operation_id: int) -> None:
        op = self.ops[operation_id]
        path, warning = self._flag(op)
        op.state.update(
            {
                "operation_state": 0,
                "has_toolpath": path,
                "is_toolpath_valid": True,
                "is_generating": False,
                "has_warning": warning is not None,
                "machining_time": 6.53 if path else 0.0,
            }
        )

    def _by_name(self, name: str) -> FakeOp:
        """Upstream resolution of a 'Setup / operation' path."""
        setup, _, leaf = name.rpartition(" / ")
        hits = [
            op
            for op in self.ops.values()
            if op.name == leaf
            and op.setup_id in self.setups
            and self.setups[op.setup_id].name == setup
        ]
        if len(hits) != 1:
            raise FusionError("host_error", f"{len(hits)} operations named {name!r}")
        return hits[0]

    def _setup_row(self, s: FakeSetup) -> dict[str, object]:
        def v(x: Vec3) -> list[float]:
            return [x.x, x.y, x.z]

        return {
            "setup_id": s.setup_id,
            "name": s.name,
            "wcs": {
                "origin_mm": v(s.wcs.origin),
                "x_axis": v(s.wcs.x_axis),
                "z_axis": v(s.wcs.z_axis),
                "matrix_mm": list(s.wcs.to_parent().to_matrix4()),
            },
            "stock": {"wcs_lower_mm": v(s.lower), "wcs_upper_mm": v(s.upper)},
            "expressions": {}
            if s.stock_mode == "fixedbox"
            else {"job_stockMode": "'previoussetup'", "job_continueMachining": "true"},
        }

    def tree_order(self, setup_id: int) -> list[int]:
        """The setup's operation and note ids in CAM tree order (operations
        a test put in ``ops`` directly come last)."""
        s = self.setups[setup_id]
        notes = {n.operation_id for n in self.notes.values()}
        listed = [i for i in s.children if i in self.ops or i in notes]
        rest = sorted(
            i for i, o in self.ops.items() if o.setup_id == setup_id and i not in listed
        )
        return [*listed, *rest]

    def _tree_rows(self) -> list[dict[str, object]]:
        """``kit_operation_list`` rows: each setup, then its operations."""
        rows: list[dict[str, object]] = []
        for setup in self.setups.values():
            rows.append(
                {
                    "kind": "setup",
                    "operation_id": setup.setup_id,
                    "name": setup.name,
                    "path": setup.name,
                    "setup_id": None,
                    "setup_name": None,
                    "strategy": None,
                    "tool": None,
                    "state": {"is_suppressed": False, "is_active": False},
                    "attributes": dict(setup.attributes),
                    "order": len(rows),
                }
            )
            for i in self.tree_order(setup.setup_id):
                op = self.ops.get(i)
                if op is None:
                    continue
                rows.append(
                    {
                        "kind": "operation",
                        "operation_id": op.operation_id,
                        "name": op.name,
                        "path": f"{setup.name} / {op.name}",
                        "setup_id": op.setup_id,
                        "setup_name": setup.name,
                        "strategy": op.strategy,
                        "tool": self._tool_row(op),
                        "state": {
                            k: op.state.get(k)
                            for k in ("operation_state", "is_suppressed")
                        },
                        "attributes": dict(op.attributes),
                        "order": len(rows),
                    }
                )
        return rows

    def _setup_read(self, args: Mapping[str, JSONValue]) -> dict[str, object]:
        sid, name = args.get("setup_id"), args.get("name")
        hits = [
            s
            for s in self.setups.values()
            if (s.setup_id == sid if sid is not None else s.name == name)
        ]
        if not hits:
            raise FusionError("not_found", f"No setup {sid or name!r}")
        s = hits[0]
        return {
            **self._setup_row(s),
            "models": [
                {
                    "occurrence_path": "",
                    "body_name": "Body1",
                    "body_revision": self.revision,
                }
            ],
            "stock_mode": "fixedbox",
            "has_machine": self.has_machine,
            "machine": None,
            "is_active": False,
            "operation_ids": self.tree_order(s.setup_id),
            "attributes": dict(s.attributes),
        }
