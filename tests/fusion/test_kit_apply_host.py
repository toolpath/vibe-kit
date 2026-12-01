"""The kit_apply host handlers against a mocked ``adsk`` and fake upstream modules.

A small simulation stands in for Fusion: a document tool library, setups whose
WCS and stock follow their parameters the way Fusion 2706.1.17 was measured to
(model box and stock bounds in WCS coordinates, cm; the WCS matrix in world
mm), operations with direct face and pocket selections, and a body whose faces
read back by ``tempId``. The ``expect_document`` guard itself is upstream's; it
is exercised against the assembled add-in in ``test_fusion_addin_artifact``.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import sys
import types
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from types import ModuleType, SimpleNamespace
from typing import cast
from unittest.mock import MagicMock

import pytest
from fusion_fakes import ADDIN_SOURCE, addin_package

type Vec = tuple[float, float, float]


# -- values and parameters ----------------------------------------------------------


class FValue:
    objectType = "adsk::cam::ParameterValue"


class FFloat(FValue):
    def __init__(self, value: float, kind: int = 1) -> None:
        self.value = value
        self.type = kind


class FBool(FValue):
    def __init__(self, value: bool) -> None:
        self.value = value


class FChoice(FValue):
    def __init__(self, value: str, choices: tuple[str, ...] = ()) -> None:
        self.value = value
        self.choices = choices

    def getChoices(self) -> tuple[bool, list[str], list[str]]:
        return True, list(self.choices), [f"'{c}'" for c in self.choices]


class FCad(FValue):
    def __init__(self, on_set: Callable[[list[object]], None] | None = None) -> None:
        self._value: list[object] = []
        self._on_set = on_set

    @property
    def value(self) -> list[object]:
        return list(self._value)

    @value.setter
    def value(self, value: list[object]) -> None:
        self._value = list(value)
        if self._on_set is not None:
            self._on_set(self._value)


@dataclass
class FPath:
    count: int


@dataclass
class FPocketSelection:
    inputGeometry: list[object] = field(default_factory=list)
    hasError: bool = False
    error: str = ""

    @property
    def outputGeometry(self) -> list[FPath]:
        return [FPath(0 if self.hasError else 8)]


class FSelections:
    def __init__(self, items: list[FPocketSelection], reject: bool = False) -> None:
        self._items = list(items)
        self._reject = reject

    @property
    def count(self) -> int:
        return len(self._items)

    def item(self, i: int) -> FPocketSelection:
        return self._items[i]

    def clear(self) -> None:
        self._items = []

    def createNewPocketSelection(self) -> FPocketSelection:
        sel = FPocketSelection(hasError=self._reject, error="no closed boundary")
        self._items.append(sel)
        return sel


class FContours(FValue):
    def __init__(self, reject: bool = False) -> None:
        self.applied: list[FPocketSelection] = []
        self.reject = reject

    def getCurveSelections(self) -> FSelections:
        return FSelections(self.applied, self.reject)

    def applyCurveSelections(self, selections: FSelections) -> None:
        self.applied = [selections.item(i) for i in range(selections.count)]


class FParam:
    def __init__(
        self,
        name: str,
        expression: str,
        value: FValue | Callable[[], FValue] | None,
        on_set: Callable[[str], None] | None = None,
    ) -> None:
        self.name = name
        self._expression = expression
        self._value = value
        self._on_set = on_set
        self.error = ""
        self.isEditable = True

    @property
    def value(self) -> FValue | None:
        v = self._value
        return v() if callable(v) else v

    @property
    def expression(self) -> str:
        return self._expression

    @expression.setter
    def expression(self, text: str) -> None:
        self._expression = text
        current = self.value
        if isinstance(current, FChoice):
            current.value = text.strip("'")
        elif isinstance(current, FBool):
            current.value = text == "true"
        if self._on_set is not None:
            self._on_set(text)


class FParams:
    def __init__(self, params: list[FParam]) -> None:
        self._by_name = {p.name: p for p in params}

    def itemByName(self, name: str) -> FParam | None:
        return self._by_name.get(name)

    def item(self, i: int) -> FParam:
        return list(self._by_name.values())[i]

    @property
    def count(self) -> int:
        return len(self._by_name)


# -- geometry ------------------------------------------------------------------------


@dataclass(frozen=True)
class FVector:
    x: float
    y: float
    z: float


class FEvaluator:
    def __init__(self, normal: Vec) -> None:
        self.normal = normal

    def getNormalAtPoint(self, point: object) -> tuple[bool, FVector]:
        return True, FVector(*self.normal)


class FFace:
    objectType = "adsk::fusion::BRepFace"

    def __init__(
        self,
        body: FBody,
        temp_id: int,
        normal: Vec | None,
        context: FOccurrence | None = None,
        native: FFace | None = None,
    ) -> None:
        self.body = body
        self.tempId = temp_id
        self.normal = normal
        self.assemblyContext = context
        self.nativeObject = native
        self.geometry = SimpleNamespace(surfaceType=0 if normal else 1)
        self.evaluator = FEvaluator(normal or (0.0, 0.0, 0.0))
        self.pointOnFace = object()

    def createForAssemblyContext(self, occ: FOccurrence) -> FFace:
        return FFace(self.body, self.tempId, self.normal, occ, self)


class FList:
    def __init__(self, items: list[object]) -> None:
        self._items = items

    @property
    def count(self) -> int:
        return len(self._items)

    def item(self, i: int) -> object:
        return self._items[i]


class FBody:
    objectType = "adsk::fusion::BRepBody"

    def __init__(
        self,
        normals: list[Vec | None],
        world_box: tuple[Vec, Vec],
        context: FOccurrence | None = None,
        native: FBody | None = None,
    ) -> None:
        self.name = "Body1"
        self.revisionId = "rev-1"
        self.isSolid = True
        self.world_box = world_box
        self.assemblyContext = context
        self.nativeObject = native
        self.parentComponent: object = None
        self._faces = (
            [FFace(self, i, n) for i, n in enumerate(normals)] if native is None else []
        )
        self.edges = FList([])

    @property
    def faces(self) -> FList:
        return FList(cast(list[object], self._faces))

    def createForAssemblyContext(self, occ: FOccurrence) -> FBody:
        proxy = FBody([], self.world_box, occ, self)
        proxy.parentComponent = self.parentComponent
        return proxy


class FOccurrence:
    def __init__(self, path: str, component: object) -> None:
        self.fullPathName = path
        self.component = component
        self.childOccurrences = FList([])
        self.attributes = FAttributes()


# -- tools, operations, setups --------------------------------------------------------


def _tool_json(guid: str, diameter: float = 6.0) -> str:
    return json.dumps({"guid": guid, "type": "flat end mill", "DC": diameter})


class FTool:
    def __init__(self, text: str) -> None:
        self._text = text
        self.description = "tool"
        self.parameters = FParams([FParam("tool_diameter", "6 mm", FFloat(0.6))])

    def toJson(self) -> str:
        return self._text


class FLibrary:
    def __init__(self, tools: list[FTool], refuse_add: bool = False) -> None:
        self.tools = tools
        self.refuse_add = refuse_add

    @property
    def count(self) -> int:
        return len(self.tools)

    def item(self, i: int) -> FTool:
        return self.tools[i]

    def add(self, tool: FTool) -> bool:
        if self.refuse_add:
            return False
        self.tools.append(tool)
        return True

    def toJson(self) -> str:
        return json.dumps({"data": [json.loads(t.toJson()) for t in self.tools]})


@dataclass
class FAttribute:
    groupName: str
    name: str
    value: str


class FAttributes:
    def __init__(self) -> None:
        self.rows: list[FAttribute] = []

    def itemsByGroup(self, group: str) -> list[FAttribute]:
        return [a for a in self.rows if a.groupName == group]

    def itemByName(self, group: str, name: str) -> FAttribute | None:
        return next((a for a in self.itemsByGroup(group) if a.name == name), None)

    def add(self, group: str, name: str, value: str) -> FAttribute:
        row = FAttribute(group, name, value)
        self.rows.append(row)
        return row


class FOperation:
    def __init__(self, op_id: int, name: str, strategy: str, tool: FTool) -> None:
        self.operationId = op_id
        self.name = name
        self.strategy = strategy
        self.tool: FTool | None = tool
        self.attributes = FAttributes()
        self.isSuppressed = False
        self.toolPreset = None
        self.parentSetup: FSetup | None = None
        self.hole_faces = FCad()
        self.pockets = FContours()
        self.parameters = FParams(
            [
                FParam("holeMode", "'hole-faces'", FChoice("hole-faces")),
                FParam("holeFaces", "false", self.hole_faces),
                FParam("pockets", "true", self.pockets),
            ]
        )
        self.deleted = False

    def deleteMe(self) -> bool:
        self.deleted = True
        return True


class FOperationInput:
    def __init__(self, strategy: str) -> None:
        self.strategy = strategy
        self.tool: FTool | None = None
        self.generationMode = 0
        self.displayName = ""


class FOperations:
    def __init__(self, cam: FCam, setup: FSetup) -> None:
        self._cam = cam
        self._setup = setup

    def createInput(self, strategy: str) -> FOperationInput:
        return FOperationInput(strategy)

    def add(self, op_input: FOperationInput) -> FOperation:
        assert op_input.tool is not None
        op = FOperation(
            self._cam.next_id(), op_input.displayName, op_input.strategy, op_input.tool
        )
        op.parentSetup = self._setup
        self._cam.operations.append(op)
        return op


_BOX_POINTS = ("top center", "center", "bottom 1")


class FMatrix:
    def __init__(self, cells: list[list[float]]) -> None:
        self.cells = cells

    def getCell(self, r: int, c: int) -> float:
        return self.cells[r][c]


def _dot(a: Vec, b: Vec) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross(a: Vec, b: Vec) -> Vec:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


class FSetup:
    """A milling setup whose WCS and stock follow its parameters."""

    def __init__(self, cam: FCam, op_id: int, name: str, models: list[FBody]) -> None:
        self.operationId = op_id
        self.name = name
        self.models = models
        self.deleted = False
        self.attributes = FAttributes()
        self.isSuppressed = False
        self.isActive = False
        self.machine: object = None
        self.operations = FOperations(cam, self)
        self.picks: dict[str, Vec] = {}
        e: dict[str, str] = {
            "wcs_orientation_mode": "'modelOrientation'",
            "wcs_orientation_flipZ": "false",
            "wcs_orientation_flipX": "false",
            "wcs_origin_mode": "'modelOrigin'",
            "wcs_origin_boxPoint": "'top center'",
            "job_stockMode": "'default'",
            "job_continueMachining": "false",
            "job_stockFixedX": "10 mm",
            "job_stockFixedY": "10 mm",
            "job_stockFixedZ": "10 mm",
            "job_stockFixedXMode": "'left'",
            "job_stockFixedYMode": "'front'",
            "job_stockFixedZMode": "'bottom'",
            "job_stockFixedXOffset": "0 mm",
            "job_stockFixedYOffset": "0 mm",
            "job_stockFixedZOffset": "0 mm",
        }
        params = [FParam(n, x, FChoice(x.strip("'"))) for n, x in e.items()]
        params[
            params.index(next(p for p in params if p.name == "wcs_origin_boxPoint"))
        ] = FParam(
            "wcs_origin_boxPoint", "'top center'", FChoice("top center", _BOX_POINTS)
        )
        for axis in ("Z", "X"):
            params.append(
                FParam(f"wcs_orientation_axis{axis}", "false", FCad(self._picker(axis)))
            )
        for k, axis in enumerate("XYZ"):
            for end, hi in (("Low", False), ("High", True)):
                params.append(
                    FParam(f"surface{axis}{end}", "", self._reader(self._surf, k, hi))
                )
                params.append(
                    FParam(f"stock{axis}{end}", "", self._reader(self._stock, k, hi))
                )
        model = FCad()
        model.value = cast(list[object], models)
        params.append(FParam("job_model", "true", model))
        self.parameters = FParams(params)

    def _expr(self, name: str) -> str:
        p = self.parameters.itemByName(name)
        assert p is not None
        return p.expression.strip("'")

    def _mm(self, name: str) -> float:
        return float(self._expr(name).removesuffix(" mm"))

    def _picker(self, axis: str) -> Callable[[list[object]], None]:
        def pick(value: list[object]) -> None:
            face = value[0]
            assert isinstance(face, FFace) and face.normal is not None
            self.picks[axis] = face.normal

        return pick

    @staticmethod
    def _reader(
        read: Callable[[int, bool], FFloat], k: int, hi: bool
    ) -> Callable[[], FValue]:
        return lambda: read(k, hi)

    def axes(self) -> tuple[Vec, Vec, Vec]:
        if self._expr("wcs_orientation_mode") == "modelOrientation":
            return (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)
        z = self.picks.get("Z", (0.0, 0.0, 1.0))
        x = self.picks.get("X", (1.0, 0.0, 0.0))
        if self._expr("wcs_orientation_flipZ") == "true":
            z = (-z[0], -z[1], -z[2])
        if self._expr("wcs_orientation_flipX") == "true":
            x = (-x[0], -x[1], -x[2])
        return x, _cross(z, x), z

    def _model_box(self) -> tuple[Vec, Vec]:
        """The model box in WCS axes, relative to the world origin."""
        lo, hi = self.models[0].world_box
        axes = self.axes()
        corners = [
            tuple(_dot((x, y, z), a) for a in axes)
            for x in (lo[0], hi[0])
            for y in (lo[1], hi[1])
            for z in (lo[2], hi[2])
        ]
        return (
            cast(Vec, tuple(min(c[k] for c in corners) for k in range(3))),
            cast(Vec, tuple(max(c[k] for c in corners) for k in range(3))),
        )

    def _stock_box(self) -> tuple[Vec, Vec]:
        m_lo, m_hi = self._model_box()
        if self._expr("job_stockMode") != "fixedbox":
            return m_lo, m_hi
        lo = cast(
            Vec,
            tuple(
                m_lo[k] - self._mm(f"job_stockFixed{a}Offset")
                for k, a in enumerate("XYZ")
            ),
        )
        size = [self._mm(f"job_stockFixed{a}") for a in "XYZ"]
        return lo, cast(Vec, tuple(lo[k] + size[k] for k in range(3)))

    def _origin_local(self) -> Vec:
        if self._expr("wcs_origin_mode") == "modelOrigin":
            return (0.0, 0.0, 0.0)
        lo, hi = self._stock_box()
        mid = [(lo[k] + hi[k]) / 2 for k in range(3)]
        point = self._expr("wcs_origin_boxPoint")
        if point == "top center":
            return (mid[0], mid[1], hi[2])
        if point == "center":
            return (mid[0], mid[1], mid[2])
        return lo

    def _surf(self, k: int, hi: bool) -> FFloat:
        box = self._model_box()
        return FFloat((box[1 if hi else 0][k] - self._origin_local()[k]) / 10)

    def _stock(self, k: int, hi: bool) -> FFloat:
        box = self._stock_box()
        return FFloat((box[1 if hi else 0][k] - self._origin_local()[k]) / 10)

    @property
    def workCoordinateSystem(self) -> FMatrix:
        x, y, z = self.axes()
        o_local = self._origin_local()
        o = [sum(o_local[j] * (x, y, z)[j][k] for j in range(3)) for k in range(3)]
        return FMatrix(
            [
                [x[0], y[0], z[0], o[0]],
                [x[1], y[1], z[1], o[1]],
                [x[2], y[2], z[2], o[2]],
                [0.0, 0.0, 0.0, 1.0],
            ]
        )

    def deleteMe(self) -> bool:
        self.deleted = True
        return True


class FSetupInput:
    def __init__(self) -> None:
        self.models: list[FBody] = []
        self.name = ""


class FSetups:
    def __init__(self, cam: FCam) -> None:
        self._cam = cam

    def createInput(self, kind: int) -> FSetupInput:
        return FSetupInput()

    def add(self, setup_input: FSetupInput) -> FSetup:
        setup = FSetup(
            self._cam, self._cam.next_id(), setup_input.name, setup_input.models
        )
        self._cam.setups_list.append(setup)
        return setup

    def itemByOperationId(self, op_id: int) -> FSetup | None:
        return next((s for s in self._cam.setups_list if s.operationId == op_id), None)


class FCam:
    def __init__(self) -> None:
        self.documentToolLibrary = FLibrary([])
        self.setups_list: list[FSetup] = []
        self.operations: list[FOperation] = []
        self.setups = FSetups(self)
        self._id = 1

    def next_id(self) -> int:
        self._id += 1
        return self._id


# -- the mocked host -------------------------------------------------------------------


@dataclass
class World:
    cam: FCam
    body: FBody
    occurrence: FOccurrence | None
    entitled: bool = True


def _castable(namespace: MagicMock, name: str, *classes: type) -> None:
    getattr(namespace, name).cast = lambda v: v if isinstance(v, classes) else None


def _install_upstream(package: str, world_ref: list[World]) -> dict[str, ModuleType]:
    def ok(payload: object = None) -> dict[str, object]:
        return {"isError": False, "payload": payload}

    def error(text: str, payload: object = None, **_: object) -> dict[str, object]:
        return {"isError": True, "text": text, "payload": payload}

    def design() -> object:
        w = world_ref[0]
        root_bodies = FList([] if w.occurrence is not None else [w.body])
        occs = [] if w.occurrence is None else [w.occurrence]
        root = SimpleNamespace(
            bRepBodies=root_bodies, occurrences=FList(cast(list[object], occs))
        )
        w.body.parentComponent = (
            root if w.occurrence is None else w.occurrence.component
        )
        return SimpleNamespace(rootComponent=root, occs=occs)

    def occurrence_walk(d: SimpleNamespace) -> SimpleNamespace:
        return SimpleNamespace(occurrences=list(d.occs), complete=True)

    def walk_cam_tree(cam: FCam) -> list[SimpleNamespace]:
        """Upstream's tree walk: each setup, then the operations under it."""
        nodes: list[SimpleNamespace] = []
        for setup in cam.setups_list:
            nodes.append(
                SimpleNamespace(
                    obj=setup, kind="setup", name=setup.name, path=setup.name
                )
            )
            nodes.extend(
                SimpleNamespace(
                    obj=op,
                    kind="operation",
                    name=op.name,
                    path=f"{setup.name} / {op.name}",
                )
                for op in cam.operations
                if op.parentSetup is setup
            )
        return nodes

    base = f"{package}.commands.mcpServer.tools"
    modules: dict[str, dict[str, object]] = {
        "_common": {
            "ok": ok,
            "error": error,
            "design": design,
            "occurrence_walk": occurrence_walk,
        },
        "_cam_common": {
            "get_cam": lambda sync=False: (world_ref[0].cam, None),
            "walk_cam_tree": walk_cam_tree,
            "walk_operations": lambda cam: list(cam.operations),
            "setups": lambda cam: list(cam.setups_list),
            "op_state_facts": lambda op, cam=None: {},
        },
        "_write_guard": {"document_handle": lambda doc=None: "session:test"},
        "cam_edit_tools": {"_read_tool_number": lambda tool: 1},
    }
    out: dict[str, ModuleType] = {}
    for leaf, members in modules.items():
        m = types.ModuleType(f"{base}.{leaf}")
        for k, v in members.items():
            setattr(m, k, v)
        out[f"{base}.{leaf}"] = m
    return out


