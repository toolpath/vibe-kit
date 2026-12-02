"""``kit_python`` and the ``kit`` helpers inside a mocked Fusion.

A small CAM world stands in for Fusion: setups and operations in Fusion-style
collections (``count``/``item``), parameters with choices and lengths, a
document with a modified flag. The upstream write guard is exercised against
the assembled add-in in ``test_fusion_addin_artifact``.
"""

from __future__ import annotations

import importlib
import json
import sys
import threading
import time
import types
from collections.abc import Iterator
from dataclasses import dataclass, field
from types import ModuleType, SimpleNamespace
from typing import cast
from unittest.mock import MagicMock

import pytest
from fusion_fakes import ADDIN_SOURCE, addin_package, application

# -- the fake CAM world -----------------------------------------------------------


class FColl:
    def __init__(self, items: list[object] | None = None) -> None:
        self.items: list[object] = list(items or [])

    @property
    def count(self) -> int:
        return len(self.items)

    def item(self, i: int) -> object:
        return self.items[i]

    def __iter__(self) -> Iterator[object]:
        return iter(self.items)


class FChoice:
    objectType = "adsk::cam::ChoiceParameterValue"

    def __init__(self, choices: tuple[str, ...]) -> None:
        self.choices = choices

    def getChoices(self) -> tuple[bool, list[str], list[str]]:
        return True, list(self.choices), [f"'{c}'" for c in self.choices]


class FFloat:
    objectType = "adsk::cam::FloatParameterValue"

    def __init__(self, value: float, kind: int = 1) -> None:
        self.value = value
        self.type = kind


class FString:
    objectType = "adsk::cam::StringParameterValue"

    def __init__(self, value: str) -> None:
        self.value = value


class FCad:
    objectType = "adsk::cam::CadObjectParameterValue"

    def __init__(self, value: list[object]) -> None:
        self.value = value


class FParam:
    def __init__(
        self,
        name: str,
        expression: str,
        value: object = None,
        *,
        locked_by: str | None = None,
        params: FParams | None = None,
    ) -> None:
        self.name = name
        self._expression = expression
        self.value = value
        self.error = ""
        self.isEditable = True
        self.locked_by = locked_by
        self.params = params
        self.writes: list[str] = []

    @property
    def expression(self) -> str:
        return self._expression

    @expression.setter
    def expression(self, text: str) -> None:
        self.writes.append(text)
        if self.locked_by and self.params is not None:
            switch = self.params.itemByName(self.locked_by)
            if switch is None or switch.expression != "true":
                return  # a locked parameter ignores the write (live: maximumStepdown)
        if (
            isinstance(self.value, FChoice)
            and text.strip("'") not in self.value.choices
        ):
            raise RuntimeError(f"bad choice {text}")
        self._expression = text
        if isinstance(self.value, FFloat):
            self.value.value = float(text.split()[0]) / 10.0


class FParams:
    def __init__(self) -> None:
        self.rows: dict[str, FParam] = {}

    def add(self, p: FParam) -> FParams:
        p.params = self
        self.rows[p.name] = p
        return self

    def itemByName(self, name: str) -> FParam | None:
        return self.rows.get(name)

    def item(self, i: int) -> FParam:
        return list(self.rows.values())[i]

    @property
    def count(self) -> int:
        return len(self.rows)


@dataclass
class FAttr:
    groupName: str
    name: str
    value: str


class FAttrs:
    def __init__(self) -> None:
        self.rows: list[FAttr] = []

    def itemsByGroup(self, group: str) -> list[FAttr]:
        return [a for a in self.rows if a.groupName == group]

    def itemByName(self, group: str, name: str) -> FAttr | None:
        return next((a for a in self.itemsByGroup(group) if a.name == name), None)

    def add(self, group: str, name: str, value: str) -> FAttr:
        self.rows.append(FAttr(group, name, value))
        return self.rows[-1]


@dataclass(eq=False)
class FGeom:
    """A body, face or sketch with an entity token and owners."""

    entityToken: str
    objectType: str = "adsk::fusion::BRepBody"
    body: FGeom | None = None
    deleted: bool = False

    def deleteMe(self) -> bool:
        self.deleted = True
        return True


