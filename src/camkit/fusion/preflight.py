"""Static checks of ``kit_python`` code, run in the kit's Python before it is
sent to Fusion. The agent does nothing: :meth:`Fusion.python` runs them.

1. Syntax: ``ast.parse`` errors with line and column.
2. API names against the running build's definition files
   (:mod:`camkit.fusion.apidefs`): every ``adsk.<module>.<Class>`` must exist.
   Members are checked where the receiver's type is known from simple
   inference (``app``, ``ui``, ``doc``, ``design``, ``cam``, ``X.cast(...)``,
   ``X.get()``, annotated names, property and method return types, iteration
   over typed collections) against the class, its bases and its subclasses
   (Fusion hands back the most derived type). Where only "some adsk object" is
   known, a member is flagged only if no class in the API has it. ``kit.<name>``
   must be a kit helper. Near names are suggested.
3. Hazards: the statically detectable rows of the Fusion trap registry, each
   rule with an id, a severity (``block`` or ``warn``) and the safe way. Rules
   from forum reports only are warnings.

A ``block`` finding stops the call before anything is sent
(``preflight_blocked``); ``preflight='warn'`` sends it anyway with the findings
as warnings, and ``preflight='off'`` skips the checks (you know the risk).
"""

from __future__ import annotations

import ast
import difflib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from camkit.errors import InvalidInput

from .apidefs import ApiIndex, ApiMember

type Severity = Literal["block", "warn"]
type Mode = Literal["read", "write"]
type PreflightSetting = Literal["on", "warn", "off"]

PRESET_NAMES = ("app", "ui", "doc", "design", "cam", "kit", "args", "adsk")
_KNOWN: Mapping[str, str] = {
    "app": "adsk.core.Application",
    "ui": "adsk.core.UserInterface",
    "doc": "adsk.core.Document",
    "design": "adsk.fusion.Design",
    "cam": "adsk.cam.CAM",
}
_PY_ATTRS = frozenset(
    name
    for kind in (str, list, dict, tuple, set, int, float, bytes, object, type)
    for name in dir(kind)
)


@dataclass(frozen=True, slots=True)
class Hazard:
    """One rule: ``row`` is the Fusion trap registry row it implements."""

    id: str
    row: str
    severity: Severity
    trap: str
    safe: str
    source: str


@dataclass(frozen=True, slots=True)
class Finding:
    id: str
    severity: Severity
    line: int
    col: int
    message: str
    suggestion: str = ""
    row: str = ""

    def text(self) -> str:
        extra = f" {self.suggestion}" if self.suggestion else ""
        where = f" [registry {self.row}]" if self.row else ""
        return f"line {self.line}: [{self.severity}] {self.id}: {self.message}{extra}{where}"


@dataclass(frozen=True, slots=True)
class PreflightReport:
    findings: tuple[Finding, ...]
    build: str | None
    """The Fusion build whose definitions were checked, or None (not found)."""

    @property
    def blocked(self) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.severity == "block")

    @property
    def warnings(self) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.severity == "warn")

    def summary(self) -> str:
        if not self.findings:
            return "preflight: no findings"
        return "\n".join(f.text() for f in self.findings)


# -- the hazard registry ------------------------------------------------------------

