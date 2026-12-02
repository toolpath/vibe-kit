"""The executor host handlers (``kit_exec*``) against a mocked ``adsk``.

A small simulation stands in for Fusion 2706.1.17 as measured live: sketches
whose arcs are stored counterclockwise, occurrences with attributes, a helper
component, operation inputs whose parameters take expressions (lengths in cm),
chain and object selections, tools with presets. ``kit_setup_create`` and the
CAM read-back are kit_apply's and kit_cam's, tested elsewhere; here they are
stand-ins so the executor's own order, refusals and cleanup are what is checked.
"""

from __future__ import annotations

import importlib
import json
import math
import sys
import tempfile
import types
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import cast
from unittest.mock import MagicMock

import pytest
from fusion_fakes import ADDIN_SOURCE, addin_package

GROUP = "toolpath.camkit"
OWNER = {"workspace_id": "ws", "logical_id": "plate", "mutation_id": "m1"}


# -- attributes, points, sketches ------------------------------------------------------


@dataclass
class FAttr:
    name: str
    value: str


class FAttrs:
    def __init__(self) -> None:
        self.rows: dict[str, FAttr] = {}

    def itemByName(self, group: str, name: str) -> FAttr | None:
        return self.rows.get(name) if group == GROUP else None

    def itemsByGroup(self, group: str) -> list[FAttr]:
        return list(self.rows.values()) if group == GROUP else []

    def add(self, group: str, name: str, value: str) -> FAttr:
        self.rows[name] = FAttr(name, value)
        return self.rows[name]

    def plain(self) -> dict[str, str]:
        return {k: v.value for k, v in self.rows.items()}


@dataclass
class FPoint:
    x: float
    y: float
    z: float

    def distanceTo(self, other: FPoint) -> float:
        return math.dist((self.x, self.y, self.z), (other.x, other.y, other.z))

    def transformBy(self, matrix: object) -> bool:
        return True


_tokens = iter(range(1, 1_000_000))


class FEntity:
    objectType = "adsk::fusion::SketchEntity"

    def __init__(self, sketch: FSketch) -> None:
        self.parentSketch = sketch
        self.entityToken = f"t{next(_tokens)}"
        self.context: object = None

    def createForAssemblyContext(self, occ: object) -> FEntity:
        self.context = occ
        return self


class FSketchPoint(FEntity):
    objectType = "adsk::fusion::SketchPoint"

    def __init__(self, sketch: FSketch, p: FPoint) -> None:
        super().__init__(sketch)
        self.geometry = p


class FLine(FEntity):
    def __init__(self, sketch: FSketch, a: FSketchPoint, b: FSketchPoint) -> None:
        super().__init__(sketch)
        self.startSketchPoint, self.endSketchPoint = a, b


class FArc(FEntity):
    def __init__(self, sketch: FSketch, a: FSketchPoint, b: FSketchPoint) -> None:
        super().__init__(sketch)
        self.startSketchPoint, self.endSketchPoint = a, b


def _point_of(sketch: FSketch, p: FSketchPoint | FPoint) -> FSketchPoint:
    return p if isinstance(p, FSketchPoint) else sketch.sketchPoints.add(p)


class FLines:
    def __init__(self, sketch: FSketch) -> None:
        self.sketch = sketch

    def addByTwoPoints(
        self, a: FSketchPoint | FPoint, b: FSketchPoint | FPoint
    ) -> FLine:
        line = FLine(self.sketch, _point_of(self.sketch, a), _point_of(self.sketch, b))
        self.sketch.curves.append(line)
        return line


class FArcs:
    def __init__(self, sketch: FSketch, world: World) -> None:
        self.sketch = sketch
        self.world = world

    def addByThreePoints(
        self, a: FSketchPoint | FPoint, mid: FPoint, b: FSketchPoint | FPoint
    ) -> FArc:
        sa, sb = _point_of(self.sketch, a), _point_of(self.sketch, b)
        pa, pb = sa.geometry, sb.geometry
        if pa.distanceTo(pb) < self.world.refuse_chord_below_cm:
            raise RuntimeError("3 : arc cannot be told from its chord")
        cross = (mid.x - pa.x) * (pb.y - pa.y) - (mid.y - pa.y) * (pb.x - pa.x)
        # Fusion stores arcs counterclockwise: a clockwise arc reads end -> start.
        arc = FArc(self.sketch, sa, sb) if cross > 0 else FArc(self.sketch, sb, sa)
        self.sketch.curves.append(arc)
        return arc


class FList:
    def __init__(self, items: list[object]) -> None:
        self._items = items

    @property
    def count(self) -> int:
        return len(self._items)

    def item(self, i: int) -> object:
        return self._items[i]


class FSketchPoints:
    def __init__(self, sketch: FSketch) -> None:
        self.sketch = sketch
        self.items: list[FSketchPoint] = []

    def add(self, p: FPoint) -> FSketchPoint:
        sp = FSketchPoint(self.sketch, p)
        self.items.append(sp)
        return sp

    @property
    def count(self) -> int:
        return len(self.items)

    def item(self, i: int) -> FSketchPoint:
        return self.items[i]


class FCurves:
    def __init__(self, sketch: FSketch, world: World) -> None:
        self.sketch = sketch
        self.sketchLines = FLines(sketch)
        self.sketchArcs = FArcs(sketch, world)

    @property
    def count(self) -> int:
        return len(self.sketch.curves)

    def item(self, i: int) -> FEntity:
        return self.sketch.curves[i]


class FSketch:
    def __init__(self, component: FComponent, world: World) -> None:
        self.parentComponent = component
        self.name = ""
        self.isComputeDeferred = False
        self.attributes = FAttrs()
        self.curves: list[FEntity] = []
        self.sketchPoints = FSketchPoints(self)
        self.originPoint = self.sketchPoints.add(FPoint(0, 0, 0))
        self.sketchCurves = FCurves(self, world)
        self.deleted = False

    def deleteMe(self) -> bool:
        self.parentComponent.sketch_list.remove(self)
        self.deleted = True
        return True


class FSketches:
    def __init__(self, component: FComponent, world: World) -> None:
        self.component = component
        self.world = world

    def add(self, plane: object) -> FSketch:
        sketch = FSketch(self.component, self.world)
        self.component.sketch_list.append(sketch)
        return sketch

    @property
    def count(self) -> int:
        return len(self.component.sketch_list)

    def item(self, i: int) -> FSketch:
        return self.component.sketch_list[i]


class FOccurrences:
    def __init__(self, world: World, owner: FComponent) -> None:
        self.world = world
        self.owner = owner
        self.items: list[FOccurrence] = []

    def addNewComponent(self, transform: object) -> FOccurrence:
        occ = FOccurrence(FComponent("Component", self.world), self.world)
        self.items.append(occ)
        return occ

    @property
    def count(self) -> int:
        return len(self.items)

    def item(self, i: int) -> FOccurrence:
        return self.items[i]