class FOp:
    objectType = "adsk::cam::Operation"

    def __init__(self, op_id: int, name: str, setup: FSetup | None) -> None:
        self.operationId = op_id
        self.name = name
        self.strategy = "adaptive"
        self.parentSetup = setup
        self.isSuppressed = False
        self.operationState = 0
        self.hasToolpath = False
        self.isToolpathValid = False
        self.hasError = False
        self.error = ""
        self.warning = ""
        self.machining_s = 12.0
        self.attributes = FAttrs()
        self.parameters = FParams()
        self.deleted = False

    @property
    def isGenerating(self) -> bool:
        raise AssertionError("kit helpers never read isGenerating")

    def deleteMe(self) -> bool:
        self.deleted = True
        return True


class FOpInput:
    def __init__(self, strategy: str) -> None:
        self.strategy = strategy
        self.tool: object = None
        self.toolPreset: object = None
        self.displayName = ""
        self.generationMode = -1
        self.parameters = FParams().add(FParam("tolerance", "0.01 mm", FFloat(0.001)))
        self.order: list[str] = []


class FOperations:
    def __init__(self, world: World, setup: FSetup) -> None:
        self.world = world
        self.setup = setup

    def createInput(self, strategy: str) -> FOpInput:
        return FOpInput(strategy)

    def add(self, op_input: FOpInput) -> FOp:
        op = self.world.add_op(self.setup, op_input.displayName)
        op.strategy = op_input.strategy
        self.world.inputs.append(op_input)
        return op


class FSetup:
    objectType = "adsk::cam::Setup"

    def __init__(self, world: World, op_id: int, name: str) -> None:
        self.operationId = op_id
        self.name = name
        self.isSuppressed = False
        self.world = world
        self.attributes = FAttrs()
        self.parameters = FParams()
        self.operations = FOperations(world, self)

    @property
    def allOperations(self) -> FColl:
        return FColl([o for o in self.world.ops if o.parentSetup is self])


class FFuture:
    def __init__(self, ops: list[FOp], polls: int) -> None:
        self.ops = ops
        self.polls = polls

    @property
    def isGenerationCompleted(self) -> bool:
        self.polls -= 1
        return self.polls < 0

    @property
    def numberOfOperations(self) -> int:
        return len(self.ops)

    @property
    def numberOfCompleted(self) -> int:
        return len(self.ops) if self.polls < 0 else 0

    @property
    def operations(self) -> FColl:
        return FColl(list(self.ops))


@dataclass
class FTool:
    data: dict[str, object]
    presets: object = None

    def toJson(self) -> str:
        return json.dumps(self.data)


@dataclass
class World:
    ops: list[FOp] = field(default_factory=list)
    setups: list[FSetup] = field(default_factory=list)
    programs: list[object] = field(default_factory=list)
    tools: list[FTool] = field(default_factory=list)
    inputs: list[FOpInput] = field(default_factory=list)
    has_cam: bool = True
    polls: int = 2
    next_id: int = 1

    def add_setup(self, name: str) -> FSetup:
        self.next_id += 1
        s = FSetup(self, self.next_id, name)
        self.setups.append(s)
        return s

    def add_op(self, setup: FSetup, name: str) -> FOp:
        self.next_id += 1
        op = FOp(self.next_id, name, setup)
        self.ops.append(op)
        return op

    def cam(self) -> object:
        world = self

        class Library:
            @property
            def count(self) -> int:
                return len(world.tools)

            def item(self, i: int) -> FTool:
                return world.tools[i]

        def machining(op: FOp, *_args: float) -> SimpleNamespace:
            return SimpleNamespace(machiningTime=op.machining_s)

        def generate(op: FOp) -> FFuture:
            op.hasToolpath = True
            op.isToolpathValid = True
            return FFuture([op], world.polls)

        return SimpleNamespace(
            objectType="adsk::cam::CAM",
            setups=FColl(cast(list[object], self.setups)),
            allOperations=FColl(cast(list[object], self.ops)),
            ncPrograms=FColl(self.programs),
            documentToolLibrary=Library(),
            getMachiningTime=machining,
            generateToolpath=generate,
        )


@dataclass(eq=False)
class FDoc:
    """A document with its own CAM world; ``activate`` makes it the active one."""

    name: str
    world: World
    isModified: bool = False
    isSaved: bool = True

    @property
    def products(self) -> SimpleNamespace:
        return SimpleNamespace(itemByProductType=self._product)

    def _product(self, kind: str) -> object:
        if kind == "CAMProductType" and self.world.has_cam:
            return self.world.cam()
        raise RuntimeError(f"no {kind}")  # as Fusion does for an absent product

    def activate(self) -> bool:
        application().activeDocument = self
        return True