HAZARDS: Mapping[str, Hazard] = {
    h.id: h
    for h in (
        Hazard(
            "delete_selected_geometry", "1", "warn",
            "deleteMe() on geometry a setup or operation may select crashes Fusion",
            "use kit.safe_delete(entity), which refuses selected geometry",
            "vibe-kit references/fusion-mcp.md; f360-experiments fusion.py:388-391",
        ),
        Hazard(
            "tool_json_without_presets", "2", "block",
            "createFromJson with tool JSON whose start-values have no presets "
            "crashed Fusion's tool parser",
            "copy a real library entry's toJson() verbatim (it has presets)",
            "vibe-kit references/fusion-mcp.md",
        ),
        Hazard(
            "terminate_active_command", "3", "block",
            "ui.terminateActiveCommand() followed by a write crashed Fusion",
            "do not terminate commands from code; ask the user to close the dialog",
            "measured live 2026-11-30 (built-in MCP crash1)",
        ),
        Hazard(
            "generation_poll", "4", "block",
            "polling isGenerating in a loop slows generation about ninefold",
            "start generation and use kit.wait(future) or kit.generate(ops)",
            "f360-experiments fusion.py:303-305",
        ),
        Hazard(
            "generate_all", "5", "warn",
            "generateAllToolpaths on complex parts was reported to crash or stall",
            "use kit.generate(ops), one operation and future at a time",
            "Autodesk forum reports (not reproduced)",
        ),
        Hazard(
            "workspace_flip", "6", "warn",
            "switching Manufacture to Design and back was reported to crash",
            "stay in one workspace per run; kit.cam() opens Manufacture when needed",
            "Autodesk forum reports (not reproduced)",
        ),
        Hazard(
            "pocket_recognition", "7", "block",
            "createNewPocketRecognitionSelection can terminate Fusion",
            "select faces or curves (PocketSelection / ChainSelection) instead",
            "Fusion-Essentials AGENTS.md",
        ),
        Hazard(
            "template_file_open", "8", "warn",
            "opening a multi-reference CAM template file crashed Fusion",
            "apply templates from cam.templateLibrary (CAMTemplate objects)",
            "Fusion-Essentials notes (2705.1.4)",
        ),
        Hazard(
            "fatal_read", "9", "block",
            "reading Design.pmiSettings or DXFSketchExportOptions.units fails "
            "natively (uncatchable)",
            "do not read them",
            "Fusion-Essentials notes",
        ),
        Hazard(
            "adsk_thread", "10", "block",
            "a worker thread calling adsk is undefined behaviour and can crash",
            "touch adsk only on the main thread: do the work in this call",
            "Autodesk API docs, Working in a separate thread",
        ),
        Hazard(
            "long_wait", "12", "warn",
            "long sleeps and unbounded loops block Fusion's main thread",
            "keep calls short; use kit.pump/kit.wait (bounded) and poll across calls",
            "measured live (built-in MCP queued 69 s behind a script)",
        ),
        Hazard(
            "modal_dialog", "13", "warn",
            "a modal dialog blocks Fusion's main thread until a person answers",
            "return text in result instead of showing a dialog",
            "vibe-kit references/fusion-mcp.md",
        ),
        Hazard(
            "suppress_discards", "33", "warn",
            "suppressing an operation discards its toolpath for good",
            "regenerate instead of suppressing and unsuppressing",
            "f360-experiments fusion.py:41-44",
        ),
        Hazard(
            "identity_compare", "38", "warn",
            "Fusion objects are fresh wrappers on each access, so `is` is False "
            "for one entity",
            "compare with == or kit.same(a, b)",
            "Fusion-Essentials _write_guard.py",
        ),
        Hazard(
            "sketch_with_operations", "41", "warn",
            "CAM re-evaluates on every design change: sketches drawn while "
            "operations exist are up to 37x slower",
            "draw every sketch before creating operations",
            "f360-experiments fusion.py:171-175",
        ),
        Hazard(
            "unsupported_api", "D", "warn",
            "Autodesk marks this member unsupported or preview: it may vanish",
            "prefer a supported member; expect it to change",
            "Fusion-Essentials UNSUPPORTED_API.md",
        ),
        Hazard(
            "library_query_crash", "46", "block",
            "MachineQuery.execute() and PostConfigurationQuery.execute() crashed "
            "Fusion 2706.1.17 (twice, in getMachinesFromQuery/getPostsFromQuery)",
            "list the library by URL: lib.childAssetURLs(lib.urlByLocation(loc)), "
            "then lib.machineAtURL(url) or lib.postConfigurationAtURL(url)",
            "measured live 2026-12-01 (kit_python, CER crash reports)",
        ),
        Hazard(
            "read_mode_write", "mode", "warn",
            "mode='read' code that changes the document is reported as "
            "read_mode_violation after it ran (nothing is rolled back)",
            "use mode='write' with document=... for changes",
            "kit_python contract",
        ),
    )
}  # fmt: skip
"""Every static rule, by id. ``row`` is the Fusion trap registry row
(``D``: its unsupported-API list; ``mode``: the read/write contract)."""

API_RULES: Mapping[str, Severity] = {
    "syntax_error": "block",
    "unknown_api_name": "block",
    "unknown_api_member": "block",
    "unknown_member_somewhere": "warn",
    "read_only_property": "block",
    "unknown_kit_helper": "block",
}

