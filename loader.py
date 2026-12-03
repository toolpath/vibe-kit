"""The one module a script run inside Fusion imports: load a CAM export into the open document
(`load`; a new one where the open document does not hold the one part, or with `import_new`), start
generation, read each operation's status, and post each operation's motion. Each step writes its
result as JSON (UTF-8) to the path it is given and returns it, so a step can be rerun alone and a
timed-out call loses nothing.

    spec = importlib.util.spec_from_file_location("loader", "<repo>/loader.py")
    loader = importlib.util.module_from_spec(spec); spec.loader.exec_module(loader)
    loader.load("<run>/cam-export.zip", "cron run-11", "<run>/fusion/import.json")
    loader.load(..., part="Part:1/Rail", setups=[{"direction": [0, 0, 1], "name": "Op1", "stock": "Stock"}])
    # a load replaces <run>/fusion/progress.json as it goes (`progress_writer`)
    loader.start_generation()                             # or start_generation("1 +Z"): that setup only
    loader.status("<run>/fusion/status.json")             # once per call: never poll in a loop
    loader.post_motion("<run>/fusion/nc", "<run>/fusion/post.json")
    loader.show_overlay(True)                             # the regions a load made, hidden; False hides them
    loader.fix_warnings("<run>/fusion/fixes.json")        # then settle_fixes; `fusion_run.py check` runs both
    loader.color_features("<part dir>", "<run>", "<run>/fusion/colors.json")   # loader.clear_colors() undoes it
    loader.look("<out>/look.json")                        # the open document, read only
    loader.export_step("<out>/part.step", "<out>/export.json", part="Bracket:1/Body1")   # world coordinates
    loader.read_library("Brother Alu", "<out>/library.json", "<out>/read-library.json")

`verify.report` reads them from those paths. A step that changes Fusion checks that the active
document is the same one when it ends (`keeps_document`); only `import_new` makes another one active,
a new one. `look`, `export_step` and `read_library` write a refusal as `{"error": ...}` and do not raise.
"""

import contextlib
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


# The most often, in seconds, a load rewrites its progress file.
PROGRESS_S = 1.0


def progress_record(done: int, total: int, on: str, now: float, last):
    """What a load's progress file says after its step `done` of `total`, `on` what, at `now`
    (seconds since the epoch); None where it was last written at `last`, under `PROGRESS_S` ago,
    and this is not the last step."""
    from engine import journal

    if last is not None and now - last < PROGRESS_S and done < total:
        return None
    return {"done": done, "total": total, "on": on, "updated": journal.stamp(now)}