@dataclass
class Py:
    kp: ModuleType
    helpers: ModuleType
    world: World
    doc: FDoc

    def run(self, code: str, **kw: object) -> tuple[bool, dict[str, object]]:
        out = self.kp.kit_python(code, **kw)
        assert isinstance(out, dict)
        payload = out["payload"]
        assert isinstance(payload, dict)
        return not out["isError"], payload

    def kit(self, **kw: object) -> object:
        def cam() -> object | None:
            return self.world.cam() if self.world.has_cam else None

        args: dict[str, object] = {
            "deadline": time.monotonic() + 30.0,
            "cam": cam,
            "design": lambda: None,
            "pump_events": lambda: None,
            "sleep": lambda s: None,
            **kw,
        }
        return self.helpers.Kit(**args)


def _castable(namespace: MagicMock, name: str, *classes: type) -> None:
    getattr(namespace, name).cast = lambda v: v if isinstance(v, classes) else None


@pytest.fixture
def py(monkeypatch: pytest.MonkeyPatch) -> Iterator[Py]:
    with addin_package(monkeypatch, ADDIN_SOURCE) as package:
        adsk = sys.modules["adsk"]
        adsk.doEvents = lambda: None  # type: ignore[attr-defined]
        cam_ns = cast(MagicMock, sys.modules["adsk.cam"])
        _castable(cam_ns, "Operation", FOp)
        _castable(cam_ns, "Setup", FSetup)
        _castable(cam_ns, "ChoiceParameterValue", FChoice)
        _castable(cam_ns, "FloatParameterValue", FFloat)
        _castable(cam_ns, "CadObjectParameterValue", FCad)
        _castable(cam_ns, "StringParameterValue", FString)
        _castable(cam_ns, "CadContours2dParameterValue")
        cam_ns.CAM.cast = lambda v: v
        cast(MagicMock, sys.modules["adsk.fusion"]).Design.cast = lambda v: v
        cam_ns.FloatParameterValueTypes.LengthValueType = 1
        cam_ns.AutomaticGenerationModes.SkipGeneration = 1
        world = World()
        doc = FDoc("Plate", world)
        app = application()
        app.activeDocument = doc

        def active_world() -> World | None:
            active = app.activeDocument
            return active.world if isinstance(active, FDoc) else None

        def handle(doc: FDoc | None = None) -> str | None:
            doc = doc if doc is not None else app.activeDocument
            return f"session:{doc.name}" if isinstance(doc, FDoc) else None

        app.userInterface = SimpleNamespace(activeCommand="SelectCommand")

        def ok(payload: object = None) -> dict[str, object]:
            return {"isError": False, "payload": payload}

        def error(text: str, payload: object = None, **_: object) -> dict[str, object]:
            return {"isError": True, "text": text, "payload": payload}

        base = f"{package}.commands.mcpServer.tools"
        modules: dict[str, dict[str, object]] = {
            "_common": {"ok": ok, "error": error, "design": lambda: None},
            "_cam_common": {
                "get_cam": lambda sync=False: (
                    (w.cam(), None)
                    if (w := active_world()) is not None and w.has_cam
                    else (None, "no CAM")
                ),
                "walk_cam_tree": lambda cam: [
                    SimpleNamespace(
                        obj=o,
                        kind="operation",
                        path=f"{o.parentSetup.name if o.parentSetup else '?'} / {o.name}",
                    )
                    for o in world.ops
                ],
            },
            "_write_guard": {"document_handle": handle},
        }
        for leaf, members in modules.items():
            m = types.ModuleType(f"{base}.{leaf}")
            for k, v in members.items():
                setattr(m, k, v)
            monkeypatch.setitem(sys.modules, f"{base}.{leaf}", m)
        kp = importlib.import_module(f"{package}.camkit_host.kit_python")
        helpers = importlib.import_module(f"{package}.camkit_host.kit_helpers")
        yield Py(kp, helpers, world, doc)


def _error(payload: dict[str, object]) -> dict[str, object]:
    found = payload["python_error"]
    assert isinstance(found, dict)
    return found


# -- kit_python ---------------------------------------------------------------------


