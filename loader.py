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
    loader.look("<out>/look.json")                        # the open document, read only
    loader.export_step("<out>/part.step", "<out>/export.json", part="Bracket:1/Body1")   # world coordinates
    loader.read_library("Brother Alu", "<out>/library.json", "<out>/read-library.json")

`verify.report` reads them from those paths. A step that changes Fusion checks that the active
document is the same one when it ends (`keeps_document`); only `import_new` makes another one active,
a new one. `look`, `export_step` and `read_library` write a refusal as `{"error": ...}` and do not raise.
"""

import functools
import glob
import importlib
import inspect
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


def result_path_of(fn, args, kwargs):
    """The `result_path` a call of `fn` was given, or None."""
    return inspect.signature(fn).bind(*args, **kwargs).arguments.get("result_path")


def active_document_name():
    import adsk.core

    doc = adsk.core.Application.get().activeDocument
    return doc.name if doc else None


def keeps_document(fn):
    """`fn`, a step that changes Fusion, checked to end in the document it started in: where the
    active document changed, its result carries `documentChanged` and an `error`, and is written
    again to its `result_path`; a step whose result is no dict raises a `Refusal` with that error
    and `documentChanged` instead. A result naming a `newDocument` made one on purpose (`import_new`)."""

    @functools.wraps(fn)
    def checked(*args, **kwargs):
        from tp_import import assembly

        before = active_document_name()
        result = fn(*args, **kwargs)
        if isinstance(result, dict) and result.get("newDocument"):
            return result
        changed = assembly.document_change(before, active_document_name())
        if changed is None:
            return result
        if not isinstance(result, dict):
            raise Refusal(changed["error"], documentChanged=changed["documentChanged"])
        if result.get("error"):
            changed["error"] += " The step also said: " + result["error"]
        result = {**result, **changed}
        path = result_path_of(fn, args, kwargs)
        return write(path, result) if path else result

    return checked


def refusing(fn):
    """`fn`, a step for a command line, that writes `{"error": ...}` to its `result_path` and
    returns it in place of raising: a refusal (ValueError) in its own words, anything else with
    its kind."""

    @functools.wraps(fn)
    def written(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            error = {"error": str(e) if isinstance(e, ValueError) else f"{type(e).__name__}: {e}"}
            error.update(getattr(e, "details", {}))
            return write(result_path_of(fn, args, kwargs), error)

    return written


class Refusal(ValueError):
    """A refusal with more to say than its sentence: `details` go into the result beside it."""

    def __init__(self, message, **details):
        super().__init__(message)
        self.details = details


def cam():
    """The active document's CAM product."""
    import adsk.cam
    import adsk.core

    doc = adsk.core.Application.get().activeDocument
    return adsk.cam.CAM.cast(doc.products.itemByProductType("CAMProductType"))


def operations() -> list:
    c = cam()
    return [c.allOperations.item(i) for i in range(c.allOperations.count)]


def library_tools_for(export_zip: str, library: str | None) -> tuple:
    """`fusion.populate`'s `library_tools` for an export and a library file `read_library` wrote,
    matched by GUID against the run's plan.json beside the export, and what came of it; `(None,
    None)` without a library."""
    from tp_import import library as tool_library

    if not library:
        return None, None
    plan_json = os.path.join(os.path.dirname(os.path.abspath(export_zip)), "plan.json")
    if not os.path.isfile(plan_json):
        raise ValueError(f"a library needs the run's plan.json beside the export, to match tools by GUID: {plan_json}")
    with open(plan_json, encoding="utf-8") as f:
        plan_tools = json.load(f).get("tools") or {}
    with open(library, encoding="utf-8") as f:
        return tool_library.library_tools(plan_tools, json.load(f))


def library_report(export_zip: str, tools: dict | None, matched: dict | None) -> dict:
    """The result's `libraryTools`: `library_tools_for`'s report and the library tools numbered
    otherwise than the library states, as the import numbers them (`plan.library_numbers`)."""
    from tp_import import plan

    if not matched:
        return {}
    return {"libraryTools": {**matched, "renumbered": plan.library_numbers(plan.Plan(export_zip).job, tools or {})[1]}}


