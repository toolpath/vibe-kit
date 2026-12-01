"""The one module a script run inside Fusion imports: load a CAM export into the open document
(`load`; a new one where the open document does not hold the one part, or with `import_new`), start
generation, read each operation's status, and post each operation's motion. Each step writes its
result as JSON (UTF-8) to the path it is given and returns it, so a step can be rerun alone and a
timed-out call loses nothing.

    spec = importlib.util.spec_from_file_location("loader", "<repo>/loader.py")
    loader = importlib.util.module_from_spec(spec); spec.loader.exec_module(loader)
    loader.load("<run>/cam-export.zip", "cron run-11", "<run>/fusion/import.json")
    loader.start_generation()
    loader.status("<run>/fusion/status.json")             # once per call: never poll in a loop
    loader.post_motion("<run>/fusion/nc", "<run>/fusion/post.json")
    loader.fix_warnings("<run>/fusion/fixes.json")        # then settle_fixes; `fusion_run.py check` runs both
    loader.color_features("<part dir>", "<run>", "<run>/fusion/colors.json")   # loader.clear_colors() undoes it

`verify.report` reads them from those paths.
"""

import glob
import importlib
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
# This repo's importer, not a copy an add-in or an earlier load left in the session.
for _name in [n for n in sys.modules if n.split(".")[0] in ("tp_import", "engine")]:
    del sys.modules[_name]
importlib.invalidate_caches()

# Fusion's bundled FANUC post, below the application's `Contents` (macOS) or install folder.
POST_IN_APP = ("Libraries", "Applications", "CAM360", "Data", "Posts", "fanuc.cps")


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


FEATURE_APPEARANCE = "Toolpath feature: "
# A colour per feature type, in the order the types sort.
FEATURE_COLORS = [
    ("blue", (31, 119, 180)), ("orange", (255, 127, 14)), ("green", (44, 160, 44)), ("red", (214, 39, 40)),
    ("purple", (148, 103, 189)), ("brown", (140, 86, 75)), ("pink", (227, 119, 194)), ("olive", (188, 189, 34)),
    ("cyan", (23, 190, 207)), ("navy", (0, 32, 128)), ("yellow", (255, 221, 0)), ("lime", (150, 230, 60)),
    ("maroon", (128, 0, 32)), ("teal", (0, 128, 128)), ("magenta", (230, 0, 230)), ("tan", (210, 180, 140)),
    ("light blue", (150, 200, 255)), ("dark green", (0, 90, 40)),
]
# How far, in mm, a point of a face may lie from the mesh of the region it is on.
ON_REGION_MM = 0.5


def color_features(part_dir: str, run_dir: str, result_path: str, by: str = "feature") -> dict:
    """Each face of the open part coloured by how the run machines it, through the region the face
    lies on (`engine/region_mesh.py`; needs the part's mesh.stl). `by` "feature" gives every
    machined feature its own colour, so two pockets can be told apart; "type" gives every feature
    of one type the same. Faces the run leaves uncut, and faces off the mesh, keep their own
    appearance. The legend is in the result: per colour its name, type, faces and, by feature, the
    tag, direction, setup and regions a plan spec names it by. `clear_colors` undoes it."""
    import adsk.core

    from engine import region_mesh
    from tp_import import fusion

    if by not in ("feature", "type"):
        raise ValueError("by is 'feature' or 'type'")
    part = open_part()
    if part is None:
        raise RuntimeError("the active document does not hold exactly one part")
    with open(os.path.join(part_dir, "part.json"), encoding="utf-8") as f:
        report = json.load(f)
    with open(os.path.join(run_dir, "machining-time.json"), encoding="utf-8") as f:
        machined = region_mesh.machined_by(report, json.load(f))
    locator = region_mesh.Locator(report, region_mesh.read_stl(os.path.join(part_dir, "mesh.stl")))
    design = fusion.part_design(part)
    names = region_mesh.feature_names(machined)
    legend = {}
    if by == "type":
        for i, kind in enumerate(sorted({f["type"] for f in machined.values()})):
            name, rgb = FEATURE_COLORS[i % len(FEATURE_COLORS)]
            legend[kind] = {"name": kind, "type": kind, "color": name, "rgb": rgb, "faces": 0}
    else:
        features = {f["tag"]: f for _, f in sorted(machined.items())}
        for (key, f), rgb in zip(features.items(), region_mesh.distinct_colors(len(features))):
            legend[key] = {"name": names[key], "type": f["type"], "color": "#%02x%02x%02x" % rgb, "rgb": rgb, "faces": 0,
                           "tag": key, "direction": f["direction"], "setup": f["setup"], "regions": f["regions"]}
    clear_colors()
    uncut = off_mesh = 0
    made = {}
    for body in fusion.part_bodies(part):
        for face in body.faces:
            p = face.pointOnFace
            region, distance = locator.nearest((p.x * 10, p.y * 10, p.z * 10))
            if region is None or distance > ON_REGION_MM:
                off_mesh += 1
            elif region not in machined:
                uncut += 1
            else:
                key = machined[region]["type" if by == "type" else "tag"]
                if key not in made:
                    made[key] = feature_appearance(design, legend[key]["name"], legend[key]["rgb"])
                face.appearance = made[key]
                legend[key]["faces"] += 1
    counts = {}
    for entry in legend.values():
        counts[entry["type"]] = counts.get(entry["type"], 0) + 1
    return write(result_path, {
        "document": adsk.core.Application.get().activeDocument.name,
        "by": by,
        "colors": len(made),
        "features_by_type": counts,
        "legend": [{k: v for k, v in entry.items() if k != "rgb"} for entry in legend.values() if entry["faces"]],
        "uncut_faces": uncut,
        "faces_off_the_mesh": off_mesh,
    })