def test_each_call_gets_a_fresh_namespace(py: Py) -> None:
    ok, first = py.run("x = 41\n__builtins__['planted'] = 1\nresult = x + 1")
    assert ok and first["result"] == 42
    ok, second = py.run(
        "result = [n for n in ('x', 'planted') if n in globals() "
        "or n in globals()['__builtins__']]"
    )
    assert ok and second["result"] == []


def test_the_namespace_holds_the_api_and_cam_only_when_named(py: Py) -> None:
    ok, out = py.run(
        "result = sorted(n for n in ('adsk', 'app', 'ui', 'doc', 'design', 'args', "
        "'kit', 'cam') if n in globals())"
    )
    assert ok and out["result"] == ["adsk", "app", "args", "design", "doc", "kit", "ui"]
    ok, out = py.run("result = cam is not None and args['n']", args={"n": 3})
    assert ok and out["result"] == 3


def test_result_is_converted_or_refused_with_its_path(py: Py) -> None:
    point = SimpleNamespace(
        objectType="adsk::core::Point3D", asArray=lambda: [1.0, 2.0, 3.0]
    )
    sys.modules["adsk"].point = point  # type: ignore[attr-defined]
    ok, out = py.run("result = {'p': adsk.point, 's': {'b', 'a'}, 't': (1, None)}")
    assert ok and out["result"] == {
        "p": [1.0, 2.0, 3.0],
        "s": ["a", "b"],
        "t": [1, None],
    }
    py.world.add_setup("S")
    ok, out = py.run("result = {'setups': [cam.setups.item(0)]}")
    assert not ok and out["code"] == "result_not_jsonable"
    assert "result['setups'][0] is a Fusion adsk::cam::Setup" in str(
        _error(out)["message"]
    )
    assert "receipt" in out


def test_tracebacks_use_the_codes_own_lines_without_host_frames(py: Py) -> None:
    code = "def f(v):\n    return 1 / v\n\nresult = f(0)\n"
    ok, out = py.run(code)
    assert not ok and out["code"] == "python_error"
    error = _error(out)
    assert error["type"] == "ZeroDivisionError"
    frames = cast(list[dict[str, object]], error["frames"])
    assert [(f["line"], f["function"]) for f in frames] == [(4, "<module>"), (2, "f")]
    assert frames[1]["text"] == "return 1 / v"
    assert "kit_python.py" not in str(error["traceback"])


def test_a_syntax_error_names_its_line(py: Py) -> None:
    ok, out = py.run("x = 1\nresult = (\n")
    assert not ok and out["code"] == "python_syntax_error"
    assert _error(out)["type"] == "SyntaxError"


def test_the_timeout_stops_loops_even_when_they_catch_exception(py: Py) -> None:
    code = "while True:\n    try:\n        pass\n    except Exception:\n        pass\n"
    outcome: list[tuple[bool, dict[str, object]]] = []
    worker = threading.Thread(
        target=lambda: outcome.append(py.run(code, timeout_s=0.3)), daemon=True
    )
    worker.start()
    worker.join(10.0)
    assert not worker.is_alive(), "the loop was never stopped"
    [(ok, out)] = outcome
    assert not ok and out["code"] == "python_timeout"
    assert _error(out)["type"] == "CallTimeout"
    assert sys.gettrace() is None


def test_output_is_bounded_and_other_threads_print_elsewhere(
    py: Py, capsys: pytest.CaptureFixture[str]
) -> None:
    code = (
        "import threading\n"
        "t = threading.Thread(target=lambda: print('from another thread'))\n"
        "t.start(); t.join(10)\n"
        "print('x' * 100000)\n"
        "import sys; print('oops', file=sys.stderr)\n"
    )
    ok, out = py.run(code)
    assert ok
    assert "from another thread" not in str(out["stdout"])
    assert len(str(out["stdout"]).encode()) == py.kp.MAX_OUTPUT_BYTES
    assert cast(int, out["output_dropped_bytes"]) > 0 and out["stderr"] == "oops\n"
    assert "from another thread" in capsys.readouterr().out


def test_read_mode_reports_a_change_and_write_mode_returns_its_receipt(py: Py) -> None:
    setup = py.world.add_setup("S")
    py.world.add_op(setup, "Rough")
    ok, out = py.run("cam.allOperations.item(0).name = 'Renamed'")
    assert not ok and out["code"] == "read_mode_violation"
    diff = cast(dict[str, object], cast(dict[str, object], out["receipt"])["diff"])
    edited = cast(dict[str, list[dict[str, object]]], diff["operations"])["edited"]
    assert edited[0]["name"] == {"before": "Rough", "after": "Renamed"}
    ok, out = py.run("doc.isModified = True", mode="write")
    assert ok
    diff = cast(dict[str, object], cast(dict[str, object], out["receipt"])["diff"])
    assert diff["changed"] is True and diff["modified"] == {
        "before": False,
        "after": True,
    }