class FComponent:
    def __init__(self, name: str, world: World) -> None:
        self.name = name
        self.sketch_list: list[FSketch] = []
        self.sketches = FSketches(self, world)
        self.xYConstructionPlane = object()
        self.occurrences = FOccurrences(world, self)
        self.bRepBodies = FList([])
        self.attributes = FAttrs()


class FOccurrence:
    def __init__(self, component: FComponent, world: World) -> None:
        self.component = component
        self.world = world
        self.attributes = FAttrs()
        self.isLightBulbOn = True
        self.childOccurrences = FList([])
        self.nativeObject = None
        self.assemblyContext: object = None
        self.transform2 = object()

    @property
    def fullPathName(self) -> str:
        return f"{self.component.name}:1"

    def deleteMe(self) -> bool:
        self.world.root.occurrences.items.remove(self)
        return True


# -- CAM: parameters, selections, tools, operations ----------------------------------


class FValue:
    objectType = "adsk::cam::ParameterValue"


class FFloat(FValue):
    def __init__(self, cm: float) -> None:
        self.value = cm
        self.type = 1


class FBool(FValue):
    def __init__(self, v: bool) -> None:
        self.value = v


class FInt(FValue):
    def __init__(self, v: int) -> None:
        self.value = v


class FChoice(FValue):
    def __init__(self, v: str, choices: tuple[str, ...]) -> None:
        self.value = v
        self.choices = choices

    def getChoices(self) -> tuple[bool, list[str], list[str]]:
        return True, list(self.choices), [f"'{c}'" for c in self.choices]


@dataclass
class FChain:
    objectType: str = "adsk::cam::ChainSelection"
    isOpen: bool = False
    isReverted: bool = False
    inputGeometry: list[object] = field(default_factory=list)
    hasError: bool = False
    error: str = ""


class FSelections:
    def __init__(self, items: list[FChain], reject: bool) -> None:
        self.items = list(items)
        self.reject = reject

    @property
    def count(self) -> int:
        return len(self.items)

    def item(self, i: int) -> FChain:
        return self.items[i]

    def clear(self) -> None:
        self.items = []

    def createNewChainSelection(self) -> FChain:
        chain = FChain(hasError=self.reject, error="open chain" if self.reject else "")
        self.items.append(chain)
        return chain

    def createNewFaceContourSelection(self) -> FChain:
        chain = FChain(objectType="adsk::cam::FaceContourSelection")
        self.items.append(chain)
        return chain


class FContours(FValue):
    def __init__(self, reject: bool = False) -> None:
        self.applied: list[FChain] = []
        self.reject = reject

    def getCurveSelections(self) -> FSelections:
        return FSelections(self.applied, self.reject)

    def applyCurveSelections(self, s: FSelections) -> None:
        self.applied = list(s.items)


class FCad(FValue):
    def __init__(self) -> None:
        self.value: list[object] = []


class FParam:
    def __init__(self, name: str, value: FValue, log: list[str]) -> None:
        self.name = name
        self.value = value
        self.log = log
        self.error = ""
        self.isEditable = True
        self._expression = ""

    @property
    def expression(self) -> str:
        return self._expression

    @expression.setter
    def expression(self, text: str) -> None:
        v = self.value
        if isinstance(v, FFloat):
            if not text.endswith(" mm"):
                raise RuntimeError(f"3 : bad length '{text}'")
            v.value = float(text.removesuffix(" mm")) / 10
        elif isinstance(v, FChoice):
            if text.strip("'") not in v.choices:
                raise RuntimeError(f"3 : no choice {text}")
            v.value = text.strip("'")
        elif isinstance(v, FBool):
            v.value = text == "true"
        elif isinstance(v, FInt):
            v.value = int(text)
        elif isinstance(v, FText):
            v.value = text
        self._expression = text
        self.log.append(f"set:{self.name}")


class FParams:
    def __init__(self, params: list[FParam]) -> None:
        self.by_name = {p.name: p for p in params}

    def itemByName(self, name: str) -> FParam | None:
        return self.by_name.get(name)


class FText(FValue):
    def __init__(self) -> None:
        self.value = ""


def _catalog(
    strategy: str, log: list[str], reject: bool, orientation: bool = True
) -> FParams:
    """The parameters each simulated strategy has."""
    if strategy == "manual":
        manual: dict[str, FValue] = {
            "manualType": FChoice("comment", ("comment", "stop", "dwell")),
            "comment": FText(),
        }
        return FParams([FParam(n, v, log) for n, v in manual.items()])
    spec: dict[str, FValue] = {
        "tolerance": FFloat(0.01),
        "stockToLeave": FFloat(0.0),
        "topHeight_mode": FChoice("from stock top", ("from wcs", "from stock top")),
        "topHeight_offset": FFloat(0.0),
        "bottomHeight_mode": FChoice("from contour", ("from wcs", "from contour")),
        "bottomHeight_offset": FFloat(0.0),
        "useShaftAndHolder": FBool(False),
        "tool_feedCutting": FFloat(0.0),
    }
    if orientation:
        spec["overrideToolView"] = FBool(False)
        spec["view_orientation_mode"] = FChoice("tool", ("tool", "axesZX"))
        spec["view_origin_mode"] = FChoice("wcs", ("wcs", "point"))
        spec["view_orientation_flipZ"] = FBool(False)
        spec["view_orientation_flipX"] = FBool(False)
        spec["view_orientation_axisZ"] = FCad()
        spec["view_orientation_axisX"] = FCad()
        spec["view_origin_point"] = FCad()
    if strategy == "adaptive":
        spec["machiningBoundarySel"] = FContours(reject)
        spec["boundaryMode"] = FChoice("silhouette", ("silhouette", "selection"))
        spec["shaftAndHolderMode"] = FChoice("non trimmed", ("non trimmed", "trimmed"))
        spec["numberOfFinishingStepovers"] = FInt(1)
    elif strategy == "drill":
        spec["holePoints"] = FCad()
        spec["holeMode"] = FChoice(
            "selection-faces", ("selection-faces", "selection-points")
        )
    return FParams([FParam(n, v, log) for n, v in spec.items()])


class FPresets:
    def __init__(self, names: list[str]) -> None:
        self.items = [SimpleNamespace(name=n) for n in names]

    def itemsByName(self, pattern: str) -> list[SimpleNamespace]:
        return [p for p in self.items if p.name.lower() == pattern.lower()]


class FTool:
    def __init__(self, guid: str) -> None:
        self.text = json.dumps({"guid": guid, "type": "flat end mill"})
        self.presets = FPresets(["Aluminum", "aluminum"])

    def toJson(self) -> str:
        return self.text


class FInput:
    def __init__(
        self, strategy: str, log: list[str], reject: bool, orientation: bool = True
    ) -> None:
        self.strategy = strategy
        self.parameters = _catalog(strategy, log, reject, orientation)
        self.log = log
        self._tool: FTool | None = None
        self._preset: object = None
        self.displayName = ""
        self.generationMode = 0

    @property
    def tool(self) -> FTool | None:
        return self._tool

    @tool.setter
    def tool(self, t: FTool) -> None:
        self.log.append("tool")
        self._tool = t

    @property
    def toolPreset(self) -> object:
        return self._preset

    @toolPreset.setter
    def toolPreset(self, p: object) -> None:
        self.log.append("preset")
        self._preset = p