def clear_colors() -> int:
    """Takes `color_features`' colours off the open part's faces, and its appearances out of the
    design; how many faces it cleared."""
    from tp_import import fusion

    part = open_part()
    if part is None:
        return 0
    cleared = 0
    for body in fusion.part_bodies(part):
        for face in body.faces:
            if face.appearance is not None and face.appearance.name.startswith(FEATURE_APPEARANCE):
                face.appearance = None
                cleared += 1
    appearances = fusion.part_design(part).appearances
    for appearance in [appearances.item(i) for i in range(appearances.count)]:
        if appearance.name.startswith(FEATURE_APPEARANCE) and not appearance.isUsed:
            appearance.deleteMe()
    return cleared


def feature_appearance(design, kind: str, rgb: tuple):
    """The design's appearance named for `kind` (a feature or a feature type), made from a library
    paint on first use."""
    import adsk.core

    name = FEATURE_APPEARANCE + kind
    appearance = design.appearances.itemByName(name)
    if appearance is None:
        libraries = adsk.core.Application.get().materialLibraries
        base = None
        for i in range(libraries.count):
            try:  # itemByName raises, not returns None, in a library without the name
                base = libraries.item(i).appearances.itemByName("Paint - Enamel Glossy (Yellow)")
            except RuntimeError:
                continue
            if base is not None:
                break
        if base is None:
            raise RuntimeError("no appearance library holds the paint the colours are made from")
        appearance = design.appearances.addByCopy(base, name)
    color = adsk.core.ColorProperty.cast(appearance.appearanceProperties.itemByName("Color"))
    color.value = adsk.core.Color.create(*rgb, 255)
    return appearance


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

    return write(result_path, {"document": adsk.core.Application.get().activeDocument.name, "operations": rows()})


def rows() -> list:
    """One row per operation, in `operations()` order."""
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
    return rows


def expect_document(name: str | None) -> str:
    """The active document's name, which must be `name` (its version suffix aside) where one is
    given: the person may have switched documents since the load."""
    import re

    import adsk.core

    active = adsk.core.Application.get().activeDocument.name
    if name and re.sub(r" v\d+$", "", active) != re.sub(r" v\d+$", "", name):
        raise RuntimeError(f"the active document is {active!r}, not {name!r}")
    return active


def regenerate_stale() -> list:
    """Start generating every operation whose toolpath is out of date, without waiting: those just
    edited, and those that rest on them."""
    from tp_import import fusion

    stale = [op for op in operations()
             if not op.isProtected and not op.isSuppressed and op.strategy != "manual" and not op.isToolpathValid]
    if stale:
        cam().generateToolpath(fusion.collection(stale))
    return [op.name for op in stale]


def fix_warnings(result_path: str, document: str | None = None) -> dict:
    """Set the known fix on each operation Fusion flags (`tp_import/fixes.py`), note what every
    changed parameter was, and start regenerating, without waiting. Only parameters of operations
    that exist are set. `settle_fixes` judges the result once generation is over."""
    from tp_import import fixes

    active = expect_document(document)
    state = rows()
    if any(r["isGenerating"] for r in state):
        raise RuntimeError("operations are still generating: wait, then call again")
    changed = []
    for op, row in zip(operations(), state):
        if op.isProtected or not fixes.flagged(row):
            continue
        was = {}
        for name, value in fixes.fixes_for(row).items():
            parameter = op.parameters.itemByName(name)
            if parameter is not None and parameter.expression != value:
                was[name] = parameter.expression
                parameter.expression = value
        if was:
            changed.append({"key": fixes.key(row), "before": row, "was": was})
    return write(result_path, {"document": active, "changed": changed, "regenerating": regenerate_stale()})


