"""The one module a script run inside Fusion imports: load a CAM export into the open document
(`load`; a new one where the open document does not hold the one part, or with `import_new`), start
generation, read each operation's status, and post each operation's motion. Each step writes its
result as JSON (UTF-8) to the path it is given and returns it, so a step can be rerun alone and a
timed-out call loses nothing. A script runs one step as `kit_facts.loader_script(expression)`
writes it, with `loader` this file:

    loader.load("<run>/cam-export.zip", "cron run-11", "<run>/fusion/import.json")
    loader.load(..., part="Part:1/Rail", setups=[{"direction": [0, 0, 1], "name": "Op1", "stock": "Stock"}])
    # a load replaces <run>/fusion/progress.json as it goes (`progress_writer`)
    loader.start_generation()                             # or start_generation("1 +Z"): that setup only
    loader.status("<run>/fusion/status.json")             # once per call: never poll in a loop
    loader.post_motion("<run>/fusion/nc", "<run>/fusion/post.json")
    loader.fix_warnings("<run>/fusion/fixes.json")        # then settle_fixes; `fusion_run.py check` runs both
    loader.look("<out>/look.json")                        # the open document, read only
    loader.mark_made("<out>/mark.json", setups=["Op3"], operations=[["Op1", "My drill"]])  # the next load replaces them
    loader.unmark("<out>/mark.json", setups=["Op3"])      # an agent's mark taken off again
    loader.export_step("<out>/part.step", "<out>/export.json", part="Bracket:1/Body1")   # world coordinates
    loader.read_library("Brother Alu", "<out>/library.json", "<out>/read-library.json")

`verify.report` reads them from those paths. A step that changes Fusion checks that the active
document is the same one when it ends (`keeps_document`); only `import_new` makes another one active,
a new one. `look`, `export_step`, `read_library`, `mark_made` and `unmark` write a refusal as
`{"error": ...}` and do not raise.
"""

import contextlib
import functools
import glob
import importlib
import inspect
import json
import os
import sys
import tempfile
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


# Times, REPLACE_WAIT_S apart, a result is put in place while a reader holds the old one (Windows).
REPLACE_TRIES = 10
REPLACE_WAIT_S = 0.05