@dataclass
class Host:
    apply: ModuleType
    world: World


def _world(*, placed: bool = False) -> World:
    # Faces: 0 top (+Z), 1 side (+X), 2 floor (+Z), 3 cylinder, 4 cylinder.
    if placed:
        # Rotated 90 deg about X: part +Z is world -Y, part +X stays world +X.
        normals: list[Vec | None] = [
            (0.0, -1.0, 0.0),
            (1.0, 0.0, 0.0),
            (0.0, -1.0, 0.0),
            None,
            None,
        ]
        box = ((16.0, 15.0, 11.0), (64.0, 25.0, 49.0))
    else:
        normals = [(0.0, 0.0, 1.0), (1.0, 0.0, 0.0), (0.0, 0.0, 1.0), None, None]
        box = ((-24.0, -19.0, -10.0), (24.0, 19.0, 0.0))
    body = FBody(normals, box)
    occ = (
        FOccurrence("Plate:1", SimpleNamespace(bRepBodies=FList([body])))
        if placed
        else None
    )
    return World(FCam(), body, occ)


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., Host]]:
    with addin_package(monkeypatch, ADDIN_SOURCE) as package:
        core = cast(MagicMock, sys.modules["adsk.core"])
        fusion = cast(MagicMock, sys.modules["adsk.fusion"])
        cam = cast(MagicMock, sys.modules["adsk.cam"])
        _castable(cam, "FloatParameterValue", FFloat)
        _castable(cam, "BooleanParameterValue", FBool)
        _castable(cam, "ChoiceParameterValue", FChoice)
        _castable(cam, "CadObjectParameterValue", FCad)
        _castable(cam, "CadContours2dParameterValue", FContours)
        _castable(cam, "IntegerParameterValue")
        _castable(cam, "StringParameterValue")
        _castable(cam, "Operation", FOperation)
        _castable(cam, "Setup", FSetup)
        _castable(fusion, "BRepFace", FFace)
        _castable(fusion, "BRepBody", FBody)
        _castable(fusion, "BRepEdge")
        _castable(core, "Line3D")
        cam.FloatParameterValueTypes.LengthValueType = 1
        world_ref: list[World] = []

        def entitled(strategy: str) -> SimpleNamespace:
            return SimpleNamespace(isGenerationAllowed=world_ref[0].entitled)

        cam.OperationStrategy.createFromString = entitled
        cam.ToolLibrary.createFromJson = lambda text: FLibrary(
            [FTool(json.dumps(t)) for t in json.loads(text)["data"]]
        )
        for name, module in _install_upstream(package, world_ref).items():
            monkeypatch.setitem(sys.modules, name, module)

        def make(*, placed: bool = False) -> Host:
            world_ref[:] = [_world(placed=placed)]
            apply = importlib.import_module(f"{package}.camkit_host.kit_apply")
            return Host(apply, world_ref[0])

        yield make