def settle_fixes(result_path: str, document: str | None = None) -> dict:
    """After `fix_warnings` and its regeneration: keep each fix that helped, put back the old
    values of each that did not, and regenerate those. Adds `kept` and `reverted` to the result."""
    from tp_import import fixes

    expect_document(document)
    with open(result_path, encoding="utf-8") as f:
        result = json.load(f)
    state = rows()
    if any(r["isGenerating"] for r in state):
        raise RuntimeError("operations are still generating: wait, then call again")
    now = {fixes.key(row): (op, row) for op, row in zip(operations(), state)}
    kept, reverted = [], []
    for change in result["changed"]:
        op, row = now.get(change["key"], (None, None))
        if op is None:
            continue
        if fixes.helped(change["before"], row):
            kept.append(change["key"])
            continue
        for name, value in change["was"].items():
            op.parameters.itemByName(name).expression = value
        reverted.append(change["key"])
    return write(result_path, {**result, "kept": kept, "reverted": reverted,
                               "regenerating": regenerate_stale() if reverted else []})


def tool_description(op) -> str | None:
    tool = getattr(op, "tool", None)
    if tool is None:
        return None
    text = getattr(tool, "description", None)
    if text is None:
        param = tool.parameters.itemByName("tool_description")
        text = param.value.value if param is not None else None
    return text


def find_post() -> str:
    """Fusion's bundled `fanuc.cps`: beside the running application, else the newest of the macOS
    installs, else the Windows cache `devtools/compare.py` posts from."""
    import adsk.core

    # `adsk` itself is a namespace package with no file; `adsk.core` has one.
    d = os.path.dirname(os.path.abspath(adsk.core.__file__))
    while d != os.path.dirname(d):
        for tail in (POST_IN_APP, POST_IN_APP[1:]):
            path = os.path.join(d, *tail)
            if os.path.isfile(path):
                return path
        d = os.path.dirname(d)
    pattern = os.path.expanduser(
        "~/Library/Application Support/Autodesk/webdeploy/production/*/Autodesk Fusion.app/Contents"
    )
    found = sorted(glob.glob(os.path.join(pattern, *POST_IN_APP)), key=os.path.getmtime)
    if found:
        return found[-1]
    windows = os.path.join(
        os.environ.get("LOCALAPPDATA", ""), "Autodesk", "Autodesk Fusion 360", "CAM", "cache", "posts", "fanuc.cps"
    )
    if os.path.isfile(windows):
        return windows
    raise FileNotFoundError("Fusion's fanuc.cps was not found")


def post_motion(out_dir: str, result_path: str) -> dict:
    """Post each operation with a valid toolpath to its own file in `out_dir` through Fusion's FANUC
    post, as `devtools/compare.py` does; one that fails to post costs only its own file."""
    import adsk.cam

    c = cam()
    try:
        # On Windows, querying the library caches the post where the cache path finds it.
        lib = adsk.cam.CAMManager.get().libraryManager.postLibrary
        q = lib.createQuery(adsk.cam.LibraryLocations.Fusion360LibraryLocation)
        q.vendor = "Fanuc"
        q.capability = adsk.cam.PostCapabilities.Milling
        q.execute()
    except Exception:
        pass
    post = find_post()
    os.makedirs(out_dir, exist_ok=True)
    rows = []
    for index, op in enumerate(operations()):
        row = {"setup": op.parentSetup.name, "name": op.name, "strategy": op.strategy, "file": None}
        rows.append(row)
        if not (op.hasToolpath and op.isToolpathValid):
            continue
        name = str(1000 + index)
        try:
            inp = adsk.cam.PostProcessInput.create(name, post, out_dir, adsk.cam.PostOutputUnitOptions.MillimetersOutput)
            inp.isOpenInEditor = False
            c.postProcess(op, inp)
            if os.path.isfile(os.path.join(out_dir, name + ".nc")):
                row["file"] = name + ".nc"
            else:
                row["error"] = "the post wrote no file"
        except Exception as e:
            row["error"] = str(e)
    return write(result_path, {"post": post, "out_dir": out_dir, "operations": rows})