class FOperation:
    def __init__(self, world: World, setup: FSetup, op_input: FInput) -> None:
        self.world = world
        self.operationId = world.next_id()
        self.name = op_input.displayName
        self.strategy = op_input.strategy
        self.parameters = op_input.parameters
        self.parentSetup = setup
        self.attributes = FAttrs()
        self.error = ""
        self.warning = ""

    def deleteMe(self) -> bool:
        if self.world.undeletable_ops:
            return False
        self.world.operations.remove(self)
        self.world.log.append("deleted")
        return True

    def moveBefore(self, other: FOperation) -> bool:
        if self.world.refuse_moves:
            raise RuntimeError("3 : not allowed")
        self.world.operations.remove(self)
        self.world.operations.insert(self.world.operations.index(other), self)
        self.world.log.append("moved")
        return True


class FOperations:
    def __init__(self, world: World, setup: FSetup) -> None:
        self.world = world
        self.setup = setup

    def createInput(self, strategy: str) -> FInput:
        if strategy == "no_such_strategy":
            raise RuntimeError("3 : Unknown strategy")
        return FInput(
            strategy,
            self.world.log,
            self.world.reject_chains,
            not self.world.no_tool_orientation,
        )

    def add(self, op_input: FInput) -> FOperation:
        self.world.log.append("add")
        op = FOperation(self.world, self.setup, op_input)
        self.world.operations.append(op)
        return op


class FSetup:
    def __init__(self, world: World, name: str) -> None:
        self.operationId = world.next_id()
        self.name = name
        self.attributes = FAttrs()
        self.operations = FOperations(world, self)


@dataclass
class World:
    revision: str = "rev-1"
    entitled: bool = True
    reject_chains: bool = False
    refuse_chord_below_cm: float = 0.0
    part_design: bool = False
    no_tool_orientation: bool = False
    refuse_moves: bool = False
    undeletable_ops: bool = False
    log: list[str] = field(default_factory=list)
    setups: list[FSetup] = field(default_factory=list)
    operations: list[FOperation] = field(default_factory=list)
    tools: list[FTool] = field(default_factory=lambda: [FTool("g-0"), FTool("g-1")])
    _id: int = 1
    root: FComponent = field(init=False)
    body: SimpleNamespace = field(init=False)

    def __post_init__(self) -> None:
        self.root = FComponent("root", self)
        self.body = SimpleNamespace(
            name="Body1", isSolid=True, revisionId=self.revision, faces=FList([])
        )
        self.root.bRepBodies = FList([self.body])

    def next_id(self) -> int:
        self._id += 1
        return self._id

    def design(self) -> SimpleNamespace:
        return SimpleNamespace(
            rootComponent=self.root, designIntent=0 if self.part_design else 2
        )

    def cam(self) -> SimpleNamespace:
        return SimpleNamespace(
            setups=SimpleNamespace(
                itemByOperationId=lambda i: next(
                    (s for s in self.setups if s.operationId == i), None
                )
            ),
            documentToolLibrary=SimpleNamespace(
                count=len(self.tools), item=lambda i: self.tools[i]
            ),
            getMachiningTime=lambda op, *a: SimpleNamespace(
                machiningTime=12.5,
                totalFeedTime=10.0,
                feedDistance=31.2,
                rapidDistance=4.0,
            ),
        )


def _castable(namespace: MagicMock, name: str, *classes: type) -> None:
    getattr(namespace, name).cast = lambda v: v if isinstance(v, classes) else None


def _upstream(package: str, world: World) -> dict[str, ModuleType]:
    def ok(payload: object = None) -> dict[str, object]:
        return {"isError": False, "payload": payload}

    def error(text: str, payload: object = None, **_: object) -> dict[str, object]:
        return {"isError": True, "text": text, "payload": payload}

    def walk(d: SimpleNamespace) -> SimpleNamespace:
        return SimpleNamespace(
            occurrences=list(d.rootComponent.occurrences.items), complete=True
        )

    base = f"{package}.commands.mcpServer.tools"
    members: dict[str, dict[str, object]] = {
        "_common": {
            "ok": ok,
            "error": error,
            "design": world.design,
            "occurrence_walk": walk,
        },
        "_cam_common": {
            "get_cam": lambda sync=False: (world.cam(), None),
            "walk_operations": lambda cam: list(world.operations),
            "setups": lambda cam: list(world.setups),
            "op_state_facts": lambda op, cam=None: {
                "operation_state": 0,
                "has_toolpath": True,
                "is_toolpath_valid": True,
            },
        },
        "_write_guard": {"document_handle": lambda doc=None: "session:test"},
        "cam_edit_tools": {"_read_tool_number": lambda tool: 1},
    }
    out: dict[str, ModuleType] = {}
    for leaf, attrs in members.items():
        m = types.ModuleType(f"{base}.{leaf}")
        for k, v in attrs.items():
            setattr(m, k, v)
        out[f"{base}.{leaf}"] = m
    return out


@dataclass
class Host:
    exec: ModuleType
    geo: ModuleType
    targets: ModuleType
    world: World


def _dkey(h: Host, spec: dict[str, object]) -> str:
    """The drawing key the host gives an operation spec's selection."""
    selection = h.exec.decode_selection(spec["selection"])
    return str(h.exec.drawing_key(spec["name"], selection))


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., Host]]:
    with addin_package(monkeypatch, ADDIN_SOURCE) as package:
        core = cast(MagicMock, sys.modules["adsk.core"])
        fusion = cast(MagicMock, sys.modules["adsk.fusion"])
        cam = cast(MagicMock, sys.modules["adsk.cam"])
        core.Point3D.create = lambda x=0.0, y=0.0, z=0.0: FPoint(x, y, z)
        core.Matrix3D.create = lambda: object()
        fusion.DesignIntentTypes.PartDesignIntentType = 0
        for name, classes in (
            ("FloatParameterValue", (FFloat,)),
            ("BooleanParameterValue", (FBool,)),
            ("IntegerParameterValue", (FInt,)),
            ("ChoiceParameterValue", (FChoice,)),
            ("CadContours2dParameterValue", (FContours,)),
            ("CadObjectParameterValue", (FCad,)),
            ("ChainSelection", (FChain,)),
            ("Operation", (FOperation,)),
        ):
            _castable(cam, name, *classes)
        _castable(fusion, "SketchEntity", FEntity)
        _castable(fusion, "SketchCurve", FLine, FArc)
        _castable(fusion, "SketchLine", FLine)
        _castable(fusion, "SketchPoint", FSketchPoint)
        _castable(fusion, "BRepFace")
        world_ref: list[World] = []

        def strategy(name: str) -> SimpleNamespace:
            if name == "no_such_strategy":
                raise RuntimeError("3 : Unknown strategy: no_such_strategy")
            return SimpleNamespace(isGenerationAllowed=world_ref[0].entitled)

        cam.OperationStrategy.createFromString = strategy

        def make(**kw: object) -> Host:
            world = World(**kw)  # type: ignore[arg-type]
            world_ref[:] = [world]
            for name, module in _upstream(package, world).items():
                monkeypatch.setitem(sys.modules, name, module)
            ex = importlib.import_module(f"{package}.camkit_host.kit_exec")
            kit_apply = importlib.import_module(f"{package}.camkit_host.kit_apply")
            kit_cam = importlib.import_module(f"{package}.camkit_host.kit_cam")

            def setup_create(**args: object) -> dict[str, object]:
                if args["revision"] != world.body.revisionId:
                    return {"isError": True, "payload": {"code": "revision_changed"}}
                if any(s.name == args["name"] for s in world.setups):
                    return {"isError": True, "payload": {"code": "name_clash"}}
                world.setups.append(FSetup(world, str(args["name"])))
                return {"isError": False, "payload": {}}

            monkeypatch.setattr(kit_apply, "create_setup", setup_create)
            monkeypatch.setattr(
                kit_cam, "setup_readback", lambda s: {"setup_id": s.operationId}
            )
            monkeypatch.setattr(
                kit_cam,
                "_operation_row",
                lambda cam, op, names, every=False: {
                    "operation_id": op.operationId,
                    "name": op.name,
                    "strategy": op.strategy,
                    "parameters": sorted(names),
                    "attributes": op.attributes.plain(),
                },
            )
            geo = importlib.import_module(f"{package}.camkit_host.kit_exec_geometry")
            targets = importlib.import_module(f"{package}.camkit_host.targets")
            return Host(ex, geo, targets, world)

        yield make


