"""The one module a script run inside Fusion imports: load a CAM export into the open document
(`load`; a new one where the open document does not hold the one part, or with `import_new`), start
generation and read each operation's status. Each step writes its
result as JSON (UTF-8) to the path it is given and returns it, so a step can be rerun alone and a
timed-out call loses nothing.

    spec = importlib.util.spec_from_file_location("loader", "<repo>/loader.py")
    loader = importlib.util.module_from_spec(spec); spec.loader.exec_module(loader)
    loader.load("<run>/cam-export.zip", "cron run-11", "<run>/fusion/import.json")
    loader.start_generation()
    loader.status("<run>/fusion/status.json")             # once per call: never poll in a loop

Posting motion and colouring faces by feature moved to the kit (`camkit.fusion.post_operations`,
`colour_features.py`).
"""

import importlib
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
# This repo's importer, not a copy an add-in or an earlier load left in the session.
for _name in [n for n in sys.modules if n == "tp_import" or n.startswith("tp_import.")]:
    del sys.modules[_name]
importlib.invalidate_caches()


def write(path: str, result: dict) -> dict:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=1, ensure_ascii=False)
    return result


def cam():
    """The active document's CAM product."""
    import adsk.cam
    import adsk.core

    doc = adsk.core.Application.get().activeDocument
    return adsk.cam.CAM.cast(doc.products.itemByProductType("CAMProductType"))


def operations() -> list:
    c = cam()
    return [c.allOperations.item(i) for i in range(c.allOperations.count)]


def import_new(export_zip: str, name: str, result_path: str, holds: list | None = None) -> dict:
    """A new document named `name` holding the export, its operations made but not generated,
    its setups held as `holds` says (`fusion.populate`); the importer's own summary with it."""
    import adsk.core

    from tp_import import fusion

    started = time.perf_counter()
    summary = fusion.materialize(export_zip, generate=False, name=name, holds=holds)
    return write(result_path, {
        "document": adsk.core.Application.get().activeDocument.name,
        "seconds": round(time.perf_counter() - started, 1),
        "holds": holds,
        "summary": summary,
    })


def load(export_zip: str, name: str, result_path: str, holds: list | None = None) -> dict:
    """The export in the document the person is working in: the active document when it holds
    one part (`open_part`), its setups from earlier loads replaced and the person's own setups
    left alone; otherwise a new document named `name` (`import_new`). The part must stand where
    the export's does, as it does when the export was planned from this document's own STEP."""
    import adsk.core

    from tp_import import fusion, plan

    part = open_part()
    if part is None:
        return import_new(export_zip, name, result_path, holds)
    started = time.perf_counter()
    summary = fusion.populate(part, plan.Plan(export_zip), generate=False, delete_made=True, holds=holds)
    return write(result_path, {
        "document": adsk.core.Application.get().activeDocument.name,
        "reused": True,
        "seconds": round(time.perf_counter() - started, 1),
        "holds": holds,
        "summary": summary,
    })


def open_part():
    """The one part in the active document, a root body or a root occurrence that is not an
    import's helper; None where there is no design, no part, or more than one to choose from."""
    import adsk.core
    import adsk.fusion

    from tp_import import fusion

    doc = adsk.core.Application.get().activeDocument
    design = adsk.fusion.Design.cast(doc.products.itemByProductType("DesignProductType")) if doc else None
    if design is None:
        return None
    root = design.rootComponent
    helpers = (fusion.GEOMETRY_PREFIX, fusion.FACES_PREFIX)
    parts = [b for b in root.bRepBodies if b.isSolid]
    parts += [o for o in root.occurrences if not o.component.name.startswith(helpers) and fusion.part_bodies(o)]
    if len(parts) != 1:
        return None
    if fusion.is_part_design(design):
        design.designIntent = adsk.fusion.DesignIntentTypes.HybridDesignIntentType
    return parts[0]


def start_generation() -> dict:
    """Start generating the active document's operations, at once, without waiting. As the importer
    does (`fusion.populate`): Fusion refuses to generate a collection holding a protected operation,
    and a suppressed one has nothing to generate; its notes (manual) are left out too."""
    from tp_import import fusion

    ops = [op for op in operations() if not op.isProtected and not op.isSuppressed and op.strategy != "manual"]
    if ops:
        cam().generateToolpath(fusion.collection(ops))
    return {"generating": [op.name for op in ops]}


def status(result_path: str) -> dict:
    """Each operation's state, read once."""
    import adsk.core

    rows = []
    for op in operations():
        row = {
            "setup": op.parentSetup.name,
            "name": op.name,
            "strategy": op.strategy,
            "tool": tool_description(op),
            "operationState": getattr(op, "operationState", None),
        }
        for key in ("isGenerating", "hasToolpath", "isToolpathValid", "hasWarning", "hasError", "isSuppressed"):
            row[key] = getattr(op, key, None)
        # The message text, where this Fusion's API states it.
        for key in ("error", "warning", "errorMessage", "warningMessage"):
            text = getattr(op, key, None)
            if isinstance(text, str) and text:
                row[key] = text
        rows.append(row)
    return write(result_path, {"document": adsk.core.Application.get().activeDocument.name, "operations": rows})


def tool_description(op) -> str | None:
    tool = getattr(op, "tool", None)
    if tool is None:
        return None
    text = getattr(tool, "description", None)
    if text is None:
        param = tool.parameters.itemByName("tool_description")
        text = param.value.value if param is not None else None
    return text