_MUTATORS = frozenset(
    {
        "add", "addSimple", "addByTwoPoints", "addByThreePoints", "addByCenterRadius",
        "addCenterPointRectangle", "addTwoPointRectangle", "addNewComponent",
        "addExistingComponent", "deleteMe", "createFromCAMTemplate",
        "createFromCAMTemplate2", "generateToolpath", "generateAllToolpaths",
        "postProcess", "save", "saveAs", "close", "activate", "applyCurveSelections",
        "importToTarget", "importToTarget2", "importToNewDocument", "clear",
        "removeByItem", "removeByIndex", "moveToComponent", "deleteAll",
    }
)  # fmt: skip
_KIT_WRITES = frozenset(
    {
        "set_params", "set_heights", "safe_delete", "mark_owned", "add_operation",
        "generate", "cam", "open_document",
    }
)  # fmt: skip
_DIALOGS = frozenset(
    {"messageBox", "inputBox", "selectEntity", "showOpen", "showSave", "showDialog"}
)
_THREADS = frozenset({"Thread", "Timer", "ThreadPoolExecutor"})
_UNSUPPORTED_ANYWHERE = frozenset(
    {
        "isIncludingInvisibleBodies",
        "isIncludingInvisibleComponents",
        "outputGeometry",
        "messageLog",
        "createFromContent",
        "createFromTemplate",
    }
)
_UNSUPPORTED_ON = {("adsk.cam.CAMAdditiveContainer", "children")}
_LOCAL_COLLECTIONS = frozenset({"adsk.core.ObjectCollection"})


# -- inferred types -----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _T:
    kind: Literal[
        "cls", "classref", "module", "adsk", "kit", "kitfn", "method", "list", "func"
    ]
    name: str = ""
    member: ApiMember | None = None

    @property
    def adskish(self) -> bool:
        return self.kind in ("cls", "classref", "adsk")


_ADSK = _T("adsk")
_ROOT = "adsk.core.Base"


@dataclass(slots=True)
class _Scope:
    names: dict[str, _T | None] = field(default_factory=dict)


# -- rules ------------------------------------------------------------------------


type _CallRule = Callable[["_Checker", ast.Call, str, _T | None], None]


def _rule_delete(c: _Checker, node: ast.Call, attr: str, recv: _T | None) -> None:
    """Row 1: ``deleteMe()`` on design objects, or on objects of unknown type
    (warn). A known class outside ``adsk.fusion`` (a CAM object, an appearance,
    an attribute) is not geometry a setup or operation selects."""
    known = recv is not None and recv.kind == "cls"
    if attr == "deleteMe" and not (
        known and recv is not None and not recv.name.startswith("adsk.fusion.")
    ):
        c.hazard("delete_selected_geometry", node)


def _rule_tool_json(c: _Checker, node: ast.Call, attr: str, recv: _T | None) -> None:
    """Row 2: ``createFromJson`` with literal tool JSON lacking presets (block)."""
    if attr != "createFromJson" or not node.args:
        return
    arg = node.args[0]
    if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
        return
    try:
        data = json.loads(arg.value)
    except ValueError:
        return
    tools = data.get("data") if isinstance(data, dict) else None
    rows = tools if isinstance(tools, list) else [data]
    for tool in rows:
        start = tool.get("start-values") if isinstance(tool, dict) else None
        presets = start.get("presets") if isinstance(start, dict) else None
        if not (isinstance(presets, list) and presets):
            c.hazard("tool_json_without_presets", node)
            return


def _rule_terminate(c: _Checker, node: ast.Call, attr: str, recv: _T | None) -> None:
    """Row 3: ``terminateActiveCommand()`` (block)."""
    if attr == "terminateActiveCommand":
        c.hazard("terminate_active_command", node)


def _rule_generate_all(c: _Checker, node: ast.Call, attr: str, recv: _T | None) -> None:
    """Row 5: ``generateAllToolpaths`` (warn: forum reports only)."""
    if attr == "generateAllToolpaths":
        c.hazard("generate_all", node)


def _rule_workspace(c: _Checker, node: ast.Call, attr: str, recv: _T | None) -> None:
    """Row 6: switching to the Design workspace by id (warn: forum reports)."""
    if attr == "itemById" and any(
        isinstance(a, ast.Constant) and a.value == "FusionSolidEnvironment"
        for a in node.args
    ):
        c.hazard("workspace_flip", node)


def _rule_pocket(c: _Checker, node: ast.Call, attr: str, recv: _T | None) -> None:
    """Row 7: native pocket recognition selection (block)."""
    if attr == "createNewPocketRecognitionSelection":
        c.hazard("pocket_recognition", node)


def _rule_template(c: _Checker, node: ast.Call, attr: str, recv: _T | None) -> None:
    """Row 8: opening a CAM template file (warn)."""
    by_file = attr == "createFromFile" and recv is not None and "Template" in recv.name
    literal = any(
        isinstance(a, ast.Constant)
        and isinstance(a.value, str)
        and a.value.lower().endswith(".f3dhsm-template")
        for a in node.args
    )
    if by_file or literal:
        c.hazard("template_file_open", node)


def _rule_thread(c: _Checker, node: ast.Call, attr: str, recv: _T | None) -> None:
    """Row 10: starting a thread in code that has adsk (block)."""
    if attr in _THREADS:
        c.hazard("adsk_thread", node)