# -- helpers ----------------------------------------------------------------------------


def _payload(result: dict[str, object]) -> dict[str, object]:
    assert result["isError"] is False, result
    payload = result["payload"]
    assert isinstance(payload, dict)
    return payload


def _code(result: dict[str, object]) -> str:
    assert result["isError"] is True, result
    return str(cast(dict[str, object], result["payload"])["code"])


def _message(result: dict[str, object]) -> str:
    return str(result["text"])


SQUARE = {
    "closed": True,
    "reversed": False,
    "pieces": [{"line": [[0, 0, 0], [10, 0, 0], [10, 10, 0], [0, 10, 0], [0, 0, 0]]}],
}
CW_ARC_FIRST = {
    "closed": True,
    "reversed": True,
    "pieces": [
        # Clockwise half circle from (0, 0) over (5, 5) to (10, 0), then back.
        {"arc": [[0, 0, 0], [5, 5, 0], [10, 0, 0]]},
        {"line": [[10, 0, 0], [0, 0, 0]]},
    ],
}


def _spec(
    name: str = "2 AdaptiveRough",
    strategy: str = "adaptive",
    chains: list[object] | None = None,
    writes: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "name": name,
        "strategy": strategy,
        "writes": writes
        if writes is not None
        else [
            {"name": "stockToLeave", "value": "0.127000 mm", "stage": "input"},
            {"name": "topHeight_mode", "value": "'from wcs'", "stage": "optional"},
            {"name": "topHeight_offset", "value": "0.000000 mm", "stage": "optional"},
            {"name": "bottomHeight_mode", "value": "'from wcs'", "stage": "optional"},
            {
                "name": "bottomHeight_offset",
                "value": "-3.873000 mm",
                "stage": "optional",
            },
            {"name": "feedHeight_mode", "value": "'from wcs'", "stage": "optional"},
            {"name": "useShaftAndHolder", "value": True, "stage": "optional"},
            {"name": "numberOfFinishingStepovers", "value": 0, "stage": "input"},
            {
                "name": "boundaryMode",
                "value": "'selection'",
                "stage": "after_selection",
            },
        ],
        "selection": {
            "kind": "curves",
            "param": "machiningBoundarySel",
            "chains": chains if chains is not None else [SQUARE],
        },
        "shaft_and_holder_mode": "'trimmed'",
    }


def _drill(name: str = "6 Finish") -> dict[str, object]:
    return {
        "name": name,
        "strategy": "drill",
        "writes": [
            {"name": "holeMode", "value": "'selection-points'", "stage": "input"}
        ],
        "selection": {
            "kind": "points",
            "param": "holePoints",
            "points": [[-14, -9, 0.508], [-14, 9, 0.508]],
        },
        "shaft_and_holder_mode": None,
    }


def _prepare(h: Host, *specs: dict[str, object], **kw: object) -> dict[str, object]:
    args: dict[str, object] = {
        "name": "1 +Z",
        "target": "",
        "revision": "rev-1",
        "origin_mm": [0.0, 0.0, 0.0],
        "x_axis": [1.0, 0.0, 0.0],
        "z_axis": [0.0, 0.0, 1.0],
        "stock_wcs_lower_mm": [-25.0, -20.0, -10.0],
        "stock_wcs_upper_mm": [25.0, 20.0, 2.0],
        **OWNER,
        "drawings": [{"key": s["name"], "selection": s["selection"]} for s in specs],
        **kw,
    }
    return cast(dict[str, object], h.exec.kit_exec_prepare(**args))


def _sha(tool: FTool) -> str:
    import hashlib

    canonical = json.dumps(
        json.loads(tool.toJson()), sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _operation(
    h: Host, spec: dict[str, object], setup_id: int, **kw: object
) -> dict[str, object]:
    args: dict[str, object] = {
        "setup_id": setup_id,
        "target": "",
        "revision": "rev-1",
        "spec": spec,
        "tool_index": 1,
        "tool_entry_sha256": _sha(h.world.tools[1]),
        "preset_name": "Aluminum",
        **OWNER,
        **kw,
    }
    return cast(dict[str, object], h.exec.kit_exec_operation(**args))


def _helper(h: Host) -> FOccurrence:
    [occ] = h.world.root.occurrences.items
    return occ


# -- decoding -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "fragment"),
    [
        (lambda s: s.pop("name"), "spec.name is missing"),
        (
            lambda s: s["writes"].append({"name": "x", "value": 1.5, "stage": "input"}),
            "value",
        ),
        (
            lambda s: s["writes"].append({"name": "x", "value": 1, "stage": "later"}),
            "stage",
        ),
        (lambda s: s["selection"].update(param="holeFaces"), "param must be one of"),
        (
            lambda s: s["selection"]["chains"].append(
                {
                    "closed": True,
                    "reversed": False,
                    "pieces": [{"arc": [[0, 0, 0], [1, 1, 0]]}],
                }
            ),
            "3..",
        ),
        (
            lambda s: s["selection"]["chains"].append(
                {"closed": 1, "reversed": False, "pieces": []}
            ),
            "booleans",
        ),
    ],
)
def test_specs_are_decoded_strictly(
    host: Callable[..., Host],
    change: Callable[[dict[str, object]], object],
    fragment: str,
) -> None:
    h = host()
    spec = json.loads(json.dumps(_spec()))
    change(spec)
    with pytest.raises(h.exec.SpecError, match=fragment):
        h.exec.decode_spec(spec)
    _payload(_prepare(h))
    assert _code(_operation(h, spec, h.world.setups[0].operationId)) == "invalid_input"


