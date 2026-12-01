"""Preflight of ``kit_python`` code: syntax, API names against definition
files (a fake tree, and the installed Fusion's when present) and hazards."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from defs_fakes import write_defs

from camkit.fusion import apidefs, preflight
from camkit.fusion.apidefs import ApiIndex, DefsSource
from camkit.fusion.preflight import HAZARDS, Mode


@pytest.fixture
def index(tmp_path: Path) -> Iterator[ApiIndex]:
    folder = write_defs(tmp_path)
    yield apidefs.load(DefsSource(folder, "test-build", "env"))


def _ids(code: str, index: ApiIndex, mode: Mode = "read") -> dict[str, str]:
    report = preflight.check(
        code, mode=mode, timeout_s=30.0, index=index, helpers=frozenset(index.helpers)
    )
    return {f.id: f.severity for f in report.findings}


# Each hazard rule: (mode, code that fires it, code that does not).
EXAMPLES: dict[str, tuple[Mode, str, str]] = {
    "delete_selected_geometry": (
        "write",
        "design.rootComponent.bRepBodies.item(0).deleteMe()",
        "cam.setups.item(0).deleteMe()",
    ),
    "tool_json_without_presets": (
        "write",
        'adsk.cam.ToolLibrary.createFromJson(\'{"data": [{"guid": "g", '
        '"start-values": {"presets": []}}]}\')',
        'adsk.cam.ToolLibrary.createFromJson(\'{"data": [{"guid": "g", '
        '"start-values": {"presets": [{"name": "a"}]}}]}\')',
    ),
    "terminate_active_command": (
        "read",
        "ui.terminateActiveCommand()",
        "result = ui.objectType",
    ),
    "generation_poll": (
        "read",
        "op = adsk.cam.Operation.cast(x)\nwhile op.isGenerating:\n    kit.pump()",
        "op = adsk.cam.Operation.cast(x)\nresult = op.isGenerating",
    ),
    "generate_all": (
        "write",
        "f = cam.generateAllToolpaths(False)",
        "result = kit.generate()",
    ),
    "workspace_flip": (
        "write",
        "w = ui.workspaces.itemById('FusionSolidEnvironment')",
        "w = ui.workspaces.itemById('CAMEnvironment')",
    ),
    "pocket_recognition": (
        "write",
        "s = cam.setups.item(0).createNewPocketRecognitionSelection()",
        "s = cam.setups.item(0).operations",
    ),
    "template_file_open": (
        "write",
        "t = adsk.cam.CAMTemplate.createFromFile('/x/a.f3dhsm-template')",
        "result = 'a template'",
    ),
    "fatal_read": ("read", "p = design.pmiSettings", "p = design.rootComponent"),
    "adsk_thread": (
        "read",
        "import threading\nthreading.Thread(target=lambda: app.activeDocument).start()",
        "import threading\nresult = threading.active_count()",
    ),
    "long_wait": ("read", "import time\ntime.sleep(45)", "import time\ntime.sleep(1)"),
    "modal_dialog": ("read", "ui.messageBox('hi')", "result = 'hi'"),
    "suppress_discards": (
        "write",
        "cam.setups.item(0).isSuppressed = True",
        "cam.setups.item(0).isSuppressed = False",
    ),
    "identity_compare": (
        "read",
        "a = cam.setups.item(0)\nb = cam.setups.item(1)\nresult = a is b",
        "a = cam.setups.item(0)\nb = cam.setups.item(1)\nresult = a == b or a is None",
    ),
    "sketch_with_operations": (
        "write",
        "s = design.rootComponent.sketches.add(None)",
        "s = design.rootComponent.sketches",
    ),
    "unsupported_api": (
        "read",
        "log = adsk.cam.Operation.cast(x).messageLog",
        "s = adsk.cam.Operation.cast(x).strategy",
    ),
    "library_query_crash": (
        "read",
        "lib = adsk.cam.CAMManager.get().libraryManager.machineLibrary\n"
        "q = lib.createQuery(5)\nmachines = q.execute()",
        "lib = adsk.cam.CAMManager.get().libraryManager.machineLibrary\n"
        "urls = lib.childAssetURLs(None)",
    ),
    "read_mode_write": (
        "read",
        "cam.setups.item(0).name = 'x'",
        "c = adsk.core.ObjectCollection.create()\nc.add(cam.setups.item(0))",
    ),
}


def test_every_hazard_rule_has_examples() -> None:
    assert set(EXAMPLES) == set(HAZARDS)


@pytest.mark.parametrize("rule", sorted(HAZARDS))
def test_each_hazard_rule_fires_and_stays_quiet(rule: str, index: ApiIndex) -> None:
    mode, fire, quiet = EXAMPLES[rule]
    fired = _ids(fire, index, mode)
    assert fired.get(rule) == HAZARDS[rule].severity, fired
    assert rule not in _ids(quiet, index, mode)


@pytest.mark.parametrize(
    ("code", "fires"),
    [
        ("design.rootComponent.bRepBodies.item(0).deleteMe()", True),
        ("bodies = [design.rootComponent.bRepBodies.item(i) for i in range(2)]\n"
         "for b in bodies:\n    b.deleteMe()", True),
        ("x = something()\nx.deleteMe()", True),
        ("design.appearances.item(0).deleteMe()", False),
        ("named = [design.appearances.item(i) for i in range(design.appearances.count)]\n"
         "for a in named:\n    a.deleteMe()", False),
        ("for a in (design.appearances.item(i) for i in range(2)):\n    a.deleteMe()",
         False),
    ],
)  # fmt: skip
def test_deleting_is_flagged_on_design_objects_and_unknowns_only(
    code: str, fires: bool, index: ApiIndex
) -> None:
    # Live 2026-12-01: deleting unused appearances after colouring faces was
    # warned as deleting selected geometry.
    assert ("delete_selected_geometry" in _ids(code, index, "write")) is fires


def test_comprehension_targets_stay_in_the_comprehension(index: ApiIndex) -> None:
    code = (
        "a = something()\n"
        "named = [a for a in [design.appearances.item(0)]]\n"
        "a.deleteMe()\n"
    )
    assert "delete_selected_geometry" in _ids(code, index, "write")


def test_hazard_messages_name_the_safe_way_and_the_registry_row(
    index: ApiIndex,
) -> None:
    report = preflight.check("ui.terminateActiveCommand()", index=index)
    [finding] = [f for f in report.findings if f.id == "terminate_active_command"]
    assert finding.row == "3" and "Safe way:" in finding.suggestion
    assert "[registry 3]" in finding.text() and finding.line == 1
    for hazard in HAZARDS.values():
        assert hazard.safe and hazard.source and hazard.row
    forum = [h for h in HAZARDS.values() if "forum" in h.source.lower()]
    assert forum and all(h.severity == "warn" for h in forum)


def test_unknown_classes_and_members_are_blocked_with_suggestions(
    index: ApiIndex,
) -> None:
    report = preflight.check(
        "m = adsk.cam.CAMManagr.get()\n"
        "lib = adsk.cam.CAMManager.get().libraryManager.toolLibrarys\n"
        "x = kit.wiat(f)\n",
        index=index,
        helpers=frozenset(index.helpers),
    )
    by_line = {f.line: f for f in report.findings}
    assert by_line[1].id == "unknown_api_name" and by_line[1].severity == "block"
    assert "adsk.cam.CAMManager" in by_line[1].suggestion
    assert by_line[2].id == "unknown_api_member"
    assert ".toolLibraries" in by_line[2].suggestion
    assert by_line[3].id == "unknown_kit_helper" and "kit.wait" in by_line[3].suggestion


def test_members_of_subclasses_and_python_objects_are_not_flagged(
    index: ApiIndex,
) -> None:
    code = (
        "import json\n"
        "base = adsk.cam.OperationBase.cast(x)\n"
        "s = base.strategy\n"
        "for op in cam.allOperations:\n"
        "    names = [op.name, op.anything_python.upper()]\n"
        "result = json.dumps({'n': doc.name}).strip()\n"
    )
    report = preflight.check(code, index=index)
    assert [f.id for f in report.blocked] == []
    assert [f.id for f in report.warnings] == ["unknown_member_somewhere"]


def test_read_only_properties_and_syntax_errors_block(index: ApiIndex) -> None:
    report = preflight.check(
        "cam.setups.item(0).operationId = 3", mode="write", index=index
    )
    assert [f.id for f in report.blocked] == ["read_only_property"]
    broken = preflight.check("x = (\n", index=index)
    assert broken.blocked[0].id == "syntax_error" and broken.blocked[0].line == 1


def test_without_definitions_only_hazards_are_checked() -> None:
    report = preflight.check("adsk.cam.Nope.get()\nui.terminateActiveCommand()")
    assert [f.id for f in report.findings] == ["terminate_active_command"]
    assert report.build is None


def test_the_blocked_error_says_how_to_override(index: ApiIndex) -> None:
    report = preflight.check("ui.terminateActiveCommand()", index=index)
    error = preflight.blocked_error(report)
    assert error.code == "preflight_blocked"
    assert "preflight='warn'" in error.message and "preflight='off'" in error.message


installed = apidefs.installed_defs()


@pytest.mark.skipif(not installed, reason="Fusion is not installed here")
def test_the_installed_build_catches_a_hallucinated_member() -> None:
    real = apidefs.load(DefsSource(installed[0], "installed", "installed"))
    good = (
        "mgr = adsk.cam.CAMManager.get()\n"
        "libs = mgr.libraryManager.toolLibraries\n"
        "for s in cam.setups:\n"
        "    for op in s.allOperations:\n"
        "        o = adsk.cam.Operation.cast(op)\n"
        "        names = (o.name, o.strategy, o.hasToolpath)\n"
        "fut = cam.generateToolpath(cam.setups.item(0))\n"
        "done = fut.isGenerationCompleted\n"
        "programs = cam.ncPrograms.createInput()\n"
    )
    assert preflight.check(good, mode="write", index=real).blocked == ()
    bad = preflight.check("n = cam.setups.item(0).toolpathCount", index=real)
    assert [f.id for f in bad.blocked] == ["unknown_api_member"]