def _rule_sleep(c: _Checker, node: ast.Call, attr: str, recv: _T | None) -> None:
    """Row 12: ``time.sleep`` in a loop or past ``timeout_s`` in total (warn)."""
    if attr != "sleep" or (recv is not None and recv.kind != "module"):
        return
    seconds = node.args[0] if node.args else None
    if c.loops:
        c.hazard("long_wait", node, "time.sleep inside a loop can run past timeout_s.")
    elif isinstance(seconds, ast.Constant) and isinstance(seconds.value, int | float):
        c.slept += float(seconds.value)
        if c.slept > c.timeout_s:
            c.hazard("long_wait", node, f"sleeps total {c.slept:g} s, over timeout_s.")


def _rule_dialog(c: _Checker, node: ast.Call, attr: str, recv: _T | None) -> None:
    """Row 13: modal dialogs (warn; the registry guards this at run time too)."""
    if attr in _DIALOGS:
        c.hazard("modal_dialog", node)


def _rule_sketch(c: _Checker, node: ast.Call, attr: str, recv: _T | None) -> None:
    """Row 41: adding a sketch (warn: draw sketches before operations exist)."""
    if attr == "add" and (
        (recv is not None and recv.name == "adsk.fusion.Sketches")
        or (
            isinstance(node.func, ast.Attribute)
            and _tail(node.func.value) == "sketches"
        )
    ):
        c.hazard("sketch_with_operations", node)


_CRASHING_QUERIES = frozenset(
    {"adsk.cam.MachineQuery", "adsk.cam.PostConfigurationQuery"}
)


def _rule_library_query(
    c: _Checker, node: ast.Call, attr: str, recv: _T | None
) -> None:
    """Row 46 (new, live): ``execute()`` on a machine or post library query
    (block)."""
    if attr != "execute":
        return
    typed = recv is not None and recv.name in _CRASHING_QUERIES
    func = node.func
    chained = (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Call)
        and _tail(func.value.func) == "createQuery"
        and isinstance(func.value.func, ast.Attribute)
        and _tail(func.value.func.value) in ("machineLibrary", "postLibrary")
    )
    if typed or chained:
        c.hazard("library_query_crash", node)


def _rule_read_mode_call(
    c: _Checker, node: ast.Call, attr: str, recv: _T | None
) -> None:
    """Mode contract: a mutating call in ``mode='read'`` (warn)."""
    if c.mode != "read" or recv is None:
        return
    if recv.kind == "kit" and attr in _KIT_WRITES:
        c.hazard("read_mode_write", node, f"kit.{attr} changes the document.")
    elif recv.adskish and attr in _MUTATORS and recv.name not in _LOCAL_COLLECTIONS:
        c.hazard("read_mode_write", node, f".{attr}() changes the document.")


CALL_RULES: tuple[_CallRule, ...] = (
    _rule_delete,
    _rule_tool_json,
    _rule_terminate,
    _rule_generate_all,
    _rule_workspace,
    _rule_pocket,
    _rule_template,
    _rule_thread,
    _rule_sleep,
    _rule_dialog,
    _rule_sketch,
    _rule_library_query,
    _rule_read_mode_call,
)


def _tail(node: ast.expr) -> str:
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return ""


# -- the checker ------------------------------------------------------------------