# -- drawing ------------------------------------------------------------------------------


def test_chains_share_points_and_note_an_arc_running_against_them(
    host: Callable[..., Host],
) -> None:
    h = host()
    occ = FOccurrence(FComponent("helper", h.world), h.world)
    chains = [
        h.exec.decode_selection(
            {"kind": "curves", "param": "contours", "chains": [SQUARE, CW_ARC_FIRST]}
        ).chains
    ]
    drawn = h.geo.draw_chains(occ, "op", chains[0])
    square, arc_first = drawn
    assert len(square.curves) == 4 and square.against is False
    first, last = square.curves[0], square.curves[-1]
    assert last.endSketchPoint is first.startSketchPoint, (
        "a closed chain ends on its start"
    )
    # The clockwise arc is stored counterclockwise, so the chain runs against it.
    assert arc_first.against is True
    assert all(c.context is occ for c in square.curves)
    sketches = occ.component.sketch_list
    assert [s.name for s in sketches] == ["op 1", "op 2"]
    assert sketches[1].attributes.plain()["against"] == "1"
    again = h.geo.drawn_chains(occ, "op")
    assert [len(c.curves) for c in again] == [4, 2]
    assert again[1].curves[0].entityToken == sketches[1].attributes.plain()["first"]


def test_an_arc_fusion_refuses_goes_in_as_its_chord_only_when_near_it(
    host: Callable[..., Host],
) -> None:
    h = host(refuse_chord_below_cm=1.0)
    occ = FOccurrence(FComponent("helper", h.world), h.world)
    tiny = {
        "closed": False,
        "reversed": False,
        "pieces": [{"arc": [[0, 0, 0], [0.5, 0.0004, 0], [1, 0, 0]]}],
    }
    bulging = {
        "closed": False,
        "reversed": False,
        "pieces": [{"arc": [[0, 0, 0], [0.5, 0.4, 0], [1, 0, 0]]}],
    }
    sel = h.exec.decode_selection(
        {"kind": "curves", "param": "contours", "chains": [tiny]}
    )
    [chord] = h.geo.draw_chains(occ, "tiny", sel.chains)
    assert [type(c).__name__ for c in chord.curves] == ["FLine"]
    sel = h.exec.decode_selection(
        {"kind": "curves", "param": "contours", "chains": [bulging]}
    )
    with pytest.raises(h.geo.DrawError):
        h.geo.draw_chains(occ, "bulging", sel.chains)
    # Live 2026-12-01: the refused chain's sketch stayed, so the operation was
    # built on an empty selection. Nothing of a refused drawing is left.
    assert not h.geo.has_drawing(occ, "bulging")
    sel = h.exec.decode_selection(
        {"kind": "curves", "param": "contours", "chains": [tiny, bulging]}
    )
    with pytest.raises(h.geo.DrawError):
        h.geo.draw_chains(occ, "both", sel.chains)
    assert not h.geo.has_drawing(occ, "both")
    assert [s.name for s in occ.component.sketch_list] == ["tiny 1"]


# -- prepare ------------------------------------------------------------------------------


def test_prepare_makes_an_owned_setup_and_hidden_helper_with_everything_drawn(
    host: Callable[..., Host],
) -> None:
    h = host()
    out = _payload(_prepare(h, _spec(), _drill()))
    [setup] = h.world.setups
    assert setup.attributes.plain() == OWNER
    helper = _helper(h)
    assert helper.isLightBulbOn is False
    assert helper.component.name == "Toolpath helper geometry"
    assert helper.attributes.plain() == {"role": "helper_geometry", **OWNER}
    assert [d["status"] for d in cast(list[dict[str, object]], out["drawings"])] == [
        "drawn",
        "drawn",
    ]
    assert [s.name for s in helper.component.sketch_list] == [
        f"{_dkey(h, _spec())} 1",
        _dkey(h, _drill()),
    ]
    # The helper does not make the root body ineligible.
    design = h.world.design()
    found = h.targets.resolve(design, "")
    assert getattr(found, "path", None) == ""
    assert h.targets.occurrences(design)[0] == []
    assert h.targets.has_helper(design)


def test_prepare_refuses_a_changed_body_or_a_part_design(
    host: Callable[..., Host],
) -> None:
    h = host()
    assert _code(_prepare(h, revision="rev-0")) == "revision_changed"
    h = host(part_design=True)
    assert _code(_prepare(h)) == "part_design"
    assert h.world.setups == [] and h.world.root.occurrences.items == []


# -- operation ----------------------------------------------------------------------------


def test_operation_follows_the_measured_order_and_reads_back(
    host: Callable[..., Host],
) -> None:
    h = host()
    _payload(_prepare(h, _spec()))
    h.world.log.clear()
    out = _payload(_operation(h, _spec(), h.world.setups[0].operationId))
    log = h.world.log
    assert log.index("tool") < log.index("preset") < log.index("set:stockToLeave")
    assert log.index("set:bottomHeight_offset") < log.index("set:shaftAndHolderMode")
    assert log.index("set:shaftAndHolderMode") < log.index("add")
    assert log.index("add") < log.index("set:boundaryMode")
    [op] = h.world.operations
    assert op.attributes.plain() == {**OWNER, "logical_id": "plate"}
    assert out["skipped"] == ["feedHeight_mode"]
    assert out["shaft_and_holder_mode"] == "set"
    assert out["mismatches"] == []
    contours = cast(FContours, op.parameters.by_name["machiningBoundarySel"].value)
    [chain] = contours.applied
    assert chain.isOpen is False and chain.isReverted is False
    assert len(chain.inputGeometry) == 4
    sel = cast(dict[str, object], out["selection"])
    assert sel["kind"] == "curves"
    assert len(h.geo.drawn_chains(_helper(h), _dkey(h, _spec()))) == 1, (
        "reused, not redrawn"
    )
    assert len(_helper(h).component.sketch_list) == 1


def test_a_changed_selection_of_the_same_name_is_drawn_anew(
    host: Callable[..., Host],
) -> None:
    # Review r2: a drawing was reused by operation name, whatever it was drawn
    # from, so a re-created operation selected the old curves.
    h = host()
    _payload(_prepare(h, _spec()))
    moved = {
        **SQUARE,
        "pieces": [
            {"line": [[1, 0, 0], [11, 0, 0], [11, 10, 0], [1, 10, 0], [1, 0, 0]]}
        ],
    }
    other = _spec(chains=[moved])
    assert _dkey(h, other) != _dkey(h, _spec())
    setup_id = h.world.setups[0].operationId
    out = _payload(_prepare(h, _spec(), other, setup_id=setup_id))
    statuses = [d["status"] for d in cast(list[dict[str, object]], out["drawings"])]
    assert statuses == ["present", "drawn"]
    assert len(_helper(h).component.sketch_list) == 2