def test_a_parameter_edit_is_a_change_on_a_modified_document(py: Py) -> None:
    op = py.world.add_op(py.world.add_setup("S"), "Rough")
    op.parameters.add(FParam("tolerance", "0.01 mm", FFloat(0.001)))
    py.doc.isModified = True
    ok, out = py.run(
        "cam.allOperations.item(0).parameters.itemByName('tolerance').expression"
        " = '0.02 mm'"
    )
    assert not ok and out["code"] == "read_mode_violation"
    diff = cast(dict[str, object], cast(dict[str, object], out["receipt"])["diff"])
    edited = cast(dict[str, list[dict[str, object]]], diff["operations"])["edited"]
    assert set(edited[0]) == {"id", "params"}


def test_closing_the_document_is_in_the_receipt(py: Py) -> None:
    ok, out = py.run("app.activeDocument = None", mode="write")
    diff = cast(dict[str, object], cast(dict[str, object], out["receipt"])["diff"])
    assert ok and diff["document_closed"] == {"before": "Plate", "after": None}


def test_toolpath_state_alone_is_not_a_change(py: Py) -> None:
    op = py.world.add_op(py.world.add_setup("S"), "Rough")
    ok, out = py.run("cam.allOperations.item(0).hasToolpath = True")
    assert ok and op.hasToolpath
    diff = cast(dict[str, object], cast(dict[str, object], out["receipt"])["diff"])
    assert diff["changed"] is False and "operations_toolpaths" in diff


def test_a_write_is_refused_while_a_command_dialog_is_open(py: Py) -> None:
    application().userInterface = SimpleNamespace(activeCommand="SketchCreate")
    ok, out = py.run("doc.isModified = True", mode="write")
    assert (
        not ok and out["code"] == "command_dialog_open" and py.doc.isModified is False
    )
    ok, out = py.run("result = doc.name")
    assert ok and out["result"] == "Plate"


@pytest.mark.parametrize(
    ("kwargs", "word"),
    [
        ({"code": " "}, "code"),
        ({"code": "x=1", "mode": "delete"}, "mode"),
        ({"code": "x=1", "timeout_s": 0}, "timeout_s"),
        ({"code": "x=1", "timeout_s": 301}, "timeout_s"),
        ({"code": "x=1", "args": [1]}, "args"),
    ],
)
def test_bad_input_runs_nothing(py: Py, kwargs: dict[str, object], word: str) -> None:
    out = py.kp.kit_python(**kwargs)
    assert (
        out["isError"]
        and cast(dict[str, object], out["payload"])["code"] == "invalid_input"
    )


# -- kit helpers --------------------------------------------------------------------


def _kit(py: Py, **kw: object) -> MagicMock:
    return cast(MagicMock, py.kit(**kw))


def _stepdown_params() -> FParams:
    params = FParams()
    params.add(FParam("useMultipleDepths", "false"))
    params.add(
        FParam("maximumStepdown", "1 mm", FFloat(0.1), locked_by="useMultipleDepths")
    )
    params.add(
        FParam(
            "topHeight_mode",
            "'from stock top'",
            FChoice(("from stock top", "from contour")),
        )
    )
    return params


def test_set_params_writes_switches_first_quotes_choices_and_reads_back(py: Py) -> None:
    target = SimpleNamespace(parameters=_stepdown_params())
    report = _kit(py).set_params(
        target,
        {
            "maximumStepdown": "1.5 mm",
            "useMultipleDepths": True,
            "topHeight_mode": "from contour",
        },
    )
    assert report["changed"] == {
        "useMultipleDepths": {"before": "false", "after": "true"},
        "maximumStepdown": {"before": "1 mm", "after": "1.5 mm"},
        "topHeight_mode": {"before": "'from stock top'", "after": "'from contour'"},
    }
    assert report["failed"] == {} and report["mismatched"] == {}