def import_new(export_zip: str, name: str, result_path: str, holds: list | None = None,
               library: str | None = None) -> dict:
    """A new document named `name` holding the export, its operations made but not generated,
    its setups held as `holds` says (`fusion.populate`); the importer's own summary with it. With
    a `library` (`read_library`'s file), the plan's tools it holds are made as it states them
    (`library_tools_for`). The new document is left active, and the result names it."""
    import adsk.core

    from tp_import import fusion

    tools, matched = library_tools_for(export_zip, library)
    started = time.perf_counter()
    summary = fusion.materialize(export_zip, generate=False, name=name, holds=holds, library_tools=tools)
    document = adsk.core.Application.get().activeDocument.name
    return write(result_path, {
        "document": document,
        "newDocument": document,
        "seconds": round(time.perf_counter() - started, 1),
        "holds": holds,
        **library_report(export_zip, tools, matched),
        "summary": summary,
    })


@keeps_document
def load(export_zip: str, name: str, result_path: str, holds: list | None = None,
         library: str | None = None) -> dict:
    """The export in the document the person is working in: the active document when it holds
    one part (`open_part`), its setups from earlier loads replaced and the person's own setups
    left alone; otherwise a new document named `name` (`import_new`). The part must stand where
    the export's does, as it does when the export was planned from this document's own STEP, and
    be in this document's own design, not seen through a linked one (`fusion.populate` refuses
    that). `library` is `import_new`'s."""
    import adsk.core

    from tp_import import fusion, plan

    part = open_part()
    if part is None:
        return import_new(export_zip, name, result_path, holds, library)
    tools, matched = library_tools_for(export_zip, library)
    started = time.perf_counter()
    summary = fusion.populate(part, plan.Plan(export_zip), generate=False, delete_made=True, holds=holds,
                              library_tools=tools)
    return write(result_path, {
        "document": adsk.core.Application.get().activeDocument.name,
        "reused": True,
        "seconds": round(time.perf_counter() - started, 1),
        "holds": holds,
        **library_report(export_zip, tools, matched),
        "summary": summary,
    })


def active_design():
    """The active document's design, or None."""
    import adsk.core
    import adsk.fusion

    doc = adsk.core.Application.get().activeDocument
    return adsk.fusion.Design.cast(doc.products.itemByProductType("DesignProductType")) if doc else None


def part_candidates(design) -> list:
    """What `open_part` chooses among, read only: the root's solid bodies, and its occurrences that
    hold a part and are not an import's helpers."""
    from tp_import import fusion

    root = design.rootComponent
    helpers = (fusion.GEOMETRY_PREFIX, fusion.FACES_PREFIX, REGION_OVERLAY)
    parts = [b for b in root.bRepBodies if b.isSolid]
    return parts + [o for o in root.occurrences if not o.component.name.startswith(helpers) and fusion.part_bodies(o)]


def open_part():
    """The one part in the active document, a root body or a root occurrence that is not an
    import's helper; None where there is no design, no part, or more than one to choose from."""
    import adsk.fusion

    from tp_import import fusion

    design = active_design()
    if design is None:
        return None
    parts = part_candidates(design)
    if len(parts) != 1:
        return None
    if fusion.is_part_design(design):
        design.designIntent = adsk.fusion.DesignIntentTypes.HybridDesignIntentType
    return parts[0]


# Kept so that a document still holding an earlier load's region overlay has it passed over as a part.
REGION_OVERLAY = "Toolpath regions"


@keeps_document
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
    from tp_import import assembly

    active = active_document_name()
    if name and not assembly.same_document(active, name):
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


@keeps_document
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


@keeps_document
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


# --- Packaged tools: a look at the document, the part as STEP, a tool library as JSON ---------------
# Folders deep `read_library` looks for a library by name, below each location Fusion shows.
LIBRARY_DEPTH = 4


def solid_bodies(node, deep: bool) -> list:
    """The solid bodies of the root component or an occurrence, as the root sees them; `deep`,
    those of its child occurrences too."""
    import adsk.fusion

    from tp_import import step

    occ = adsk.fusion.Occurrence.cast(node)
    bodies = (step.occurrence_bodies(occ) if deep else list(occ.bRepBodies)) if occ else list(node.bRepBodies)
    return [b for b in bodies if b.isSolid]