def test_reversed_chain_whose_arc_runs_against_it_is_not_reverted(
    host: Callable[..., Host],
) -> None:
    h = host()
    _payload(_prepare(h))
    _payload(_operation(h, _spec(chains=[CW_ARC_FIRST]), h.world.setups[0].operationId))
    contours = cast(
        FContours,
        h.world.operations[0].parameters.by_name["machiningBoundarySel"].value,
    )
    # reversed (tool right) != against (first arc stored backwards) -> False.
    assert contours.applied[0].isReverted is False


def test_points_are_selected_without_the_sketch_origin(
    host: Callable[..., Host],
) -> None:
    h = host()
    _payload(_prepare(h, _drill()))
    out = _payload(_operation(h, _drill(), h.world.setups[0].operationId))
    cad = cast(FCad, h.world.operations[0].parameters.by_name["holePoints"].value)
    assert [
        (p.geometry.x, p.geometry.y) for p in cast(list[FSketchPoint], cad.value)
    ] == [pytest.approx((-1.4, -0.9)), pytest.approx((-1.4, 0.9))]
    assert out["selection"] == {
        "param": "holePoints",
        "kind": "objects",
        "count": 2,
        "types": ["SketchPoint"],
    }


def test_a_disabled_parameter_is_reported_not_hidden(host: Callable[..., Host]) -> None:
    h = host()
    _payload(_prepare(h))
    out = _operation(h, _spec(), h.world.setups[0].operationId)
    op = h.world.operations[0]
    param = op.parameters.by_name["numberOfFinishingStepovers"]
    param.isEditable = False
    cast(FInt, param.value).value = 1
    mismatch = h.exec._mismatch(
        op.parameters, h.exec.Write("numberOfFinishingStepovers", 0, "input")
    )
    assert mismatch == {
        "name": "numberOfFinishingStepovers",
        "written": 0,
        "read": 1,
        "expression": "0",
        "is_editable": False,
    }
    assert _payload(out)["mismatches"] == []


def test_a_refused_input_write_leaves_nothing_behind(host: Callable[..., Host]) -> None:
    h = host()
    _payload(_prepare(h))
    spec = _spec(
        writes=[{"name": "noSuchParameter", "value": "1 mm", "stage": "input"}]
    )
    out = _operation(h, spec, h.world.setups[0].operationId)
    assert _code(out) == "parameter_refused"
    assert "noSuchParameter='1 mm': no such parameter" in _message(out)
    assert h.world.operations == [] and "add" not in h.world.log
    assert _helper(h).component.sketch_list == [], "the sketch drawn for it went too"


def test_a_rejected_selection_removes_the_operation(host: Callable[..., Host]) -> None:
    h = host(reject_chains=True)
    _payload(_prepare(h, _spec()))
    out = _operation(h, _spec(), h.world.setups[0].operationId)
    assert _code(out) == "selection_failed"
    assert h.world.operations == [] and "deleted" in h.world.log
    assert len(_helper(h).component.sketch_list) == 1, "prepare's drawing stays"


def _left_over(h: Host, out: dict[str, object], cause: str) -> None:
    [op] = h.world.operations
    assert _code(out) == "write_failed"
    assert "'2 AdaptiveRough'" in _message(out)
    assert f"(id {op.operationId})" in _message(out)
    details = cast(dict[str, object], out["payload"])
    assert details["operation_id"] == op.operationId and details["cause"] == cause


def test_an_undeleted_operation_keeps_the_sketch_it_selects(
    host: Callable[..., Host],
) -> None:
    h = host(reject_chains=True, undeletable_ops=True)
    _payload(_prepare(h))
    out = _operation(h, _spec(), h.world.setups[0].operationId)
    _left_over(h, out, "selection_failed")
    assert len(_helper(h).component.sketch_list) == 1, "the sketch it selects stays"


def test_an_operation_whose_delete_raises_keeps_its_drawing_and_the_error(
    host: Callable[..., Host], monkeypatch: pytest.MonkeyPatch
) -> None:
    h = host()
    _payload(_prepare(h))

    def stamp(*_: object) -> None:
        raise RuntimeError("stamp failed")

    def delete(_: FOperation) -> bool:
        raise RuntimeError("3 : delete failed")

    monkeypatch.setattr(h.exec, "_stamp", stamp)
    monkeypatch.setattr(FOperation, "deleteMe", delete)
    out = _operation(h, _spec(), h.world.setups[0].operationId)
    _left_over(h, out, "operation_failed")
    assert "stamp failed" in _message(out)
    assert len(_helper(h).component.sketch_list) == 1, "the sketch it selects stays"


@pytest.mark.parametrize(
    ("kw", "spec_change", "code"),
    [
        ({"tool_entry_sha256": "0" * 64}, None, "tool_changed"),
        ({"tool_index": 9}, None, "missing_tool"),
        ({"preset_name": "Steel"}, None, "preset_missing"),
        ({"revision": "rev-0"}, None, "revision_changed"),
        ({"workspace_id": "other"}, None, "setup_not_owned"),
        ({}, {"strategy": "no_such_strategy"}, "unknown_strategy"),
    ],
)
def test_refusals_before_anything_is_made(
    host: Callable[..., Host],
    kw: dict[str, object],
    spec_change: dict[str, object] | None,
    code: str,
) -> None:
    h = host()
    _payload(_prepare(h))
    spec = {**_spec(), **(spec_change or {})}
    assert _code(_operation(h, spec, h.world.setups[0].operationId, **kw)) == code
    assert h.world.operations == []


def test_not_entitled_and_name_clash(host: Callable[..., Host]) -> None:
    h = host(entitled=False)
    _payload(_prepare(h))
    setup_id = h.world.setups[0].operationId
    assert _code(_operation(h, _spec(), setup_id)) == "strategy_not_entitled"
    h.world.entitled = True
    _payload(_operation(h, _spec(), setup_id))
    assert _code(_operation(h, _spec(), setup_id)) == "name_clash"
    assert len(h.world.operations) == 1


def test_an_operation_moves_only_before_a_kit_operation_of_its_setup(
    host: Callable[..., Host],
) -> None:
    h = host()
    _payload(_prepare(h, _spec()))
    sid = h.world.setups[0].operationId
    later = _payload(_operation(h, _spec("5 Wall"), sid))
    assert "placement" not in later
    mine = FOperation(h.world, h.world.setups[0], FInput("drill", [], False, True))
    mine.name = "My chamfer"
    h.world.operations.append(mine)
    out = _payload(
        _operation(h, _spec("4 Floor"), sid, before_id=later["operation_id"])
    )
    assert out["placement"] == {
        "before_id": later["operation_id"],
        "placed": True,
        "error": None,
    }
    assert [o.name for o in h.world.operations] == ["4 Floor", "5 Wall", "My chamfer"]
    for before, why in (
        (mine.operationId, "not this workspace's"),
        (999, "no operation has operationId 999"),
    ):
        name = f"x{before}"
        refused = _payload(_operation(h, _spec(name), sid, before_id=before))
        placement = cast(dict[str, object], refused["placement"])
        assert placement["placed"] is False and why in str(placement["error"])
        assert h.world.operations[-1].name == name
    h.world.refuse_moves = True
    stuck = _payload(_operation(h, _spec("y"), sid, before_id=later["operation_id"]))
    assert "not allowed" in str(cast(dict[str, object], stuck["placement"])["error"])
    assert h.world.operations[-1].name == "y"