def test_set_params_refuses_bare_lengths_bad_choices_and_unknown_names(py: Py) -> None:
    params = _stepdown_params()
    report = _kit(py).set_params(
        SimpleNamespace(parameters=params),
        {
            "maximumStepdown": 1.5,
            "topHeight_mode": "from nowhere",
            "maximumStepdwn": "1 mm",
        },
    )
    failed = cast(dict[str, str], report["failed"])
    assert "'1.5 mm'" in failed["maximumStepdown"]
    assert "takes one of" in failed["topHeight_mode"]
    assert "did you mean maximumStepdown" in failed["maximumStepdwn"]
    assert params.rows["maximumStepdown"].writes == []


def test_set_params_quotes_and_escapes_text(py: Py) -> None:
    params = FParams().add(FParam("nc_program_comment", "''", FString("")))
    report = _kit(py).set_params(
        SimpleNamespace(parameters=params), {"nc_program_comment": "it's C:\\x"}
    )
    assert params.rows["nc_program_comment"].expression == "'it\\'s C:\\\\x'"
    assert report["failed"] == {}


def test_set_params_reports_a_write_that_did_not_land(py: Py) -> None:
    params = _stepdown_params()
    report = _kit(py).set_params(
        SimpleNamespace(parameters=params), {"maximumStepdown": "2 mm"}
    )
    assert report["mismatched"] == {
        "maximumStepdown": {"written": "2 mm", "read": "1 mm", "editable": True}
    }


def test_wait_uses_the_future_only_and_survives_doevents_errors(py: Py) -> None:
    op = py.world.add_op(py.world.add_setup("S"), "Rough")
    op.hasToolpath = op.isToolpathValid = True
    calls: list[int] = []

    def pump() -> None:
        calls.append(1)
        raise SystemError("doEvents mid-wait")

    out = _kit(py, pump_events=pump).wait(FFuture([op], 3))
    assert out["completed"] is True and calls
    assert cast(list[dict[str, object]], out["operations"])[0]["status"] == "valid"
    clock = iter([0.0, 0.0, 0.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0])
    late = _kit(py, clock=lambda: next(clock), deadline=100.0).wait(
        FFuture([op], 99), timeout_s=1.0
    )
    assert late["completed"] is False
    assert cast(list[dict[str, object]], late["operations"])[0]["status"] == "pending"


def test_generate_judges_each_operation(py: Py) -> None:
    setup = py.world.add_setup("S")
    good, empty, warned = (py.world.add_op(setup, n) for n in ("A", "B", "C"))
    empty.machining_s = 0.0
    warned.warning = "Top height is below the stock in the cutting area."
    out = _kit(py).generate([good, empty, warned])
    statuses = [r["status"] for r in cast(list[dict[str, object]], out["operations"])]
    assert out["completed"] is True and statuses == ["valid", "empty", "warning"]


def test_safe_delete_refuses_geometry_cam_selects(py: Py) -> None:
    body = FGeom("body-1")
    face = FGeom("face-7", "adsk::fusion::BRepFace", body=body)
    other = FGeom("body-2")
    op = py.world.add_op(py.world.add_setup("S"), "Drill")
    op.parameters.add(FParam("holeFaces", "", FCad([face])))
    kit = _kit(py)
    with pytest.raises(py.helpers.KitError) as e:
        kit.safe_delete(body)
    assert e.value.code == "selected_by_cam" and "Drill" in e.value.message
    assert not body.deleted
    assert kit.safe_delete(other) is True and other.deleted
    assert kit.safe_delete(op) is True and op.deleted
    with pytest.raises(py.helpers.KitError) as e:
        kit.safe_delete(FGeom("", "adsk::fusion::Sketch"))
    assert e.value.code == "identity_unknown"


def test_lookups_and_names(py: Py) -> None:
    setup = py.world.add_setup("Top")
    py.world.add_setup("Top 2")
    py.world.add_op(setup, "Rough")
    kit = _kit(py)
    assert kit.setup("Top") is setup and kit.setup(setup.operationId) is setup
    with pytest.raises(py.helpers.KitError) as e:
        kit.setup("Tpo")
    assert e.value.code == "not_found" and "Did you mean 'Top'" in e.value.message
    assert kit.find_operation("Top / Rough").name == "Rough"
    with pytest.raises(py.helpers.KitError):
        kit.find_operation("Top / Rouhg")
    assert [o.name for o in kit.operations("Top")] == ["Rough"]
    assert (
        kit.unique_name("Rough") == "Rough (2)"
        and kit.unique_name("Finish") == "Finish"
    )
    assert kit.mm(1.5) == 15.0 and kit.cm(15.0) == 1.5
    a = SimpleNamespace()
    assert kit.same(a, a) is True and kit.same(a, SimpleNamespace(__eq__=None)) is False