def child_occurrences(node) -> list:
    import adsk.fusion

    occ = adsk.fusion.Occurrence.cast(node)
    return list(occ.childOccurrences) if occ else list(node.occurrences)


def path_of(part) -> str:
    """The part path (`tp_import/assembly.py`) of a body or an occurrence."""
    import adsk.fusion

    from tp_import import assembly

    body = adsk.fusion.BRepBody.cast(part)
    if body is None:
        return assembly.part_path(part)
    return assembly.part_path(body.assemblyContext, body.name)


def linked_design_name(occ) -> str | None:
    """The name of the design a linked occurrence's component is in, where Fusion states it."""
    for read in (lambda: occ.component.parentDesign.parentDocument.name, lambda: occ.documentReference.dataFile.name):
        try:
            return read()
        except (RuntimeError, AttributeError):
            continue
    return None


def all_solids(root) -> list:
    """`(body, path)` of every solid body in the design, the root's first."""
    occurrences = [root.allOccurrences.item(i) for i in range(root.allOccurrences.count)]
    return [(b, path_of(b)) for node in [root, *occurrences] for b in solid_bodies(node, False)]


@refusing
def look(result_path: str) -> dict:
    """The open document, read once and changed in nothing, for an agent that has not seen it: its
    name, units and whether it is saved; the active component; the root's occurrences as a tree
    (`assembly.occurrence_tree`), linked ones naming their design; every solid body with its path,
    its box in world mm and its volume; names that suggest stock or workholding, as hints only;
    the CAM setups; and what `open_part` would pick. Long lists are capped, saying how many more."""
    import adsk.cam
    import adsk.core

    from tp_import import assembly

    doc = adsk.core.Application.get().activeDocument
    design = active_design()
    if design is None:
        raise ValueError("the active document holds no design")
    root = design.rootComponent

    def node(occ) -> dict:
        described = {"name": occ.name, "path": path_of(occ), "visible": occ.isVisible,
                     "bodies": occ.bRepBodies.count}
        if occ.isReferencedComponent:
            described["linked"] = linked_design_name(occ)
        return described

    tree, listed = assembly.occurrence_tree(child_occurrences(root), child_occurrences, node)
    solids = all_solids(root)
    shown, more = assembly.capped(solids, assembly.MAX_BODIES)
    bodies = []
    for body, path in shown:
        native = body.parentComponent.parentDesign.parentDocument
        bodies.append({"path": path, "visible": body.isVisible, "box": assembly.mm_box(body.boundingBox),
                       "volumeMm3": round(body.volume * 1000, 3),
                       **({"linkedDesign": native.name} if native.creationId != doc.creationId else {})})
    occurrences = [root.allOccurrences.item(i) for i in range(root.allOccurrences.count)]
    try:
        cam_product = adsk.cam.CAM.cast(doc.products.itemByProductType("CAMProductType"))
    except RuntimeError:
        cam_product = None
    setups = None
    if cam_product is not None:
        setups = []
        for setup in cam_product.setups:
            wcs = setup.parameters.itemByName("wcs_orientation_mode")
            setups.append({"name": setup.name, "operations": setup.allOperations.count,
                           "wcsMode": assembly.bare_value(wcs.expression) if wcs is not None else None})
    active = design.activeOccurrence
    return write(result_path, {
        "document": doc.name,
        "saved": doc.isSaved,
        "modified": doc.isModified,
        "units": design.unitsManager.defaultLengthUnits,
        "activeComponent": {"name": design.activeComponent.name, "path": path_of(active) if active else None},
        "occurrences": {"tree": tree, "listed": listed, "notListed": len(occurrences) - listed},
        "bodies": {"solid": bodies, "notListed": more},
        "hints": assembly.named_hints([(b.name, p) for b, p in solids], [(o.name, path_of(o)) for o in occurrences]),
        "cam": {"setups": setups} if setups is not None else "no CAM product",
        "openPart": assembly.open_part_verdict([path_of(p) for p in part_candidates(design)]),
    })