def _payload(result: dict[str, object]) -> dict[str, object]:
    payload = result["payload"]
    assert isinstance(payload, dict)
    return payload


def _refusal(result: dict[str, object]) -> str:
    assert result["isError"] is True, result
    return str(_payload(result)["code"])


def _canonical(text: str) -> str:
    parsed = json.loads(text)
    return hashlib.sha256(
        json.dumps(parsed, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


# -- tool library import -----------------------------------------------------------------


def _library(*tools: str) -> str:
    return json.dumps({"data": [json.loads(t) for t in tools]})


def test_tool_import_adds_then_reports_present(host: Callable[..., Host]) -> None:
    h = host()
    text = _library(_tool_json("g1"), _tool_json("g2", 12.0))
    first = h.apply.kit_tool_library_import(text)
    assert first["isError"] is False
    rows = cast(list[dict[str, object]], _payload(first)["tools"])
    assert [(r["guid"], r["status"], r["index"]) for r in rows] == [
        ("g1", "added", 0),
        ("g2", "added", 1),
    ]
    again = h.apply.kit_tool_library_import(text)
    rows = cast(list[dict[str, object]], _payload(again)["tools"])
    assert [r["status"] for r in rows] == ["present", "present"]
    assert h.world.cam.documentToolLibrary.count == 2


def test_tool_import_refuses_a_changed_or_ambiguous_tool(
    host: Callable[..., Host],
) -> None:
    h = host()
    h.world.cam.documentToolLibrary.tools.append(FTool(_tool_json("g1")))
    changed = _library(_tool_json("g2"), _tool_json("g1", 8.0))
    assert _refusal(h.apply.kit_tool_library_import(changed)) == "tool_conflict"
    assert h.world.cam.documentToolLibrary.count == 1, "nothing was added"
    h.world.cam.documentToolLibrary.tools.append(FTool(_tool_json("g1")))
    same = _library(_tool_json("g1"))
    assert _refusal(h.apply.kit_tool_library_import(same)) == "ambiguous_tool"
    dup = _library(_tool_json("g3"), _tool_json("g3"))
    assert _refusal(h.apply.kit_tool_library_import(dup)) == "invalid_library"
    assert _refusal(h.apply.kit_tool_library_import("")) == "invalid_input"


# -- setup ---------------------------------------------------------------------------------


def _setup_args(**over: object) -> dict[str, object]:
    args: dict[str, object] = {
        "name": "S",
        "target": "",
        "revision": "rev-1",
        "origin_mm": [0.0, 0.0, 2.0],
        "x_axis": [1.0, 0.0, 0.0],
        "z_axis": [0.0, 0.0, 1.0],
        "stock_lower_mm": [-25.0, -20.0, -10.0],
        "stock_upper_mm": [25.0, 20.0, 2.0],
    }
    args.update(over)
    return args


def test_setup_in_model_orientation_reads_back(host: Callable[..., Host]) -> None:
    h = host()
    out = h.apply.kit_setup_create(**_setup_args())
    assert out["isError"] is False, out
    back = _payload(out)
    wcs = cast(dict[str, list[float]], back["wcs"])
    assert wcs["origin_mm"] == pytest.approx([0.0, 0.0, 2.0])
    stock = cast(dict[str, list[float]], back["stock"])
    assert stock["world_lower_mm"] == pytest.approx([-25.0, -20.0, -10.0])
    assert stock["world_upper_mm"] == pytest.approx([25.0, 20.0, 2.0])
    assert stock["wcs_lower_mm"] == pytest.approx([-25.0, -20.0, -12.0])
    assert back["origin_box_point"] == "top center"
    assert back["orientation"] == "model"
    assert back["models"] == [
        {"occurrence_path": "", "body_name": "Body1", "body_revision": "rev-1"}
    ]


def test_rotated_setup_takes_its_axes_from_body_faces(
    host: Callable[..., Host],
) -> None:
    h = host(placed=True)
    out = h.apply.kit_setup_create(
        **_setup_args(
            target="Plate:1",
            origin_mm=[40.0, 13.0, 30.0],
            z_axis=[0.0, -1.0, 0.0],
            stock_lower_mm=[15.0, 13.0, 10.0],
            stock_upper_mm=[65.0, 25.0, 50.0],
        )
    )
    assert out["isError"] is False, out
    back = _payload(out)
    wcs = cast(dict[str, list[float]], back["wcs"])
    assert wcs["origin_mm"] == pytest.approx([40.0, 13.0, 30.0])
    assert wcs["z_axis"] == pytest.approx([0.0, -1.0, 0.0])
    assert wcs["x_axis"] == pytest.approx([1.0, 0.0, 0.0])
    stock = cast(dict[str, list[float]], back["stock"])
    assert stock["world_lower_mm"] == pytest.approx([15.0, 13.0, 10.0])
    assert stock["wcs_lower_mm"] == pytest.approx([-25.0, -20.0, -12.0])
    assert back["orientation"] == {
        "z_from": {"kind": "face", "index": 0, "direction": [0.0, -1.0, 0.0]},
        "x_from": {"kind": "face", "index": 1, "direction": [1.0, 0.0, 0.0]},
    }
    assert cast(list[dict[str, str]], back["models"])[0]["occurrence_path"] == "Plate:1"


def test_opposite_face_normal_is_flipped(host: Callable[..., Host]) -> None:
    h = host()
    out = h.apply.kit_setup_create(
        **_setup_args(
            origin_mm=[0.0, 0.0, -10.0],
            x_axis=[-1.0, 0.0, 0.0],
            z_axis=[0.0, 0.0, -1.0],
            stock_lower_mm=[-25.0, -20.0, -10.0],
            stock_upper_mm=[25.0, 20.0, 2.0],
        )
    )
    assert out["isError"] is False, out
    wcs = cast(dict[str, list[float]], _payload(out)["wcs"])
    assert wcs["z_axis"] == pytest.approx([0.0, 0.0, -1.0])
    assert wcs["x_axis"] == pytest.approx([-1.0, 0.0, 0.0])
    assert wcs["origin_mm"] == pytest.approx([0.0, 0.0, -10.0])
    setup = h.world.cam.setups_list[0]
    assert setup._expr("wcs_orientation_flipZ") == "true"


def test_setup_refusals_write_nothing(host: Callable[..., Host]) -> None:
    h = host()
    cases: list[tuple[dict[str, object], str]] = [
        (_setup_args(revision="rev-0"), "revision_changed"),
        (_setup_args(z_axis=[0.6, 0.0, 0.8]), "invalid_input"),
        (_setup_args(z_axis=[0.0, 0.0, 2.0]), "invalid_input"),
        (_setup_args(stock_wcs_lower_mm=[0, 0, 0]), "invalid_input"),
        (
            _setup_args(
                x_axis=[1.0, 0.0, 0.0],
                z_axis=[0.0, -0.5, 0.8660254037844386],
            ),
            "stock_not_wcs_aligned",
        ),
        (
            {
                **_setup_args(
                    x_axis=[1.0, 0.0, 0.0], z_axis=[0.0, -0.5, 0.8660254037844386]
                ),
                "stock_lower_mm": None,
                "stock_upper_mm": None,
                "stock_wcs_lower_mm": [-25.0, -20.0, -12.0],
                "stock_wcs_upper_mm": [25.0, 20.0, 0.0],
            },
            "wcs_axis_geometry_missing",
        ),
        (_setup_args(target="Nope:1"), "target_not_found"),
    ]
    for args, code in cases:
        assert _refusal(h.apply.kit_setup_create(**args)) == code, args
    assert h.world.cam.setups_list == []
    assert h.apply.kit_setup_create(**_setup_args())["isError"] is False
    assert _refusal(h.apply.kit_setup_create(**_setup_args())) == "name_clash"
    assert len(h.world.cam.setups_list) == 1


TILTED = {
    "x_axis": [1.0, 0.0, 0.0],
    "z_axis": [0.0, -0.5, 0.8660254037844386],
    "stock_lower_mm": None,
    "stock_upper_mm": None,
    "stock_wcs_lower_mm": [-40.0, -40.0, -40.0],
    "stock_wcs_upper_mm": [40.0, 40.0, 40.0],
}


def test_a_wcs_no_body_face_lies_along_takes_the_helper_lines(
    host: Callable[..., Host],
) -> None:
    """A 3+2 hold's frame can lie along no face or edge of the body: the
    executor's helper construction lines give the axes instead."""
    h = host()
    body = h.world.body
    drawn: list[str] = []
    z = cast(Vec, tuple(cast(list[float], TILTED["z_axis"])))

    def helper_axes() -> SimpleNamespace:
        drawn.append("axes")
        return SimpleNamespace(
            z_line=FFace(body, 90, z),
            x_line=FFace(body, 91, (1.0, 0.0, 0.0)),
            origin=object(),
        )

    args = {**_setup_args(origin_mm=[0.0, 0.0, 0.0]), **TILTED}
    assert _refusal(h.apply.kit_setup_create(**args)) == "wcs_axis_geometry_missing"
    out = h.apply.create_setup(**args, helper_axes=helper_axes)
    assert out["isError"] is False, out
    back = _payload(out)
    wcs = cast(dict[str, list[float]], back["wcs"])
    assert wcs["z_axis"] == pytest.approx(list(z))
    assert back["orientation"] == {
        "z_from": {"kind": "helper_line", "index": 0, "direction": list(z)},
        "x_from": {"kind": "helper_line", "index": 1, "direction": [1.0, 0.0, 0.0]},
    }
    assert drawn == ["axes"]


def test_a_continued_setup_takes_the_stock_of_the_last_setup(
    host: Callable[..., Host],
) -> None:
    h = host()
    first = _payload(h.apply.kit_setup_create(**_setup_args(name="A")))
    previous = int(cast(int, first["setup_id"]))
    later = {**_setup_args(name="B", origin_mm=[0.0, 0.0, 0.0])}
    refused = h.apply.create_setup(
        **later, stock_mode="continue", previous_setup_id=previous + 7
    )
    assert _refusal(refused) == "previous_setup_not_last"
    assert len(h.world.cam.setups_list) == 1
    out = h.apply.create_setup(
        **later, stock_mode="continue", previous_setup_id=previous
    )
    assert out["isError"] is False, out
    back = _payload(out)
    expressions = cast(dict[str, str], back["expressions"])
    assert expressions["job_stockMode"] == "'previoussetup'"
    assert expressions["job_continueMachining"] == "true"
    assert back["origin"] == "model origin"
    # No fixed box is written on it.
    assert expressions["job_stockFixedX"] == "10 mm"


def test_stock_that_misses_the_model_removes_the_setup(
    host: Callable[..., Host],
) -> None:
    h = host()
    out = h.apply.kit_setup_create(**_setup_args(stock_lower_mm=[-20.0, -20.0, -10.0]))
    assert _refusal(out) == "stock_does_not_contain_model"
    assert [s.deleted for s in h.world.cam.setups_list] == [True]


# -- operation -------------------------------------------------------------------------------


def _with_setup(h: Host) -> int:
    h.world.cam.documentToolLibrary.tools.append(FTool(_tool_json("g1")))
    out = h.apply.kit_setup_create(**_setup_args())
    return int(cast(int, _payload(out)["setup_id"]))


def add_operation(h: Host, setup_id: int, strategy: str, name: str) -> FOperation:
    """An operation with document tool 0 in a setup, as Fusion's API makes it
    (the executor's own creation is covered in test_kit_exec_host)."""
    setup = h.world.cam.setups.itemByOperationId(setup_id)
    assert setup is not None
    op_input = setup.operations.createInput(strategy)
    op_input.tool = h.world.cam.documentToolLibrary.item(0)
    op_input.displayName = name
    return setup.operations.add(op_input)