class _Checker:
    def __init__(
        self,
        code: str,
        *,
        mode: Mode,
        timeout_s: float,
        index: ApiIndex | None,
        helpers: frozenset[str] | None,
    ) -> None:
        self.lines = code.splitlines()
        self.mode = mode
        self.timeout_s = timeout_s
        self.index = index
        self.helpers = helpers
        self.findings: list[Finding] = []
        self.loops = 0
        self.slept = 0.0
        self.scopes: list[_Scope] = [_Scope(self._preset())]
        self._seen: set[tuple[str, int, int]] = set()

    def _preset(self) -> dict[str, _T | None]:
        names: dict[str, _T | None] = {"adsk": _T("module", "adsk"), "kit": _T("kit")}
        for name, cls in _KNOWN.items():
            known = self.index is not None and cls in self.index.classes
            names[name] = _T("cls", cls) if known else _ADSK
        names["args"] = None
        return names

    # findings ---------------------------------------------------------------

    def add(
        self,
        rule: str,
        severity: Severity,
        node: ast.AST,
        message: str,
        suggestion: str = "",
        row: str = "",
    ) -> None:
        line = getattr(node, "lineno", 0)
        col = getattr(node, "col_offset", 0)
        key = (rule, line, col)
        if key in self._seen:
            return
        self._seen.add(key)
        self.findings.append(
            Finding(rule, severity, line, col + 1, message, suggestion, row)
        )

    def hazard(self, hazard_id: str, node: ast.AST, detail: str = "") -> None:
        h = HAZARDS[hazard_id]
        message = f"{h.trap}." + (f" {detail}" if detail else "")
        self.add(hazard_id, h.severity, node, message, f"Safe way: {h.safe}.", h.row)

    # scopes ------------------------------------------------------------------

    def lookup(self, name: str) -> _T | None:
        for scope in reversed(self.scopes):
            if name in scope.names:
                return scope.names[name]
        return None

    def bind(self, name: str, value: _T | None) -> None:
        self.scopes[-1].names[name] = value

    # types --------------------------------------------------------------------

    def _value_of(self, member: ApiMember) -> _T | None:
        if member.kind in ("method", "static", "function"):
            return _T("method", member.qualname, member)
        return self._result_of(member)

    @staticmethod
    def _typed(name: str) -> _T:
        """A known class; ``Base`` says no more than "some Fusion object"."""
        return _ADSK if name == _ROOT else _T("cls", name)

    def _result_of(self, member: ApiMember) -> _T | None:
        if member.returns is not None:
            return self._typed(member.returns)
        if member.element is not None:
            return _T("list", member.element)
        return None

    def annotation(self, node: ast.expr | None) -> _T | None:
        if node is None:
            return None
        found = self.ev(node, report=False)
        if found is not None and found.kind == "classref":
            return _T("cls", found.name)
        return None

    def element_of(self, t: _T | None) -> _T | None:
        if t is None:
            return None
        if t.kind == "list":
            return self._typed(t.name)
        if t.kind == "cls" and self.index is not None:
            it = self.index.member(t.name, "__iter__")
            if it is not None and it.element is not None:
                return self._typed(it.element)
            item = self.index.member(t.name, "item")
            if item is not None and item.returns is not None:
                return self._typed(item.returns)
            return _ADSK
        return _ADSK if t.kind == "adsk" else None

    # expressions ---------------------------------------------------------------

    def ev(self, node: ast.expr, *, report: bool = True) -> _T | None:
        """The inferred type of ``node``; checks every sub-expression once."""
        if isinstance(node, ast.Name):
            return self.lookup(node.id)
        if isinstance(node, ast.Attribute):
            base = self.ev(node.value, report=report)
            return self.attribute(node, base, report=report)
        if isinstance(node, ast.Call):
            return self.call(node, report=report)
        if isinstance(node, ast.ListComp | ast.SetComp | ast.GeneratorExp):
            return self.comprehension(node, report=report)
        if isinstance(node, ast.Subscript):
            base = self.ev(node.value, report=report)
            self.ev(node.slice, report=report)
            if base is not None and base.kind == "cls" and self.index is not None:
                getter = self.index.member(base.name, "__getitem__")
                if getter is not None and getter.returns is not None:
                    return self._typed(getter.returns)
            if base is not None and base.kind == "list":
                return self._typed(base.name)
            return _ADSK if base is not None and base.adskish else None
        if isinstance(node, ast.Compare):
            left = self.ev(node.left, report=report)
            rights = [self.ev(c, report=report) for c in node.comparators]
            if report:
                self.compare(node, left, rights)
            return None
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                self.ev(child, report=report)
            elif isinstance(child, ast.comprehension):
                self.ev(child.iter, report=report)
                for cond in child.ifs:
                    self.ev(cond, report=report)
        return None

    def comprehension(
        self, node: ast.ListComp | ast.SetComp | ast.GeneratorExp, *, report: bool
    ) -> _T | None:
        """``[x.item(i) for i in ...]``: a list of the element's class. The
        targets are bound in a scope of their own, as Python binds them."""
        self.scopes.append(_Scope())
        try:
            for generator in node.generators:
                items = self.ev(generator.iter, report=report)
                self.store(generator.target, self.element_of(items), None)
                for condition in generator.ifs:
                    self.ev(condition, report=report)
            element = self.ev(node.elt, report=report)
        finally:
            self.scopes.pop()
        if element is not None and element.kind == "cls":
            return _T("list", element.name)
        return None

    def compare(
        self, node: ast.Compare, left: _T | None, rights: list[_T | None]
    ) -> None:
        """Row 38: ``is`` between two Fusion objects (warn)."""
        sides = [node.left, *node.comparators]
        for i, op in enumerate(node.ops):
            if not isinstance(op, ast.Is | ast.IsNot):
                continue
            a, b = (left if i == 0 else rights[i - 1]), rights[i]
            if any(isinstance(s, ast.Constant) for s in (sides[i], sides[i + 1])):
                continue
            if a is not None and b is not None and a.adskish and b.adskish:
                self.hazard("identity_compare", node)

    def attribute(
        self, node: ast.Attribute, base: _T | None, *, report: bool
    ) -> _T | None:
        attr = node.attr
        index = self.index
        if report and isinstance(node.ctx, ast.Load):
            self.attribute_hazards(node, base)
        if base is None:
            return None
        if base.kind == "kit":
            if report and self.helpers is not None and attr not in self.helpers:
                near = difflib.get_close_matches(attr, sorted(self.helpers), n=3)
                self.add(
                    "unknown_kit_helper", "block", node,
                    f"kit has no helper {attr!r}.",
                    _did_you_mean([f"kit.{n}" for n in near])
                    + "List them: camkit api show kit.",
                )  # fmt: skip
            return _T("kitfn", attr)
        if index is None:
            return _ADSK if base.adskish or base.kind == "module" else None
        if base.kind == "module":
            return self.module_attribute(node, base.name, report=report)
        if base.kind == "classref":
            member = index.member(base.name, attr)
            if member is None:
                if report and not attr.startswith("__"):
                    self.missing(node, base.name, attr, block=True)
                return _ADSK
            return self._value_of(member)
        if base.kind == "cls":
            member = index.member_anywhere_below(base.name, attr)
            if member is None:
                if (
                    report
                    and not attr.startswith("__")
                    and isinstance(node.ctx, ast.Load)
                ):
                    self.missing(node, base.name, attr, block=True)
                return _ADSK
            return self._value_of(member)
        if base.kind == "adsk":
            if (
                report
                and isinstance(node.ctx, ast.Load)
                and not attr.startswith("_")
                and attr not in index.member_names
                and attr not in _PY_ATTRS
            ):
                self.missing(node, None, attr, block=False)
            return _ADSK
        return None

    def module_attribute(
        self, node: ast.Attribute, module: str, *, report: bool
    ) -> _T | None:
        index = self.index
        assert index is not None
        dotted = f"{module}.{node.attr}"
        if dotted in index.modules:
            return _T("module", dotted)
        if dotted in index.classes:
            return _T("classref", dotted)
        if dotted in index.functions:
            return _T("method", dotted, index.functions[dotted])
        if report:
            if module == "adsk":
                pool = [m.rsplit(".", 1)[1] for m in index.modules]
                pool += index.module_functions("adsk")
            else:
                pool = index.classes_in(module) + index.module_functions(module)
            near = difflib.get_close_matches(node.attr, pool, n=3)
            elsewhere = [
                c.qualname
                for c in index.classes.values()
                if c.name == node.attr and c.module != module
            ]
            hint = _did_you_mean([f"{module}.{n}" for n in near] + elsewhere[:3])
            self.add(
                "unknown_api_name", "block", node,
                f"{dotted} does not exist in Fusion {self.build()}.",
                hint + "Look it up: camkit api search <words>.",
            )  # fmt: skip
        return _ADSK

    def build(self) -> str:
        source = self.index.source if self.index is not None else None
        return source.build if source is not None else "(unknown build)"

    def missing(
        self, node: ast.Attribute, cls: str | None, attr: str, *, block: bool
    ) -> None:
        index = self.index
        assert index is not None
        if cls is not None:
            pool = sorted(index.names_below(cls))
            where = f"{cls} (or a subclass)"
        else:
            pool = sorted(index.member_names)
            where = "any Fusion API class"
        near = difflib.get_close_matches(attr, pool, n=3)
        self.add(
            "unknown_api_member" if block else "unknown_member_somewhere",
            "block" if block else "warn",
            node,
            f".{attr} is not a member of {where} in Fusion {self.build()}.",
            _did_you_mean([f".{n}" for n in near])
            + f"Look it up: camkit api show {cls.rsplit('.', 1)[1] if cls else attr}.",
        )

    def attribute_hazards(self, node: ast.Attribute, base: _T | None) -> None:
        attr = node.attr
        if attr == "isGenerating" and self.loops:
            self.hazard("generation_poll", node)
        if attr == "pmiSettings" or (
            attr == "units"
            and base is not None
            and base.kind == "cls"
            and base.name == "adsk.fusion.DXFSketchExportOptions"
        ):
            self.hazard("fatal_read", node)
        typed = base is not None and base.kind == "cls"
        if attr in _UNSUPPORTED_ANYWHERE or (
            typed and base is not None and (base.name, attr) in _UNSUPPORTED_ON
        ):
            self.hazard("unsupported_api", node, f".{attr}")

    def call(self, node: ast.Call, *, report: bool) -> _T | None:
        func = self.ev(node.func, report=report)
        for arg in node.args:
            self.ev(arg.value if isinstance(arg, ast.Starred) else arg, report=report)
        for kw in node.keywords:
            self.ev(kw.value, report=report)
        attr = _tail(node.func)
        recv: _T | None = None
        if isinstance(node.func, ast.Attribute):
            recv = self.ev(node.func.value, report=False)
        if report:
            for rule in CALL_RULES:
                rule(self, node, attr, recv)
        if func is None:
            return None
        if func.kind == "classref":
            return _T("cls", func.name)
        if func.kind == "method" and func.member is not None:
            if (
                func.member.name == "cast"
                and recv is not None
                and recv.kind == "classref"
            ):
                return _T("cls", recv.name)
            return self._result_of(func.member)
        if func.kind == "kitfn" and self.index is not None:
            helper = self.index.helpers.get(func.name)
            return self._result_of(helper) if helper is not None else None
        if func.kind == "adsk":
            return _ADSK
        return None

    # statements --------------------------------------------------------------

    def store(
        self, target: ast.expr, value: _T | None, value_node: ast.expr | None
    ) -> None:
        if isinstance(target, ast.Name):
            self.bind(target.id, value)
        elif isinstance(target, ast.Tuple | ast.List):
            for element in target.elts:
                self.store(element, None, None)
        elif isinstance(target, ast.Attribute):
            base = self.ev(target.value)
            self.store_attribute(target, base, value_node)
        elif isinstance(target, ast.Subscript):
            self.ev(target.value)
            self.ev(target.slice)

    def store_attribute(
        self, target: ast.Attribute, base: _T | None, value: ast.expr | None
    ) -> None:
        attr = target.attr
        if (
            attr == "isSuppressed"
            and isinstance(value, ast.Constant)
            and value.value is True
        ):
            self.hazard("suppress_discards", target)
        if base is None:
            return
        if self.mode == "read" and base.adskish:
            self.hazard(
                "read_mode_write", target, f"Setting .{attr} changes the document."
            )
        if base.kind != "cls" or self.index is None:
            return
        member = self.index.member_anywhere_below(base.name, attr)
        if member is None:
            self.missing(target, base.name, attr, block=True)
        elif member.kind == "property" and not member.writable:
            writable = any(
                (m := self.index.member(c, attr)) is not None and m.writable
                for c in self.index.descendants(base.name)
            )
            if not writable:
                self.add(
                    "read_only_property", "block", target,
                    f"{member.qualname} is read-only; setting it raises.",
                    f"Look it up: camkit api show {member.qualname}.",
                )  # fmt: skip

    def body(self, statements: Sequence[ast.stmt]) -> None:
        for statement in statements:
            self.stmt(statement)

    def stmt(self, node: ast.stmt) -> None:
        if isinstance(node, ast.Assign):
            value = self.ev(node.value)
            for target in node.targets:
                self.store(target, value, node.value)
        elif isinstance(node, ast.AnnAssign):
            value = self.ev(node.value) if node.value is not None else None
            hinted = self.annotation(node.annotation)
            self.store(node.target, hinted or value, node.value)
        elif isinstance(node, ast.AugAssign):
            self.ev(node.value)
            self.ev(node.target)
        elif isinstance(node, ast.For | ast.AsyncFor):
            items = self.ev(node.iter)
            self.store(node.target, self.element_of(items), None)
            self.loop(node.body)
            self.body(node.orelse)
        elif isinstance(node, ast.While):
            self.loops += 1
            self.ev(node.test)
            self.loops -= 1
            forever = isinstance(node.test, ast.Constant) and bool(node.test.value)
            if forever and not _exits(node.body):
                self.hazard("long_wait", node, "while True without break never ends.")
            self.loop(node.body)
            self.body(node.orelse)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "adsk" or alias.name.startswith("adsk."):
                    if alias.asname:
                        self.bind(alias.asname, _T("module", alias.name))
                    else:
                        self.bind("adsk", _T("module", "adsk"))
                else:
                    self.bind((alias.asname or alias.name).split(".")[0], None)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            for alias in node.names:
                bound = alias.asname or alias.name
                if module == "adsk" or module.startswith("adsk."):
                    target = ast.Attribute(
                        value=_dotted(module), attr=alias.name, ctx=ast.Load()
                    )
                    ast.copy_location(target, node)
                    ast.fix_missing_locations(target)
                    self.bind(bound, self.ev(target))
                else:
                    self.bind(bound, None)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            for decorator in node.decorator_list:
                self.ev(decorator)
            self.bind(node.name, None)
            scope = _Scope()
            for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                scope.names[arg.arg] = self.annotation(arg.annotation)
            self.scopes.append(scope)
            saved, self.loops = self.loops, 0
            self.body(node.body)
            self.loops = saved
            self.scopes.pop()
        elif isinstance(node, ast.ClassDef):
            self.bind(node.name, None)
            self.scopes.append(_Scope())
            self.body(node.body)
            self.scopes.pop()
        else:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.expr):
                    self.ev(child)
                elif isinstance(child, ast.stmt):
                    self.stmt(child)
                elif isinstance(child, ast.withitem):
                    value = self.ev(child.context_expr)
                    if child.optional_vars is not None:
                        self.store(child.optional_vars, value, None)
                elif isinstance(child, ast.ExceptHandler):
                    if child.type is not None:
                        self.ev(child.type)
                    if child.name:
                        self.bind(child.name, None)
                    self.body(child.body)
                elif isinstance(child, ast.match_case):
                    self.body(child.body)

    def loop(self, statements: Sequence[ast.stmt]) -> None:
        self.loops += 1
        self.body(statements)
        self.loops -= 1


