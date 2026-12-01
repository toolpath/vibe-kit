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
    loader.show_overlay(True)                             # the regions a load made, hidden; False hides them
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
        "overlay": overlay_for(export_zip),
    })


def load(export_zip: str, name: str, result_path: str, holds: list | None = None) -> dict:
    """The export in the document the person is working in: the active document when it holds
    one part (`open_part`), its setups from earlier loads replaced and the person's own setups
    left alone; otherwise a new document named `name` (`import_new`). The part must stand where
    the export's does, as it does when the export was planned from this document's own STEP.
    Either way the run's region overlay is made with it, hidden (`overlay_for`, `show_overlay`)."""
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
        "overlay": overlay_for(export_zip),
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
    helpers = (fusion.GEOMETRY_PREFIX, fusion.FACES_PREFIX, REGION_OVERLAY)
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
# The component `region_overlay` makes, how far off the surface its bodies stand so that a click
# lands on one, not on the part's face under it, and the colour of a region the run leaves uncut.
REGION_OVERLAY = "Toolpath regions"
DESIGN_WORKSPACE = "FusionSolidEnvironment"
OVERLAY_LIFT_MM = 0.05
OVERLAY_UNCUT = (150, 150, 150)
# How far, in mm, a point of a face may lie from the mesh of the region it is on.
ON_REGION_MM = 0.5


COLOR_BY = ("feature", "type", "direction")


def reading(part_dir: str, run_dir: str) -> tuple:
    """A run as colours need it: the part report, and the feature that machines each region
    (`region_mesh.machined_by`). Read from the run's plan.json, so a run planned without toolpaths
    colours the same as one with them."""
    from engine import region_mesh

    with open(os.path.join(part_dir, "part.json"), encoding="utf-8") as f:
        report = json.load(f)
    with open(os.path.join(run_dir, "plan.json"), encoding="utf-8") as f:
        return report, region_mesh.machined_by(report, json.load(f))


def legend_for(machined: dict, by: str) -> tuple:
    """How a run's features are coloured `by` "feature" (each its own colour), "type" (one per
    feature type) or "direction" (one per setup, which is one direction): the key of a feature's
    colour, and the legend by key, each entry with its `name`, `color` and `rgb`."""
    from engine import region_mesh

    if by not in COLOR_BY:
        raise ValueError(f"by is one of {COLOR_BY}")
    names = region_mesh.feature_names(machined)
    features = {f["tag"]: f for _, f in sorted(machined.items())}
    legend = {}
    if by == "feature":
        for (key, f), rgb in zip(features.items(), region_mesh.distinct_colors(len(features))):
            legend[key] = {"name": names[key], "type": f["type"], "color": "#%02x%02x%02x" % rgb, "rgb": rgb,
                           "tag": key, "direction": f["direction"], "setup": f["setup"], "regions": f["regions"]}
        return (lambda f: f["tag"]), legend
    if by == "type":
        groups = {f["type"]: {"type": f["type"]} for f in features.values()}
    else:
        groups = {f["setup"]: {"setup": f["setup"], "direction": f["setupDirection"]} for f in features.values()}
    for i, key in enumerate(sorted(groups)):
        color, rgb = FEATURE_COLORS[i % len(FEATURE_COLORS)]
        name = key if by == "type" else f"setup {key + 1} {region_mesh.direction_name(groups[key]['direction'])}"
        legend[key] = {"name": name, **groups[key], "color": color, "rgb": rgb,
                       "features": sum(1 for f in features.values() if f["type" if by == "type" else "setup"] == key)}
    return (lambda f: f["type" if by == "type" else "setup"]), legend