def test_no_helper_no_curves(host: Callable[..., Host]) -> None:
    h = host()
    h.world.setups.append(FSetup(h.world, "S"))
    for k, v in OWNER.items():
        h.world.setups[0].attributes.add(GROUP, k, v)
    assert (
        _code(_operation(h, _spec(), h.world.setups[0].operationId)) == "helper_missing"
    )


# -- stats and cleanup ------------------------------------------------------------------


def test_toolpath_stats_in_mm(host: Callable[..., Host]) -> None:
    h = host()
    _payload(_prepare(h))
    _payload(_operation(h, _spec(), h.world.setups[0].operationId))
    op = h.world.operations[0]
    rows = cast(
        list[dict[str, object]],
        _payload(h.exec.kit_exec_toolpath_stats([op.operationId, 99]))["operations"],
    )
    assert rows[0]["machining_time_s"] == 12.5
    assert rows[0]["feed_distance_mm"] == pytest.approx(312.0)
    assert rows[1] == {"operation_id": 99, "found": False}


def test_cleanup_waits_for_the_workspace_and_removes_only_its_own(
    host: Callable[..., Host],
) -> None:
    h = host()
    _payload(_prepare(h, _spec()))
    other = h.world.root.occurrences.addNewComponent(object())
    other.attributes.add(GROUP, "role", "helper_geometry")
    other.attributes.add(GROUP, "workspace_id", "someone-else")
    _payload(_operation(h, _spec(), h.world.setups[0].operationId))
    refused = h.exec.kit_exec_cleanup("ws")
    assert _code(refused) == "helper_in_use"
    h.world.operations.clear()
    h.world.setups.clear()
    out = _payload(h.exec.kit_exec_cleanup("ws"))
    assert out["removed"] == [
        {"occurrence_path": "Toolpath helper geometry:1", "sketches": 1}
    ]
    assert h.world.root.occurrences.items == [other]
    assert _payload(h.exec.kit_exec_cleanup("ws"))["removed"] == []


@pytest.mark.parametrize("reads_a_body", [True, False], ids=["imported", "refused"])
def test_a_sheet_import_leaves_no_temp_copy_behind(
    host: Callable[..., Host],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reads_a_body: bool,
) -> None:
    # The customer's sheet STEP must not pile up in $TMPDIR, imported or not.
    h = host()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    core = cast(MagicMock, sys.modules["adsk.core"])
    _castable(cast(MagicMock, sys.modules["adsk.fusion"]), "Occurrence", FOccurrence)
    helper = SimpleNamespace(component=FComponent("helper", h.world))
    read: list[str] = []

    class Manager:
        def createSTEPImportOptions(self, path: str) -> str:
            read.append(Path(path).read_text(encoding="utf-8"))
            return path

        def importToTarget2(self, options: str, target: object) -> FList:
            occ = FOccurrence(FComponent("sheet", h.world), h.world)
            occ.bRepBodies = FList([object()] if reads_a_body else [])  # type: ignore[attr-defined]
            occ.assemblyContext = helper
            h.world.root.occurrences.items.append(occ)
            return FList([occ])

    monkeypatch.setattr(
        core.Application, "get", lambda: SimpleNamespace(importManager=Manager())
    )
    if reads_a_body:
        made = h.geo.import_sheet(helper, "sheets/floor.step", "ISO-10303-21;")
        assert made.component.name.endswith("sheets/floor.step")
    else:
        with pytest.raises(h.geo.DrawError):
            h.geo.import_sheet(helper, "sheets/floor.step", "ISO-10303-21;")
    assert read == ["ISO-10303-21;"]
    assert list(tmp_path.iterdir()) == []


def test_prepare_with_a_setup_id_completes_an_adopted_setup_without_creating_one(
    host: Callable[..., Host],
) -> None:
    h = host()
    orphan = FSetup(h.world, "1 +Z")  # created, never stamped (a crash)
    h.world.setups.append(orphan)
    assert _code(_prepare(h, _spec(), setup_id=orphan.operationId + 100)) == "not_found"
    other = FSetup(h.world, "other")
    h.world.setups.append(other)
    assert _code(_prepare(h, _spec(), setup_id=other.operationId)) == "name_mismatch"
    out = _payload(_prepare(h, _spec(), setup_id=orphan.operationId))
    assert [s.name for s in h.world.setups] == ["1 +Z", "other"]
    assert orphan.attributes.plain() == OWNER
    assert _helper(h).attributes.plain() == {"role": "helper_geometry", **OWNER}
    assert [d["status"] for d in cast(list[dict[str, object]], out["drawings"])] == [
        "drawn"
    ]
    again = _payload(_prepare(h, _spec(), setup_id=orphan.operationId))
    assert [d["status"] for d in cast(list[dict[str, object]], again["drawings"])] == [
        "present"
    ]
    assert len(h.world.root.occurrences.items) == 1
    orphan.attributes.add(GROUP, "mutation_id", "someone-else")
    refused = _prepare(h, _spec(), setup_id=orphan.operationId)
    assert _code(refused) == "ownership_mismatch"


# -- tool orientation (3+2 holds) ----------------------------------------------------

TILTED = {
    "origin_mm": [25.0, 0.0, -4.0],
    "x_axis": [0.0, 1.0, 0.0],
    "z_axis": [1.0, 0.0, 0.0],
}


def test_a_tilted_operation_takes_its_tool_orientation_from_helper_lines(
    host: Callable[..., Host],
) -> None:
    h = host()
    spec = {**_spec(), "tool_orientation": TILTED}
    drawings = [
        {
            "key": spec["name"],
            "selection": spec["selection"],
            "tool_orientation": TILTED,
        }
    ]
    prepared = _payload(_prepare(h, drawings=drawings))
    kinds = [d["kind"] for d in cast(list[dict[str, object]], prepared["drawings"])]
    assert kinds == ["curves", "axes"]
    occ = _helper(h)
    names = [sk.name for sk in occ.component.sketch_list]
    assert sum(n.startswith("2 AdaptiveRough tool orientation ") for n in names) == 1
    out = _payload(_operation(h, spec, h.world.setups[0].operationId))
    assert out["tool_orientation"] == {
        "overrideToolView": "true",
        "view_orientation_mode": "'axesZX'",
        "view_origin_mode": "'point'",
    }
    [op] = h.world.operations
    axes = [sk for sk in occ.component.sketch_list if "tool orientation" in sk.name]
    [sketch] = axes
    z_line, x_line = (cast(FLine, c) for c in sketch.curves)

    def picked(name: str) -> list[object]:
        return cast(FCad, op.parameters.by_name[name].value).value

    assert picked("view_orientation_axisZ") == [z_line]
    assert picked("view_orientation_axisX") == [x_line]
    assert picked("view_origin_point") == [z_line.startSketchPoint]
    assert getattr(z_line, "isConstruction", False)
    assert getattr(z_line, "isFixed", False)
    # Lines along Z and X from the origin, part mm -> cm.
    start, end = z_line.startSketchPoint.geometry, z_line.endSketchPoint.geometry
    assert (start.x, start.y, start.z) == pytest.approx((2.5, 0.0, -0.4))
    assert (end.x, end.y, end.z) == pytest.approx((3.5, 0.0, -0.4))
    # The orientation goes on the input, before add().
    assert h.world.log.index("set:overrideToolView") < h.world.log.index("add")