def _exits(statements: Sequence[ast.stmt]) -> bool:
    """Whether a ``break`` of this loop (not of a nested one) or a ``return``
    is in ``statements``."""
    for statement in statements:
        if isinstance(statement, ast.Break | ast.Return):
            return True
        if isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            continue
        if isinstance(statement, ast.For | ast.AsyncFor | ast.While):
            nested = [n for n in ast.walk(statement) if isinstance(n, ast.Return)]
            if nested:
                return True
            continue
        children = [
            c for c in ast.iter_child_nodes(statement) if isinstance(c, ast.stmt)
        ]
        handlers = [
            h
            for c in ast.iter_child_nodes(statement)
            if isinstance(c, ast.ExceptHandler | ast.match_case)
            for h in c.body
        ]
        if _exits(children + handlers):
            return True
    return False


def _dotted(name: str) -> ast.expr:
    parts = name.split(".")
    node: ast.expr = ast.Name(id=parts[0], ctx=ast.Load())
    for part in parts[1:]:
        node = ast.Attribute(value=node, attr=part, ctx=ast.Load())
    return node


def _did_you_mean(names: Sequence[str]) -> str:
    unique = list(dict.fromkeys(names))
    return f"Did you mean {', '.join(unique)}? " if unique else ""


def check(
    code: str,
    *,
    mode: Mode = "read",
    timeout_s: float = 30.0,
    index: ApiIndex | None = None,
    helpers: frozenset[str] | None = None,
) -> PreflightReport:
    """Every finding for ``code`` (sorted by line). ``index`` None skips the API
    name checks (no definitions found); ``helpers`` None skips the kit check."""
    build = index.source.build if index is not None and index.source else None
    try:
        tree = ast.parse(code, filename="<kit_python>")
    except SyntaxError as e:
        finding = Finding(
            "syntax_error",
            "block",
            e.lineno or 0,
            e.offset or 0,
            e.msg or "invalid syntax",
        )
        return PreflightReport((finding,), build)
    checker = _Checker(
        code, mode=mode, timeout_s=timeout_s, index=index, helpers=helpers
    )
    checker.body(tree.body)
    findings = sorted(checker.findings, key=lambda f: (f.line, f.col, f.id))
    return PreflightReport(tuple(findings), build)


def blocked_error(report: PreflightReport) -> InvalidInput:
    """The error for a report with ``block`` findings: what and how to override."""
    lines = "\n".join(f.text() for f in report.blocked)
    return InvalidInput(
        "preflight_blocked",
        f"Nothing was sent to Fusion. Preflight found:\n{lines}\nFix the code. If "
        "you know the risk, pass preflight='warn' (send anyway, findings as "
        "warnings) or preflight='off'.",
        details={"findings": len(report.blocked), "build": report.build},
    )


def hazard_table() -> str:
    """The hazard rules as a Markdown table (the cookbook's hazard section is
    this text; a test keeps them equal)."""
    lines = [
        "| Rule | Registry row | Severity | Trap | Safe way |",
        "| --- | --- | --- | --- | --- |",
    ]
    for h in HAZARDS.values():
        trap = h.trap.replace("|", "\\|")
        safe = h.safe.replace("|", "\\|")
        lines.append(f"| `{h.id}` | {h.row} | {h.severity} | {trap} | {safe} |")
    return "\n".join(lines)


__all__ = [
    "API_RULES",
    "HAZARDS",
    "Finding",
    "Hazard",
    "PreflightReport",
    "blocked_error",
    "check",
    "hazard_table",
]