def color_features(part_dir: str, run_dir: str, result_path: str, by: str = "feature") -> dict:
    """Each face of the open part coloured by how the run machines it, through the region the face
    lies on (`engine/region_mesh.py`; needs the part's mesh.stl). `by` "feature" gives every
    machined feature its own colour, so two pockets can be told apart; "type" gives every feature
    of one type the same; "direction" colours by the setup, and so the direction, each is cut
    from. The run needs only its plan: toolpaths need not have been calculated. Faces the run
    leaves uncut, and faces off the mesh, keep their own appearance. The legend is in the result,
    and by feature it carries the tag, direction, setup and regions a plan spec names each by.
    `clear_colors` undoes it."""
    import adsk.core

    from engine import region_mesh
    from tp_import import fusion

    part = open_part()
    if part is None:
        raise RuntimeError("the active document does not hold exactly one part")
    report, machined = reading(part_dir, run_dir)
    key_of, legend = legend_for(machined, by)
    locator = region_mesh.Locator(report, region_mesh.read_stl(os.path.join(part_dir, "mesh.stl")))
    design = fusion.part_design(part)
    clear_colors()
    faces = {key: 0 for key in legend}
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
                key = key_of(machined[region])
                if key not in made:
                    made[key] = feature_appearance(design, legend[key]["name"], legend[key]["rgb"])
                face.appearance = made[key]
                faces[key] += 1
    design_workspace()
    counts = {}
    for f in {f["tag"]: f for f in machined.values()}.values():
        counts[f["type"]] = counts.get(f["type"], 0) + 1
    return write(result_path, {
        "document": adsk.core.Application.get().activeDocument.name,
        "by": by,
        "colors": len(made),
        "features_by_type": counts,
        "legend": [{**{k: v for k, v in entry.items() if k != "rgb"}, "faces": faces[key]}
                   for key, entry in legend.items() if faces[key]],
        "uncut_faces": uncut,
        "faces_off_the_mesh": off_mesh,
    })


def overlay_for(export_zip: str) -> dict:
    """The hidden region overlay of the run an export belongs to, made as part of a load where the
    part's folder holds what it needs (`<part>/run-N/cam-export.zip`, with part.json and mesh.stl
    in `<part>`); else why there is none. A load never fails for want of it."""
    run_dir = os.path.dirname(os.path.abspath(export_zip))
    part_dir = os.path.dirname(run_dir)
    needed = [os.path.join(part_dir, "part.json"), os.path.join(part_dir, "mesh.stl"),
              os.path.join(run_dir, "plan.json")]
    missing = [os.path.basename(p) for p in needed if not os.path.exists(p)]
    if missing:
        return {"made": False, "why": "missing " + ", ".join(missing)}
    try:
        made = region_overlay(part_dir, os.path.join(run_dir, "fusion", "overlay.json"), run_dir, visible=False)
    except Exception as e:
        return {"made": False, "why": f"{type(e).__name__}: {e}"}
    return {"made": True, "visible": False, "regions": made["regions"], "uncut_regions": made["uncut_regions"]}


def design_workspace() -> None:
    """Brings up the Design workspace, where a plan is looked at: a click there picks one face or
    one body of the overlay. In Manufacture a click takes a whole component, the overlay entire."""
    import adsk.core

    ui = adsk.core.Application.get().userInterface
    if ui.activeWorkspace.id != DESIGN_WORKSPACE:
        ui.workspaces.itemById(DESIGN_WORKSPACE).activate()


def show_overlay(visible: bool = True) -> bool:
    """Shows or hides the region overlay a load made; whether the document has one. Showing it
    brings up the Design workspace (`design_workspace`)."""
    from tp_import import fusion

    if visible:
        design_workspace()

    part = open_part()
    found = [] if part is None else [
        o for o in fusion.part_design(part).rootComponent.occurrences if o.component.name.startswith(REGION_OVERLAY)]
    for occurrence in found:
        occurrence.isLightBulbOn = visible
    return bool(found)