def test_a_refused_tool_orientation_refuses_the_operation(
    host: Callable[..., Host],
) -> None:
    """Built in the setup's orientation, a tilted member's operation would cut
    from the wrong side: Fusion refusing the orientation refuses it."""
    h = host(no_tool_orientation=True)
    spec = {**_spec(), "tool_orientation": TILTED}
    _payload(_prepare(h))
    out = _operation(h, spec, h.world.setups[0].operationId)
    assert _code(out) == "orientation_refused"
    assert "not made" in _message(out) or "nothing was created" in _message(out)
    assert not h.world.operations
    # What this call drew for it is gone too.
    names = [sk.name for sk in _helper(h).component.sketch_list]
    assert not any("tool orientation" in n for n in names)
    assert "2 AdaptiveRough 1" not in names


def test_an_undeleted_operation_keeps_its_tool_orientation_lines(
    host: Callable[..., Host], monkeypatch: pytest.MonkeyPatch
) -> None:
    h = host(undeletable_ops=True)
    refused = [{"name": "view_orientation_axisZ", "value": "", "error": "not selected"}]
    monkeypatch.setattr(h.exec, "_orient", lambda *_: refused)
    spec = {**_spec(), "tool_orientation": TILTED}
    _payload(_prepare(h))
    out = _operation(h, spec, h.world.setups[0].operationId)
    _left_over(h, out, "orientation_refused")
    names = [sk.name for sk in _helper(h).component.sketch_list]
    assert any("tool orientation" in n for n in names)


def test_a_new_frame_draws_new_lines_instead_of_reusing_the_old(
    host: Callable[..., Host],
) -> None:
    # Review r1: lines were keyed by the operation's name only, so an operation
    # re-created after its member's WCS changed selected the old frame's lines.
    h = host()
    _payload(_prepare(h))
    sid = h.world.setups[0].operationId
    _payload(_operation(h, {**_spec(), "tool_orientation": TILTED}, sid))
    h.world.operations[0].deleteMe()
    moved = {**TILTED, "origin_mm": [30.0, 0.0, -4.0]}
    _payload(_operation(h, {**_spec(), "tool_orientation": moved}, sid))
    occ = _helper(h)
    axes = [sk for sk in occ.component.sketch_list if "tool orientation" in sk.name]
    assert len(axes) == 2 and axes[0].name != axes[1].name
    [op] = h.world.operations
    z = cast(FCad, op.parameters.by_name["view_orientation_axisZ"].value).value[0]
    assert cast(FLine, z).startSketchPoint.geometry.x == pytest.approx(3.0)


def test_lines_that_read_back_off_the_frame_refuse_the_operation(
    host: Callable[..., Host],
) -> None:
    """A sketch under the frame's key whose lines lie elsewhere (edited by hand)
    is caught when the selection is read back."""
    h = host()
    _payload(_prepare(h))
    frame = h.exec.decode_frame(TILTED, "t")
    key = h.exec.orientation_key("2 AdaptiveRough", frame)
    h.geo.draw_axes(_helper(h), key, (0.0, 0.0, 0.0), (0.0, 1.0, 0.0), (1.0, 0.0, 0.0))
    spec = {**_spec(), "tool_orientation": TILTED}
    out = _operation(h, spec, h.world.setups[0].operationId)
    assert _code(out) == "orientation_refused"
    assert "not the frame's origin" in _message(out)
    assert not h.world.operations


def test_a_tool_orientation_is_decoded_strictly(host: Callable[..., Host]) -> None:
    h = host()
    bad = {**_spec(), "tool_orientation": {**TILTED, "x_axis": [1.0, 0.0, 0.0]}}
    with pytest.raises(h.exec.SpecError, match="unit and square"):
        h.exec.decode_spec(bad)


# -- notes ----------------------------------------------------------------------------


def _notes(h: Host, *notes: tuple[str, str, str]) -> dict[str, object]:
    return cast(
        dict[str, object],
        h.exec.kit_exec_notes(
            setup_id=h.world.setups[0].operationId,
            workspace_id="ws",
            mutation_id="notes:1",
            notes=[{"logical_id": i, "name": n, "text": t} for i, n, t in notes],
        ),
    )


def test_notes_are_kit_owned_comments_replaced_as_a_set(
    host: Callable[..., Host],
) -> None:
    h = host()
    _payload(_prepare(h))
    a = ("p/setup/0/wall.1#note", "5 FinishWall (note)", "it's not made: x\\y")
    b = ("p/setup/0/drill.1#1#note", "6 Finish (note)", "refused")
    rows = _payload(_notes(h, a, b))["notes"]
    assert [r["status"] for r in cast(list[dict[str, object]], rows)] == [
        "created",
        "created",
    ]
    first, _ = h.world.operations
    assert first.strategy == "manual" and first.name == "5 FinishWall (note)"
    assert first.parameters.by_name["manualType"].expression == "'comment'"
    assert first.parameters.by_name["comment"].expression == "'it\\'s not made: x\\\\y'"
    assert first.attributes.plain() == {
        "workspace_id": "ws",
        "logical_id": a[0],
        "mutation_id": "notes:1",
    }
    # Again with one the same and one changed: kept, deleted, made anew.
    changed = (b[0], b[1], "refused again")
    rows = _payload(_notes(h, a, changed))["notes"]
    assert sorted(str(r["status"]) for r in cast(list[dict[str, object]], rows)) == [
        "created",
        "deleted",
        "kept",
    ]
    assert [o.name for o in h.world.operations] == [a[1], b[1]]
    assert h.world.operations[0] is first
    # None wanted: every note of the workspace goes; nothing else does.
    _payload(_operation(h, _spec(), h.world.setups[0].operationId))
    _payload(_notes(h))
    assert [o.strategy for o in h.world.operations] == ["adaptive"]


def test_notes_are_checked_before_anything_is_written(
    host: Callable[..., Host],
) -> None:
    h = host()
    _payload(_prepare(h))
    assert _code(_notes(h, ("p/setup/0/x", "n", "t"))) == "invalid_input"
    assert _code(_notes(h, ("p/x#note", "n", ""))) == "invalid_input"
    other = h.exec.kit_exec_notes(
        setup_id=h.world.setups[0].operationId,
        workspace_id="other",
        mutation_id="m",
        notes=[],
    )
    assert _code(cast(dict[str, object], other)) == "setup_not_owned"
    assert not h.world.operations