def progress_writer(result_path: str):
    """`fusion.populate`'s `progress` for a load whose result goes to `result_path`: `progress.json`
    beside it, replaced whole as `progress_record` says, and written at once as "Starting", so an
    earlier load's file is never read as this one's. Anything that fails, the import of
    `engine.journal` included, costs only the file, never the load."""
    path = os.path.join(os.path.dirname(os.path.abspath(result_path)), "progress.json")
    last = [None]

    def report(done, total, on):
        now = time.time()
        try:
            record = progress_record(done, total, on, now, last[0])
            if record is None:
                return
            last[0] = now
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(record, f, ensure_ascii=False)
            os.replace(path + ".tmp", path)
        except Exception:
            pass

    report(0, 0, "Starting")
    return report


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
    again to its `result_path`; a step whose result is no dict (`clear_colors`, `clear_overlay`)
    raises a `Refusal` with that error and `documentChanged` instead. A result
    naming a `newDocument` made one on purpose (`import_new`)."""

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


@contextlib.contextmanager
def failure_written(result_path: str, partial: dict):
    """Runs a load's body so that it always leaves a result: where it raises, `{error, partial,
    document}` is written, `partial` what the body made so far, and the exception raised again,
    so that the caller still hears of the failure."""
    try:
        yield
    except Exception as e:
        write(result_path, {"error": f"The load stopped before it finished: {type(e).__name__}: {e}",
                            "partial": partial, "document": active_document_name()})
        raise


def outcome(summary: list, report: dict, said: list) -> dict:
    """What a load's result says of its setups beside the importer's summary: each setup made or
    filled (`stated.described`), what it deleted from setups it did not make (`cleared`), the
    operations Fusion would not take the kit's mark on (`unmarked`), and an `error` gathering
    each stated frame Fusion reads otherwise and each stock or fixtures not set."""
    from tp_import import stated

    rows = stated.described(report.get("setups") or [], said)
    errors = stated.row_errors(rows)
    count = stated.unmarked(summary)
    return {
        "setups": rows,
        **({"cleared": report["cleared"]} if report.get("cleared") else {}),
        **({"unmarked": count, "unmarkedNote": stated.UNMARKED.format(count)} if count else {}),
        **({"error": " ".join(errors)} if errors else {}),
    }


def import_new(export_zip: str, name: str, result_path: str, holds: list | None = None,
               library: str | None = None) -> dict:
    """A new document named `name` holding the export, its operations made but not generated,
    its setups held as `holds` says (`fusion.populate`); the importer's own summary with it. With
    a `library` (`read_library`'s file), the plan's tools it holds are made as it states them
    (`library_tools_for`). The new document is left active, and the result names it. Where it
    raises, the result says so first (`failure_written`)."""
    progress = progress_writer(result_path)
    import adsk.core

    from tp_import import fusion

    report: dict = {}
    with failure_written(result_path, report):
        tools, matched = library_tools_for(export_zip, library)
        started = time.perf_counter()
        summary = fusion.materialize(export_zip, generate=False, name=name, holds=holds, library_tools=tools,
                                     progress=progress, report=report)
        document = adsk.core.Application.get().activeDocument.name
        return write(result_path, {
            "document": document,
            "newDocument": document,
            "seconds": round(time.perf_counter() - started, 1),
            "holds": holds,
            **library_report(export_zip, tools, matched),
            "summary": summary,
            "overlay": overlay_for(export_zip),
            **outcome(summary, report, []),
        })


@keeps_document
def load(export_zip: str, name: str, result_path: str, holds: list | None = None,
         library: str | None = None, *, part: str | None = None, local_copy: bool | str | None = None,
         setups: list | None = None) -> dict:
    """The export in the document the person is working in: the active document when it holds
    one part (`open_part`; the kit's copy of a linked part where there is one), its setups from
    earlier loads replaced and the person's own setups left alone, but for what earlier loads made
    in them, which the result lists (`cleared`); otherwise a new document named `name`
    (`import_new`). The part must stand where the export's does, as it does when the export was
    planned from this document's own STEP, and be in this document's own design, not seen
    through a linked one (`fusion.populate` refuses that). Either way the run's region overlay is
    made with it, hidden (`overlay_for`, `show_overlay`). `library` is `import_new`'s.

    `part`, a part path as `look` prints it (`tp_import/assembly.py`), programs that body, or the
    occurrence the path ends at, wherever it is in the open document; never a new document.
    `local_copy` programs a part of a linked design as a copy of its body in this design, where
    it stands: True, in a root component "Toolpath part"; a path, in that occurrence's component
    (`copy_locally`). `setups` (`tp_import/stated.py`) puts the plan's setups into setups made
    under the names, frames, stock and fixtures stated, or into the person's own named setups; a
    later load with them replaces what earlier loads made there and leaves the person's own
    operations. Every refusal of these is a result `{"error": ...}`, written before anything
    changes; a setup whose stated WCS Fusion reads otherwise takes no operations, and stock or
    fixtures Fusion would not take are put back; the result's `error` says so. Where the load
    raises, the result says so first (`failure_written`)."""
    progress = progress_writer(result_path)
    import adsk.core

    from tp_import import fusion, plan

    partial: dict = {}
    if part is None and local_copy is None and setups is None:
        with failure_written(result_path, partial):
            library_tools_for(export_zip, library)
            target = open_part()
        if target is None:
            return import_new(export_zip, name, result_path, holds, library)
    with failure_written(result_path, partial):
        tools, matched = library_tools_for(export_zip, library)
        job = plan.Plan(export_zip)
        if part is None and local_copy is None and setups is None:
            prepared = {"part": target, "stated": None, "said": []}
        else:
            try:
                prepared = prepare_load(job, part, local_copy, setups, holds)
            except ValueError as e:
                return write(result_path, {"error": str(e), **getattr(e, "details", {})})
            allow_components(active_design())
            target = prepared["part"]
        if prepared.get("copy"):
            target, partial["localCopy"] = copy_locally(*prepared["copy"])
        started = time.perf_counter()
        summary = fusion.populate(target, job, generate=False, delete_made=True, holds=holds, library_tools=tools,
                                  stated=prepared["stated"], clear_stated=bool(prepared["stated"]),
                                  progress=progress, report=partial)
        said = outcome(summary, partial, prepared["said"])
        return write(result_path, {
            "document": adsk.core.Application.get().activeDocument.name,
            "reused": True,
            "seconds": round(time.perf_counter() - started, 1),
            "holds": holds,
            "part": path_of(target),
            **({"localCopy": partial["localCopy"]} if partial.get("localCopy") else {}),
            **library_report(export_zip, tools, matched),
            "summary": summary,
            "overlay": overlay_for(export_zip),
            **said,
        })


# The root component `local_copy=True` copies a linked part into.
LOCAL_COPY = "Toolpath part"


def prepare_load(job, part: str | None, local_copy: bool | str | None, setups: list | None,
                 holds: list | None) -> dict:
    """What `load` with `part`, `local_copy` or `setups` works on, every name resolved in the open
    document and nothing changed: `{part, copy, stated, said}`, the part to program, `(body,
    path, target)` where it must first be copied (`copy_locally`), the entries for
    `fusion.populate`'s `stated`, and `(planned, stock, fixtures)` as the result names them.
    Raises a `Refusal` (a ValueError) with every problem it finds."""
    from tp_import import assembly, fusion, stated

    entries = stated.check(setups, job.job["setups"], holds) if setups else []
    design = active_design()
    if design is None:
        raise ValueError("the active document holds no design")
    root = design.rootComponent

    def choices():
        return assembly.capped([p for _, p in all_solids(root)], assembly.MAX_CHOICES)[0]

    if part is None:
        candidates = part_candidates(design)
        if len(candidates) != 1:
            why = assembly.open_part_verdict([path_of(p) for p in candidates])["why"]
            raise Refusal(f"Name the part: {why}. Pass part='<occurrence>/.../<body>', one of choices.",
                          choices=choices())
        target = candidates[0]
        bodies = [b for b in fusion.part_bodies(target) if b.isSolid]
        body = bodies[0] if len(bodies) == 1 else None
    else:
        segments = assembly.parse_part(part)
        try:
            body = assembly.resolve_part(segments, root, child_occurrences, solid_bodies)
        except ValueError as e:
            raise Refusal(f"{e}. Pass part= one of choices.", choices=choices()) from e
        target = assembly.find_occurrence(segments, root, child_occurrences) or body
    copy = None
    why, linked = fusion.foreign_why(target)
    if why:
        if not (linked and local_copy):
            raise ValueError(why)
        if body is None:
            raise Refusal(f"{path_of(target)} holds several solid bodies: name the one to copy with part=",
                          choices=choices())
        copy = (body, path_of(body), local_copy if local_copy is True else copy_target(design, local_copy))
    resolved, said = resolve_setups(entries, design)
    return {"part": target, "copy": copy, "stated": resolved or None, "said": said}


def copy_target(design, path: str):
    """The occurrence `local_copy` names, which must be of the open document's own design."""
    from tp_import import assembly

    root = design.rootComponent
    occ = assembly.find_occurrence(assembly.parse_part(path), root, child_occurrences)
    if occ is None:
        raise Refusal(f"local_copy names no occurrence: {path!r}. Pass one of choices, or True for a new "
                      f"component '{LOCAL_COPY}'.",
                      choices=assembly.capped([path_of(o) for o in all_occurrences(root)], assembly.MAX_CHOICES)[0])
    native = occ.component.parentDesign.parentDocument
    if occ.isReferencedComponent or native.creationId != design.parentDocument.creationId:
        raise ValueError(f"local_copy names {path}, which is in the linked design '{native.name}': name an "
                         f"occurrence of this design, or pass True for a new component '{LOCAL_COPY}'")
    return occ


def all_occurrences(root) -> list:
    return [root.allOccurrences.item(i) for i in range(root.allOccurrences.count)]


def resolve_setups(entries: list, design) -> tuple:
    """`stated.check`'s entries with what they name in the open document: the setup to fill (the
    one of its name, a milling setup the person made, its WCS set by axes and facing the planned
    direction, in the frame stated where one is), the stock to select (`stated.stock_selection`)
    and the fixtures' occurrences; and `(planned, stock, fixtures)` as the result names them.
    Raises a ValueError with every problem. Reads only: a setup refused here is left untouched."""
    import adsk.cam

    from tp_import import assembly, fusion, stated

    root = design.rootComponent
    cam = fusion.cam_of(design)
    setups = list(cam.setups) if cam is not None else []
    problems, resolved, said = [], [], []
    for k, entry in enumerate(entries):
        where = f"setups[{k}]"
        entry = dict(entry)
        if entry["setup"] is not None:
            named = [s for s in setups if s.name == entry["setup"]]
            if len(named) != 1:
                count = f"{len(named)} setups" if named else "no setup"
                problems.append(f"{where}: {count} named '{entry['setup']}' "
                                f"(setups: {', '.join(s.name for s in setups) or 'none'})")
            elif named[0].operationType != adsk.cam.OperationTypes.MillingOperation:
                problems.append(f"{where}: '{entry['setup']}' is not a milling setup")
            elif fusion.is_made(named[0]):
                problems.append(f"{where}: '{entry['setup']}' was made by an earlier load, which this one replaces: "
                                "state it by name alone, without setup")
            else:
                mode = named[0].parameters.itemByName("wcs_orientation_mode")
                if not stated.trusted_wcs_mode(assembly.bare_value(mode.expression) if mode is not None else None):
                    problems.append(f"{where}: '{entry['setup']}': {stated.UNTRUSTED_WCS}")
                else:
                    problems += named_setup_problems(where, entry, fusion.setup_frame(named[0]))
                entry["setup"] = named[0]
        stock_said = None
        if entry["stock"] not in (None, stated.PREVIOUS):
            try:
                body = assembly.resolve_part(assembly.parse_part(entry["stock"]), root, child_occurrences,
                                             solid_bodies)
            except ValueError as e:
                problems.append(f"{where}: stock: {e}")
            else:
                occ = body.assemblyContext
                others = len(solid_bodies(occ, True)) - 1 if occ is not None else 0
                how, note = stated.stock_selection(path_of(occ) if occ is not None else None, others)
                entry["stock"] = occ if how == "occurrence" else body
                stock_said = {"body": path_of(body), "selectedAs": how,
                              **({"occurrence": path_of(occ)} if how == "occurrence" else {}),
                              **({"note": note} if note else {})}
        occurrences = []
        for path in entry["fixtures"] or []:
            occ = assembly.find_occurrence(assembly.parse_part(path), root, child_occurrences)
            if occ is None:
                problems.append(f"{where}: fixture '{path}' is no occurrence")
            occurrences.append(occ)
        if entry["fixtures"]:
            entry["fixtures"] = occurrences
        resolved.append(entry)
        said.append((entry["planned"], stock_said, [path_of(o) for o in occurrences if o is not None]))
    if problems:
        raise ValueError(f"the setups stated name what is not there: {'; '.join(problems)}")
    return resolved, said


def named_setup_problems(where: str, entry: dict, frame: dict) -> list:
    """What is wrong with filling the person's setup `entry` names, read as `frame`: it faces
    another way than the plan's setup it is stated for, or reads otherwise than its stated
    `check_wcs` (`stated.frame_mismatch`)."""
    from tp_import import plan, stated

    name, planned, z = entry["setup"], entry["planned"], frame["z_axis"]
    if not plan.same_axis(z, planned):
        return [f"{where}: setup '{name}' faces {plan.direction_name(z)} {[round(c, 6) for c in z]}, the plan's "
                f"setup for it faces {plan.direction_name(planned)} {planned}; rename the entry or restate the setup"]
    mismatch = stated.frame_mismatch(name, frame, entry["check_wcs"]) if entry["check_wcs"] else None
    if mismatch:
        return [f"{where}: {mismatch.split(', so no operations')[0]}; restate the setup or the wcs"]
    return []


def copy_locally(body, source: str, target) -> tuple:
    """The part programmed in place of `body`, of a linked design: the kit's copy of it in the
    open document's design, where the document shows `body`, as the root sees it; and the result's
    `localCopy`. `target` is True, for a root component `LOCAL_COPY` (made at the origin where
    there is none), or an occurrence, whose component takes the copy placed back through the
    occurrence's transform (`stated.inverse_frame`). A copy of `source` there already, an earlier
    load's, is taken again (`stated.copy_of`)."""
    import adsk.core
    import adsk.fusion

    from tp_import import fusion, stated

    root = active_design().rootComponent
    occ = target
    if target is True:
        occ = next((o for o in root.occurrences if o.component.name == LOCAL_COPY and not o.isReferencedComponent),
                   None)
        if occ is None:
            occ = root.occurrences.addNewComponent(adsk.core.Matrix3D.create())
            occ.component.name = LOCAL_COPY
    component = occ.component
    copy = stated.copy_of(list(component.bRepBodies), source)
    reused = copy is not None
    if not reused:
        manager = adsk.fusion.TemporaryBRepManager.get()
        temp = manager.copy(body)
        placed = [[v.x, v.y, v.z] for v in occ.transform2.getAsCoordinateSystem()]
        origin, x, y, z = stated.inverse_frame(*placed)
        back = adsk.core.Matrix3D.create()
        back.setWithCoordinateSystem(adsk.core.Point3D.create(*origin), *(adsk.core.Vector3D.create(*a) for a in (x, y, z)))
        manager.transform(temp, back)
        copy = fusion.add_body(component, temp)
        copy.name = body.name
        copy.attributes.add(stated.ATTRIBUTES, stated.COPY_OF, source)
    seen = copy.createForAssemblyContext(occ)
    return seen, {"component": path_of(occ), "body": copy.name, "from": source, "reused": reused}


def allow_components(design) -> None:
    """Makes a part design hybrid: a part design takes no components, and an import adds some."""
    import adsk.fusion

    from tp_import import fusion

    if design is not None and fusion.is_part_design(design):
        design.designIntent = adsk.fusion.DesignIntentTypes.HybridDesignIntentType


def active_design():
    """The active document's design, or None."""
    import adsk.core
    import adsk.fusion

    doc = adsk.core.Application.get().activeDocument
    return adsk.fusion.Design.cast(doc.products.itemByProductType("DesignProductType")) if doc else None


def part_candidates(design) -> list:
    """What `open_part` chooses among, read only: the kit's copy of a linked part, where there is
    exactly one (`copy_locally`), which is the part from then on; else the root's solid bodies,
    and its occurrences that hold a part and are not an import's helpers."""
    from tp_import import fusion, stated

    root = design.rootComponent
    copies = [b for b, _ in all_solids(root) if stated.attribute(b, stated.COPY_OF)]
    if len(copies) == 1:
        return copies
    helpers = (fusion.GEOMETRY_PREFIX, fusion.FACES_PREFIX, REGION_OVERLAY)
    parts = [b for b in root.bRepBodies if b.isSolid]
    return parts + [o for o in root.occurrences if not o.component.name.startswith(helpers) and fusion.part_bodies(o)]


def open_part():
    """The one part in the active document, a root body or a root occurrence that is not an
    import's helper; None where there is no design, no part, or more than one to choose from."""
    design = active_design()
    if design is None:
        return None
    parts = part_candidates(design)
    if len(parts) != 1:
        return None
    allow_components(design)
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


@keeps_document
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


@keeps_document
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


@keeps_document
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


@keeps_document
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


@keeps_document
def start_generation(setup: str | None = None, result_path: str | None = None) -> dict:
    """Start generating the active document's operations, at once, without waiting; with `setup`,
    only those of the setups of that name, and a name no setup has is refused (`{"error",
    "setups"}`, nothing started). As the importer does (`fusion.populate`): Fusion refuses to
    generate a collection holding a protected operation, and a suppressed one has nothing to
    generate; its notes (manual) are left out too. With `setup`, `started` counts what it started.
    Written to `result_path` where one is given."""
    from tp_import import fusion

    if setup is not None:
        names = [s.name for s in cam().setups]
        if setup not in names:
            result = {"error": f"no setup is named {setup!r}", "setups": names}
            return write(result_path, result) if result_path else result
    ops = [op for op in operations() if not op.isProtected and not op.isSuppressed and op.strategy != "manual"
           and (setup is None or op.parentSetup.name == setup)]
    if ops:
        cam().generateToolpath(fusion.collection(ops))
    result = {"generating": [op.name for op in ops], **({"started": len(ops)} if setup is not None else {})}
    return write(result_path, result) if result_path else result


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