def region_overlay(part_dir: str, result_path: str, run_dir: str | None = None, visible: bool = True,
                   by: str = "feature", unit: str = "region") -> dict:
    """Toolpath's reading of the part as things a person can see and pick: mesh bodies in a helper
    component beside the part, built from the analysis mesh (needs the part's mesh.stl) and
    standing a hair off the surface so that a click lands on one. `unit` is what one body is, as
    the quoting planner's selection: "region" (each region), "face" (the regions split from one
    face of the part, together) or "feature" (the regions one feature machines; needs `run_dir`).
    A body's name says what it is and which regions it holds, and the result lists every body's
    regions. With `run_dir` bodies are coloured `by` feature, type or setup direction as
    `color_features` colours faces: a body whose regions differ takes the colour most of its area
    has, and grey where the run leaves it uncut. With no run every body has a colour of its own.
    The run needs only its plan. The part is not touched. Shown, it brings up the Design
    workspace, where a click picks one body. `show_overlay` shows and hides it,
    `clear_overlay` removes it, and making it again replaces it."""
    import adsk.core
    import adsk.fusion

    from engine import region_mesh
    from tp_import import fusion

    part = open_part()
    if part is None:
        raise RuntimeError("the active document does not hold exactly one part")
    if unit == "feature" and not run_dir:
        raise ValueError("unit 'feature' needs a run: the features are the ones its plan machines")
    if run_dir:
        report, machined = reading(part_dir, run_dir)
        key_of, legend = legend_for(machined, by)
    else:
        with open(os.path.join(part_dir, "part.json"), encoding="utf-8") as f:
            report = json.load(f)
        machined, key_of, legend = {}, None, {}
    groups = region_mesh.overlay_groups(report, machined, unit)
    triangles = region_mesh.region_triangles(report, region_mesh.read_stl(os.path.join(part_dir, "mesh.stl")))
    areas = {r["idx"]: r.get("area") or 0 for r in report.get("regions") or []}
    design = fusion.part_design(part)
    clear_overlay()
    plain = region_mesh.distinct_colors(len(groups))

    def look(i: int, group: dict) -> tuple:
        """The appearance of a body: its name and colour."""
        if not run_dir:
            return group["name"], plain[i]
        weight: dict = {}
        for idx in group["regions"]:
            key = key_of(machined[idx]) if idx in machined else None
            weight[key] = weight.get(key, 0) + areas[idx]
        key = max(weight, key=weight.get)
        return ("uncut", OVERLAY_UNCUT) if key is None else (legend[key]["name"], legend[key]["rgb"])

    occurrence = design.rootComponent.occurrences.addNewComponent(adsk.core.Matrix3D.create())
    component = occurrence.component
    component.name = REGION_OVERLAY
    parametric = design.designType == adsk.fusion.DesignTypes.ParametricDesignType
    feature = component.features.baseFeatures.add() if parametric else None
    if feature:
        feature.startEdit()
    made = {}
    try:
        for i, group in enumerate(groups):
            coordinates, normals = region_mesh.lifted(
                [t for idx in group["regions"] for t in triangles[idx]], OVERLAY_LIFT_MM)
            count = len(coordinates) // 3
            if not count:
                continue
            body = component.meshBodies.addByTriangleMeshData(
                [c / 10 for c in coordinates], list(range(count)), normals, list(range(count)))
            body.name = group["name"]
            # Fusion paints a mesh by its face groups and draws every triangle's edges unless told
            # not to: the body would show neither its appearance nor a smooth surface.
            body.displayOverrides.isSuppressFaceGroupColors = True
            body.displayOverrides.isSuppressTriangleEdges = True
            name, rgb = look(i, group)
            if name not in made:
                made[name] = feature_appearance(design, "overlay " + name, rgb)
            body.appearance = made[name]
    finally:
        if feature:
            feature.finishEdit()
    occurrence.isLightBulbOn = visible
    if visible:
        design_workspace()
    return write(result_path, {
        "document": adsk.core.Application.get().activeDocument.name,
        "component": REGION_OVERLAY,
        "visible": visible,
        "unit": unit,
        "by": by if run_dir else unit,
        "bodies_made": len(groups),
        "regions": sum(len(g["regions"]) for g in groups),
        "uncut_regions": sum(1 for g in groups for idx in g["regions"] if run_dir and idx not in machined),
        "legend": [{k: v for k, v in entry.items() if k not in ("rgb", "regions")} for entry in legend.values()]
        if by != "feature" else [],
        "bodies": [{"body": g["name"], "regions": g["regions"], **({"tags": g["tags"]} if g["tags"] else {})}
                   for g in groups],
    })


def clear_overlay() -> bool:
    """Removes `region_overlay`'s component and its appearances; whether there was one."""
    from tp_import import fusion

    part = open_part()
    if part is None:
        return False
    design = fusion.part_design(part)
    found = [o for o in design.rootComponent.occurrences if o.component.name.startswith(REGION_OVERLAY)]
    for occurrence in found:
        occurrence.deleteMe()
    prune_appearances(design)
    return bool(found)


def prune_appearances(design) -> None:
    """Takes out of the design the appearances this module made that nothing uses any more."""
    appearances = design.appearances
    for appearance in [appearances.item(i) for i in range(appearances.count)]:
        if appearance.name.startswith(FEATURE_APPEARANCE) and not appearance.isUsed:
            appearance.deleteMe()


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
    prune_appearances(fusion.part_design(part))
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