def test_tools_by_guid_and_stable_identity(py: Py) -> None:
    def tool(guid: str, tip: float) -> FTool:
        return FTool({"guid": guid, "type": "flat end mill", "description": "6mm",
                      "geometry": {"DC": 6.0, "tip-diameter": tip, "NOF": 3}})  # fmt: skip

    py.world.tools = [tool("g-1", 6.0), tool("g-2", 6.0)]
    kit = _kit(py)
    assert kit.tool("g-2") is py.world.tools[1]
    with pytest.raises(py.helpers.KitError):
        kit.tool("g-3")
    assert kit.tool_identity(tool("g-1", 6.0)) == kit.tool_identity(tool("g-1", 0.0))
    presets = SimpleNamespace(
        itemsByName=lambda n: [
            SimpleNamespace(name="Aluminum"),
            SimpleNamespace(name="aluminum 2"),
        ]
    )
    assert kit.preset(SimpleNamespace(presets=presets), "Aluminum").name == "Aluminum"


def test_add_operation_sets_the_input_before_add(
    py: Py, monkeypatch: pytest.MonkeyPatch
) -> None:
    cam_ns = cast(MagicMock, sys.modules["adsk.cam"])
    cam_ns.OperationStrategy.createFromString = lambda s: SimpleNamespace(
        isGenerationAllowed=s != "swarf"
    )
    setup = py.world.add_setup("S")
    py.world.add_op(setup, "Rough")
    kit = _kit(py)
    out = kit.add_operation(setup, "adaptive", name="Rough", tool=FTool({"guid": "g"}),
                            params={"tolerance": "0.02 mm"})  # fmt: skip
    assert out["name"] == "Rough (2)"
    [made] = py.world.inputs
    assert (
        made.generationMode == 1
        and made.parameters.rows["tolerance"].expression == "0.02 mm"
    )
    with pytest.raises(py.helpers.KitError) as e:
        kit.add_operation(setup, "swarf", name="X", tool=FTool({}))
    assert e.value.code == "strategy_not_entitled"


def test_set_heights_reports_an_inverted_order(py: Py) -> None:
    params = FParams()
    for h in ("clearance", "retract", "feed", "top", "bottom"):
        params.add(
            FParam(
                f"{h}Height_mode",
                "'from stock top'",
                FChoice(("from stock top", "from contour")),
            )
        )
        params.add(FParam(f"{h}Height_offset", "0 mm", FFloat(0.0)))
        params.add(
            FParam(
                f"{h}Height_value",
                "0",
                FFloat({"clearance": 1.0, "retract": 2.0}.get(h, 0.5)),
            )
        )
    out = _kit(py).set_heights(
        SimpleNamespace(parameters=params),
        clearance=("from stock top", "10 mm"), retract=("from stock top", "5 mm"),
        feed=("from stock top", "3 mm"), top=("from stock top", "0 mm"),
        bottom=("from contour", "0 mm"),
    )  # fmt: skip
    assert out["order_problems"] == ["clearance height is below the retract height"]
    assert params.rows["bottomHeight_mode"].expression == "'from contour'"


def test_cam_and_documents(py: Py) -> None:
    py.world.has_cam = False
    activated: list[str] = []

    def item_by_id(ident: str) -> SimpleNamespace:
        def activate() -> bool:
            activated.append(ident)
            py.world.has_cam = True
            return True

        return SimpleNamespace(activate=activate)

    app = application()
    app.userInterface = SimpleNamespace(workspaces=SimpleNamespace(itemById=item_by_id))
    kit = _kit(py)
    assert kit.cam() is not None and activated == ["CAMEnvironment"]
    tries: list[int] = []

    def find(file_id: str) -> object:
        tries.append(1)
        if len(tries) < 3:
            raise RuntimeError("file not found")
        return "file"

    opened = SimpleNamespace(activate=MagicMock(return_value=True))
    app.data = SimpleNamespace(findFileById=find)
    app.documents = SimpleNamespace(open=lambda f, visible: opened)
    assert kit.open_document("urn:x") is opened and len(tries) == 3
    opened.activate.assert_called_once()