@refusing
@keeps_document
def export_step(path: str, result_path: str, part: str | None = None) -> dict:
    """The part as the STEP file `path`, in world (assembly) coordinates, so the part frame Toolpath
    plans in is Fusion's world frame. `part` is a part path (`tp_import/assembly.py`: occurrences
    from the root, `/`, then a body's name, or an occurrence holding one solid body); None, what
    `open_part` picks, refused with the bodies to choose from where it picks nothing. A body seen
    through a linked design is only read. Written from a scratch document (`step.export_body`),
    closed unsaved, the original made active again; where Fusion would not, the result's `error`
    says so."""
    from tp_import import assembly, step

    design = active_design()
    if design is None:
        raise ValueError("the active document holds no design")
    root = design.rootComponent
    if part is None:
        candidates = part_candidates(design)
        if len(candidates) != 1:
            verdict = assembly.open_part_verdict([path_of(p) for p in candidates])
            choices, _ = assembly.capped([p for _, p in all_solids(root)], assembly.MAX_CHOICES)
            raise Refusal(f"Name the part: {verdict['why']}. Pass part='<occurrence>/.../<body>', one of choices.",
                          choices=choices)
        part = path_of(candidates[0])
    body = assembly.resolve_part(assembly.parse_part(part), root, child_occurrences, solid_bodies)
    out = os.path.abspath(path)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    error = step.export_body(body, out)
    return write(result_path, {
        "step": out,
        "part": path_of(body),
        "bodyBox": {**assembly.mm_box(body.boundingBox), "frame": "world"},
        "volumeMm3": round(body.volume * 1000, 3),
        "document": active_document_name(),
        **({"error": error} if error else {}),
    })


def library_entries(libraries) -> list:
    """`(url, leaf name)` of every tool library Fusion shows in its local, cloud, network and hub
    locations, those of this Fusion's API that it can read."""
    import adsk.cam

    entries = []

    def walk(folder, depth):
        try:
            entries.extend((u.toString(), u.leafName) for u in libraries.childAssetURLs(folder))
            folders = libraries.childFolderURLs(folder) if depth < LIBRARY_DEPTH else []
        except RuntimeError:
            return
        for child in folders:
            walk(child, depth + 1)

    for location in ("LocalLibraryLocation", "CloudLibraryLocation", "NetworkLibraryLocation", "HubLibraryLocation"):
        where = getattr(adsk.cam.LibraryLocations, location, None)
        if where is None:
            continue
        try:
            base = libraries.urlByLocation(where)
        except RuntimeError:
            continue
        if base is not None:
            walk(base, 0)
    return entries


@refusing
def read_library(name_or_url: str, out_path: str, result_path: str) -> dict:
    """A Fusion tool library written as JSON to `out_path`, as `engine/toolpath.py library` uploads it
    and `load(library=...)` reads it. `name_or_url` is its address (`local://...`, `cloud://...`) or
    its name, which must match exactly one library Fusion shows (`library.find_libraries`); else
    the refusal lists the addresses to choose from."""
    import adsk.cam
    import adsk.core

    from tp_import import library as tool_library

    libraries = adsk.cam.CAMManager.get().libraryManager.toolLibraries
    if "://" not in name_or_url:
        entries = library_entries(libraries)
        found = tool_library.find_libraries(name_or_url, entries)
        if len(found) != 1:
            choices = found or list(dict.fromkeys(url for url, _ in entries))[:tool_library.MAX_CHOICES]
            raise Refusal(
                f"{len(found)} tool libraries match {name_or_url!r}: pass the address of the one you mean"
                if found else f"no tool library Fusion shows is named {name_or_url!r}: pass one of choices",
                choices=choices)
        name_or_url = found[0]
    library = libraries.toolLibraryAtURL(adsk.core.URL.create(name_or_url))
    if library is None:
        raise ValueError(f"Fusion holds no tool library at {name_or_url}")
    data = json.loads(library.toJson())
    out = os.path.abspath(out_path)
    write(out, data)
    return write(result_path, {"library": out, "url": name_or_url, **tool_library.library_summary(data)})