def write(path: str, result: dict) -> dict:
    """`result` written to `path` as JSON, whole: to a file of its own beside it first (removed if
    anything fails), then put in its place, so that a reader outside Fusion never finds it half
    written and two writers never share the file."""
    path = os.path.abspath(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=os.path.basename(path) + ".", suffix=".tmp")
    try:
        with open(fd, "w", encoding="utf-8") as f:
            json.dump(result, f, indent=1, ensure_ascii=False)
        for attempt in range(REPLACE_TRIES):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == REPLACE_TRIES - 1:
                    raise
                time.sleep(REPLACE_WAIT_S)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise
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
            write(path, record)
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
    operations the kit did not make that went with the setups earlier loads made, which it
    deleted whole (`removedOwn`), the operations Fusion would not take the kit's mark on
    (`unmarked`), and an `error` gathering each stated frame Fusion reads otherwise and each
    stock or fixtures not set."""
    from tp_import import stated

    rows = stated.described(report.get("setups") or [], said)
    errors = stated.row_errors(rows)
    count = stated.unmarked(summary)
    return {
        "setups": rows,
        **({"cleared": report["cleared"]} if report.get("cleared") else {}),
        **({"removedOwn": report["removedOwn"]} if report.get("removedOwn") else {}),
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
    through a linked one (`fusion.populate` refuses that). `library` is `import_new`'s.

    `part`, a part path as `look` prints it (`tp_import/assembly.py`), programs that body, or the
    occurrence the path ends at, wherever it is in the open document; never a new document.
    `local_copy` programs a part of a linked design as a copy of its body in this design, where
    it stands: True, in a root component "Toolpath part"; a path, in that occurrence's component
    (`copy_locally`). `setups` (`tp_import/stated.py`) puts the plan's setups into setups made
    under the names, frames, stock and fixtures stated, or into the person's own named setups; a
    later load with them replaces what earlier loads made there and leaves the person's own
    operations. Every refusal of these is a result `{"error": ...}`, written before anything
    changes; a setup whose stated WCS Fusion reads otherwise takes no operations, and stock or
    fixtures Fusion would not take are put back; the result's `error` says so. Where any setup has
    fixtures selected after the load, or any of the person's own is there, the result's
    `workholding` says Toolpath did not consider them (`stated.workholding`). Where the load
    raises, the result says so first (`failure_written`)."""
    progress = progress_writer(result_path)
    import adsk.core

    from tp_import import fusion, plan, stated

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
        try:
            held = {"workholding": stated.workholding(setup_facts(cam()))}
        except Exception as e:
            held = {"workholdingNote": f"the document's setups could not be read: {stated.one_line(e)}"}
        return write(result_path, {
            "document": adsk.core.Application.get().activeDocument.name,
            "reused": True,
            "seconds": round(time.perf_counter() - started, 1),
            "holds": holds,
            "part": path_of(target),
            **({"localCopy": partial["localCopy"]} if partial.get("localCopy") else {}),
            **library_report(export_zip, tools, matched),
            "summary": summary,
            **said,
            **{k: v for k, v in held.items() if v},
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
                problems.append(f"{where}: '{entry['setup']}' carries the kit's mark, so this load replaces it: "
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


# Kept so that a document still holding an earlier load's region overlay has it passed over as a part.
REGION_OVERLAY = "Toolpath regions"


@keeps_document
def start_generation(setup: str | None = None, result_path: str | None = None) -> dict:
    """Start generating the active document's operations Fusion generates (`generated`), at once,
    without waiting; with `setup`, only those of the setups of that name, and a name no setup has
    is refused (`{"error", "setups"}`, nothing started). With `setup`, `started` counts what it
    started. Written to `result_path` where one is given."""
    from tp_import import fusion

    if setup is not None:
        names = [s.name for s in cam().setups]
        if setup not in names:
            result = {"error": f"no setup is named {setup!r}", "setups": names}
            return write(result_path, result) if result_path else result
    ops = [op for op in generated() if setup is None or op.parentSetup.name == setup]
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
        for key in ("isGenerating", "hasToolpath", "isToolpathValid", "hasWarning", "hasError", "isSuppressed",
                    "isProtected"):
            row[key] = getattr(op, key, None)
        # The message text, where this Fusion's API states it.
        for key in ("error", "warning", "errorMessage", "warningMessage"):
            text = getattr(op, key, None)
            if isinstance(text, str) and text:
                row[key] = text
        rows.append(row)
    return rows


def generated() -> list:
    """The operations Fusion generates when the kit starts generation (`fixes.generates`), in
    `operations()` order: Fusion refuses a collection holding a protected one, a suppressed one has
    nothing to generate, and a note is no toolpath."""
    from tp_import import fixes

    flags = ("strategy", "isSuppressed", "isProtected")
    return [op for op in operations() if fixes.generates({k: getattr(op, k, None) for k in flags})]


def expect_document(name: str | None) -> str:
    """The active document's name, which must be `name` (its version suffix aside) where one is
    given: the person may have switched documents since the load."""
    from tp_import import assembly

    active = active_document_name()
    if name and not assembly.same_document(active, name):
        raise RuntimeError(f"the active document is {active!r}, not {name!r}")
    return active


def regenerate_stale() -> list:
    """Start generating every operation Fusion generates (`generated`) whose toolpath is out of
    date, without waiting: those just edited, and those that rest on them."""
    from tp_import import fusion

    stale = [op for op in generated() if not op.isToolpathValid]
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
        if not fixes.flagged(row):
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
    the CAM setups, whose each is and how it is held (`setup_facts`), with a `camNote` on the
    person's own (`stated.cam_note`); and what `open_part` would pick. Long lists are capped,
    saying how many more."""
    import adsk.cam
    import adsk.core

    from tp_import import assembly, stated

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
    setups, cam_said = None, "no CAM product"
    if cam_product is not None:
        try:
            setups = setup_facts(cam_product)
            cam_said = {"setups": setups}
        except Exception as e:
            cam_said = {"error": f"the document's setups could not be read: {stated.one_line(e)}"}
    note = stated.cam_note(setups or [])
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
        "cam": cam_said,
        **({"camNote": note} if note else {}),
        "openPart": assembly.open_part_verdict([path_of(p) for p in part_candidates(design)]),
    })


def setup_facts(cam_product) -> list:
    """Each setup of a CAM product as `look` lists it (`stated.all_setup_facts`): one that cannot
    be read is listed with its `error`."""
    from tp_import import fusion, stated

    return stated.all_setup_facts(list(cam_product.setups), fusion.setup_frame, path_of)


def cam_setups() -> list:
    """The active document's CAM setups, which a mark names."""
    c = cam()
    if c is None:
        raise ValueError("the active document has no CAM setups")
    return list(c.setups)


def as_text(said) -> str:
    """A setup's name, or an operation's `[setup, operation]` as "setup/operation"."""
    return said if isinstance(said, str) else "/".join(said)


# What `mark_made` says of the operations that go with the setups it marked.
GOES_WITH = "The next load replaces these setups whole, with these operations."


@refusing
@keeps_document
def mark_made(result_path: str, setups: list | None = None, operations: list | None = None) -> dict:
    """Marks as the kit's what an agent made in Fusion, so that the next load replaces it as it
    replaces what loads made: `setups`, setup names, and `operations`, `[setup name, operation
    name]` pairs, matched exactly (`stated.mark_targets`). Only what is named is marked: a setup
    marked is the setup alone, but the next load deletes it whole, with every operation in it,
    whoever made them, which the result lists as `goesWith`; an operation marked in a setup that
    stays is deleted from it (`cleared`). A name that is not one setup's, or one operation's in its
    setup, is refused with nothing marked; `unmark` takes an agent's mark off again. The result:
    `{marked: {setups, operations}, document}`, with `alreadyMarked`, what carried the mark before,
    `goesWith` and its `note`, and an `error` naming what Fusion would not take the mark on. Where
    marking fails part way, the refusal's `partial` lists what was marked by then."""
    from tp_import import stated

    targets = stated.mark_targets(cam_setups(), setups, operations)
    already = [said for _, said, entity in targets if stated.is_made(entity)]
    marked, refused = {"setups": [], "operations": []}, []
    try:
        for kind, said, entity in targets:
            if said not in already and not stated.mark(entity, stated.BY_AGENT):
                refused.append(as_text(said))
                continue
            marked[kind].append(said)
        goes = [{"setup": said, "operations": stated.own_operations(entity)}
                for kind, said, entity in targets if kind == "setups"]
    except Exception as e:
        raise Refusal(f"marking stopped before it finished: {type(e).__name__}: {e}",
                      partial={"marked": marked}) from e
    goes = [g for g in goes if g["operations"]]
    return write(result_path, {
        "marked": marked,
        **({"alreadyMarked": already} if already else {}),
        **({"goesWith": goes, "note": GOES_WITH} if goes else {}),
        **({"error": f"Fusion did not take the kit's mark on {', '.join(refused)}: a later load leaves them as "
                     "the person's"} if refused else {}),
        "document": active_document_name(),
    })


@refusing
@keeps_document
def unmark(result_path: str, setups: list | None = None, operations: list | None = None) -> dict:
    """Takes an agent's mark (`mark_made`) off the setups and operations named, as `mark_made`
    names them, so a later load leaves them as the person's. What a load made (marked "import")
    is refused, with nothing changed; what carries no mark is listed as `notMarked`. The result:
    `{unmarked: {setups, operations}, document}`. Where unmarking fails part way, the refusal's
    `partial` lists what was unmarked by then."""
    from tp_import import stated

    targets = stated.mark_targets(cam_setups(), setups, operations, doing="unmark")
    loads = [said for _, said, entity in targets if stated.made_by(entity) == "kit"]
    if loads:
        raise ValueError(f"nothing was unmarked: a load made {', '.join(map(as_text, loads))}, and only an "
                         "agent's mark can be taken off")
    unmarked, not_marked = {"setups": [], "operations": []}, []
    try:
        for kind, said, entity in targets:
            if not stated.is_made(entity):
                not_marked.append(said)
                continue
            stated.unmark(entity)
            unmarked[kind].append(said)
    except Exception as e:
        raise Refusal(f"unmarking stopped before it finished: {type(e).__name__}: {e}",
                      partial={"unmarked": unmarked}) from e
    return write(result_path, {"unmarked": unmarked, **({"notMarked": not_marked} if not_marked else {}),
                               "document": active_document_name()})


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