def test_cam_stops_when_another_document_is_active(py: Py) -> None:
    py.world.has_cam = False
    activated: list[str] = []

    def item_by_id(ident: str) -> SimpleNamespace:
        return SimpleNamespace(activate=lambda: activated.append(ident))

    application().userInterface = SimpleNamespace(
        workspaces=SimpleNamespace(itemById=item_by_id)
    )
    kit = py.kit(document=py.doc, active=lambda d: False)
    with pytest.raises(py.helpers.KitError) as e:
        kit.cam()  # type: ignore[attr-defined]
    assert e.value.code == "document_switched" and activated == []


def test_a_wait_across_a_document_switch_stops_the_code(py: Py) -> None:
    other = FDoc("Bracket", World())
    sys.modules["adsk"].doEvents = other.activate  # type: ignore[attr-defined]
    ok, out = py.run("kit.pump(0)\ndoc.isModified = True", mode="write")
    assert not ok and out["code"] == "python_error"
    error = _error(out)
    assert error["kit_code"] == "document_switched"
    assert "Activate Plate" in str(error["message"])
    assert py.doc.isModified is False


def test_kit_lookups_stay_on_the_starting_document(py: Py) -> None:
    py.world.add_op(py.world.add_setup("Top"), "Rough")
    other = FDoc("Bracket", World())
    other.world.add_setup("Other")
    sys.modules["adsk"].other = other  # type: ignore[attr-defined]
    ok, out = py.run(
        "adsk.other.activate()\n"
        "result = [kit.setup('Top').name, [o.name for o in kit.operations()]]",
        mode="write",
    )
    assert ok and out["result"] == ["Top", ["Rough"]]


def test_kit_follows_a_document_it_opens(py: Py) -> None:
    other = FDoc("Bracket", World())
    other.world.add_op(other.world.add_setup("Other"), "Drill")
    app = application()
    app.data = SimpleNamespace(findFileById=lambda file_id: "file")
    app.documents = SimpleNamespace(open=lambda found, visible: other)
    ok, out = py.run(
        "kit.open_document('urn:x')\nkit.pump(0)\n"
        "result = [doc.name, kit.setup('Other').name, "
        "[o.name for o in kit.operations()]]",
        mode="write",
    )
    assert ok and out["result"] == ["Plate", "Other", ["Drill"]]


def test_mark_owned_reads_back(py: Py) -> None:
    op = py.world.add_op(py.world.add_setup("S"), "Rough")
    marks = _kit(py).mark_owned(op, workspace_id="w", logical_id="l", mutation_id="m")
    assert marks == {"workspace_id": "w", "logical_id": "l", "mutation_id": "m"}
    assert {a.name for a in op.attributes.rows} == {
        "workspace_id",
        "logical_id",
        "mutation_id",
    }


def test_face_refuses_a_changed_body(py: Py, monkeypatch: pytest.MonkeyPatch) -> None:
    faces = FColl(["f0", "f1"])
    body = SimpleNamespace(revisionId="r2", faces=faces)
    target = SimpleNamespace(body=body, occurrence=None)
    monkeypatch.setattr(py.helpers.targets, "resolve", lambda design, path: target)
    kit = _kit(py, design=lambda: object())
    assert (
        kit.face({"occurrence_path": "", "body_revision": "r2", "face_index": 1})
        == "f1"
    )
    with pytest.raises(py.helpers.KitError) as e:
        kit.face({"occurrence_path": "", "body_revision": "r1", "face_index": 1})
    assert e.value.code == "revision_changed"


def test_pump_stops_at_the_call_deadline(py: Py) -> None:
    now = [0.0]

    def clock() -> float:
        now[0] += 1.0
        return now[0]

    with pytest.raises(py.helpers.CallTimeout):
        _kit(py, clock=clock, deadline=3.0).pump(100.0)


def test_helpers_are_documented(py: Py) -> None:
    for name in py.helpers.kit_names():
        doc = getattr(py.helpers.Kit, name).__doc__
        assert doc and len(doc.strip()) > 20, name


def test_threads_are_unaffected_by_the_deadline_trace(py: Py) -> None:
    seen: list[bool] = []
    worker = threading.Thread(target=lambda: seen.append(True))
    with py.kp.deadline_trace(time.monotonic() - 1):
        worker.start()
        worker.join(10.0)
    assert not worker.is_alive()
    assert seen == [True]
