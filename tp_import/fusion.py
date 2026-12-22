"""Materialize a tp-rs CAM export in the active Fusion session.

`plan` reads the export into setups and passes; this builds them in Fusion: the part from
`part.step`, a tool per tool entry, a turning setup per lathe setup of a turned part with the
operations `turning` translates each of its actions into, then a milling setup per milling setup
with its WCS at the setup's tool frame and the operations `operations` translates each pass
into, a pass tilted off it (3+2) in a tool orientation of its own tool frame. Where the user
stated their own setups for the calculation (`body_setups`), their milling setups take the
operations instead, in the user's WCS. Export lengths are mm; Fusion's API speaks
cm, so every length is scaled once where it enters Fusion.
"""

import json
import os
import sys
import tempfile
import traceback
from dataclasses import dataclass

import adsk.cam
import adsk.core
import adsk.fusion

from . import assembly, cld, operations, plan, stated as statement, step, turning
from .stated import is_made

CM_PER_MM = 0.1
# How far from a face point its face may be found.
FACE_TOL_MM = 0.01
# What an import names its helper occurrences' components and its previews.
GEOMETRY_PREFIX = "tp-rs geometry: "
FACES_PREFIX = "tp-rs faces: "
PREVIEW_PREFIX = "tp-rs: "
# Fusion refuses an arc it cannot tell from its chord, by a rule of its own: of radius 0.397 mm
# one of 6 µm, of radius 10 mm one of 16 µm, each within 12 nm of its chord (2706.1.17). Such an
# arc goes in as its chord where that stays this close to it.
ARC_AS_CHORD_MM = 1e-3

# What `materialize` does with each kind of operation it can make of a pass: native Fusion
# operations the user can edit, and a protected operation holding tp-rs's own toolpath (CLD).
MODES = ("on", "off", "suppressed")
# Suppressing an imported CLD operation discards its toolpath for good: unsuppressed, it is
# empty, and Fusion will not generate it.
CLD_MODES = ("on", "off")

app = adsk.core.Application.get()


def materialize(
    export_path, generate=True, editable="on", cld="off", name=None, stated=None, library_tools=None,
    progress=None, wait=False, report=None,
):
    """Open a new document holding the export's part, setups and operations, named `name`; or
    named after the export's file and what it holds, in place of an unsaved document of that
    name, as a re-import of the same export replaces the last.

    `editable` (one of `MODES`) and `cld` (one of `CLD_MODES`) say whether each pass gets its
    editable operations and its imported toolpath, and whether they start suppressed. `stated`
    are the setups the user stated for the calculation, as `populate` takes them, each made
    anew under its name and WCS. `library_tools`, `generate`, `wait`, `progress` and `report`
    are `populate`'s. Returns a summary: per setup, each pass's operations and whether Fusion created
    them, plus the reason where it did not, after a row for the note a job nothing calculated
    leaves in each setup.
    """
    check_modes(editable, cld)
    job = plan.Plan(export_path)
    if name is None:
        name = os.path.basename(export_path).split(".")[0]
        # Named for what it holds, so a re-import replaces only the document of the same kind.
        kinds = {"on": ["editable"], "suppressed": ["editable suppressed"], "off": []}[editable]
        kinds += ["cld"] if cld == "on" else []
        if kinds != ["editable"]:
            name += f" ({', '.join(kinds)})"
        for old in list(app.documents):
            if old.name == name and not old.isSaved:
                old.close(False)
    doc = app.documents.add(adsk.core.DocumentTypes.FusionDesignDocumentType)
    doc.name = name
    design = adsk.fusion.Design.cast(app.activeProduct)
    design.designType = adsk.fusion.DesignTypes.DirectDesignType
    if is_part_design(design):
        design.designIntent = adsk.fusion.DesignIntentTypes.HybridDesignIntentType
    design.fusionUnitsManager.distanceDisplayUnits = adsk.fusion.DistanceUnits.MillimeterDistanceUnits
    path = os.path.join(tempfile.mkdtemp(prefix="tp-export-"), "part.step")
    with open(path, "wb") as f:
        f.write(job.entry(job.job["part"]["step"]))
    part = step.import_file(design.rootComponent, path)
    return populate(
        part, job, generate, editable, cld, stated=[dict(s, setup=None) for s in stated or []],
        library_tools=library_tools, progress=progress, wait=wait, report=report,
    )


def populate(
    part, job, generate=True, editable="on", cld="off", delete_setups=False, stated=None, clear_stated=False,
    library_tools=None, progress=None, wait=False, delete_made=False, report=None,
):
    """Build the export `job` (a `plan.Plan`) into the design holding `part`, around it:
    the body or occurrence the setups machine, standing where the export's part does, and the
    only one whose faces they select. The modes and the summary are `materialize`'s.
    `delete_setups` first deletes every setup in the document, with what earlier imports built
    for theirs; `delete_made` only the setups earlier imports made, and what they made in the
    user's own, leaving the rest of the user's setups (`delete_existing_setups`).

    `stated` are the setups the user stated for the calculation, each `{planned, name, wcs,
    setup}`: the direction it was planned in, its name and WCS then, and the Fusion setup, or
    None. The export's setup in that direction goes into the Fusion setup, in its WCS as it
    stands now, leaving its stock and fixtures as they are; with none, into a setup made under
    the name and WCS stated; and where the Fusion setup has turned since, into one of its own,
    with a note. Each setup made stands in the export's order among the user's. `clear_stated`
    first deletes what earlier imports made in the Fusion setups (`clear_setups`), and the setups
    earlier imports made beside them (`made_beside`), before `delete_made`; a Fusion setup stated
    with `delete_made` must not be one an import made, which it would delete. An entry may also
    state `stock` (a body or an occurrence to select as the setup's solid stock, or "previous")
    and `fixtures` (occurrences), each set all or nothing on its setup before any operation is
    made there, on the user's setup too (`stated.choose_stock`, `stated.set_fixtures`): one that
    fails is put back as it was and said in the report, and the import goes on. It may state
    `frame_stated`, that its `wcs` is the user's, and `check_wcs`, the frame the user's setup
    must read as.

    Every milling setup made or filled has its WCS read back (`setup_frame`) and held against the
    one it was meant to have (`stated.frame_mismatch`). Where the user stated that frame
    (`frame_stated`, `check_wcs`) and Fusion reads another, no operation is made in it and its
    summary rows carry the `error`; where it is the plan's own, the operations are made as ever
    and the report notes it (`frameNote`).

    `report`, a dict where given, gets `setups`, one entry per such setup as it is made
    (`stated.setup_row`); `cleared`, `{setup, operations}` for each setup the import did not
    make that it deleted operations from (`clear_setups`, `delete_existing_setups`); and
    `removedOwn`, `{setup, operations}` for each setup an earlier import made that it deleted
    whole with operations in it the kit did not make (`delete_setup`).

    `library_tools` are the export's tools a shop's tool library holds, each its Fusion JSON
    there by tool id: each is made as its library states it, its number too where that is a
    positive number no library tool before it has, and every other tool from the export's
    geometry, numbered after them (`plan.library_numbers`). Their JSON is not changed.

    `generate` starts Fusion generating the editable operations once all are made, their rows
    marked `generating`, and returns without waiting for it unless `wait`. `progress(done, total,
    message)`, where given, hears how far the import is: each pass as its geometry is drawn, where
    it is, and as its operations are made.

    Each pass is translated in its own frame (`plan.action_frame`). A pass whose frame differs from
    its setup's WCS (`plan.has_own_frame`), as a 3+2 setup's tilted ones do, has its operations
    given a tool orientation of that frame, their heights left as z there (`orient`), and its
    summary row says its `tool_direction`. Each summary row, one per export setup in the export's order, names its
    Fusion setup.
    """
    check_modes(editable, cld)
    # The active document's design, which the part must be in: switching to CAM below creates the
    # CAM product in the active document, and no other document is ever activated.
    check_in_active_design(part)
    design = part_design(part)
    if is_part_design(design):
        raise ValueError("a part design takes no components, and the import adds some: make it hybrid first")
    library_tools = {k: v for k, v in (library_tools or {}).items() if k in job.job["tools"]}
    tools = {}
    # Numbered as the library numbers them, where it does once (`plan.library_numbers`).
    numbers, _ = plan.library_numbers(job.job, library_tools)
    for tool_id, entry in job.job["tools"].items():
        make = turning.fusion_tool if entry["kind"] == "TurningTool" else operations.fusion_tool
        try:
            made = (plan.with_number(library_tools[tool_id], numbers[tool_id]) if tool_id in library_tools
                    else make(tool_id, entry, numbers[tool_id]))
            tools[tool_id] = adsk.cam.Tool.createFromJson(json.dumps(made))
        except operations.Unmapped:
            pass
        except Exception as e:
            # A tool Fusion refuses costs the passes that cut with it, each noted (`prepare`).
            print(f"tp-rs: no Fusion tool for {entry['name']}: {refusal(e)}")

    # Read first: an export that fails to read must not cost the document its setups.
    lathe = job.lathe_setups()
    milling = job.setups()
    if editable == "off" and not job.is_calculated:
        raise ValueError("a job tp-rs only planned has no toolpath: it needs its editable operations")
    cam = cam_of(design)
    report = {} if report is None else report
    report.setdefault("setups", [])
    cleared = report.setdefault("cleared", [])
    removed = report.setdefault("removedOwn", [])
    # What imports made in the stated setups first: they select the helpers deleted below.
    if clear_stated:
        kept = [s["setup"] for s in stated or [] if s["setup"] is not None]
        cleared += clear_setups(design, kept)
        for setup in made_beside(part, kept):
            removed += delete_setup(design, setup)
    if (delete_setups or delete_made) and cam is not None:
        more_cleared, more_removed = delete_existing_setups(design, cam, made_only=not delete_setups)
        cleared += more_cleared
        removed += more_removed

    pass_count = sum(len(s["actions"]) for s in lathe) + sum(len(s["passes"]) for s in milling)
    step = Progress(progress, pass_count if editable == "off" else 2 * pass_count)

    def drawn(setup_spec, spec, translate, tool_name, geometry):
        # Only editable operations select what is drawn.
        if editable == "off":
            return None
        step(f"Drawing {setup_spec['name']}, {spec['name']}")
        return prepare(spec, translate, tools, tool_name, geometry)

    # Fusion's CAM looks over its operations on every change to the design, so a sketch line drawn
    # beside 30 contour operations costs 37 times one drawn before any (21.5 ms against 0.58,
    # 2706.1.17), and an import drawing as it goes costs the square of its operations. Every
    # pass's geometry is drawn first, in the Design workspace, and the operations made after.
    app.userInterface.workspaces.itemById("FusionSolidEnvironment").activate()
    drawn_lathe = []
    drawn_milling = []
    with SketchBatch():
        for setup_spec in lathe:
            geometry = geometry_component(design, setup_spec["name"])
            actions = [
                drawn(
                    setup_spec, a, lambda: turning.translate(a, job.job, setup_spec),
                    job.job["tools"][a["tool"]]["name"], geometry,
                )
                for a in setup_spec["actions"]
            ]
            drawn_lathe.append((setup_spec, geometry, actions))
        # Each milling setup, one hidden occurrence for it with its passes drawn there, each in its
        # own frame; with the lines of a tilted pass's tool orientation, its heights then left z
        # there (`orient`).
        for setup_spec in milling:
            setup, setup_spec, elsewhere = place_setup(setup_spec, stated or [])
            geometry = geometry_component(design, setup_spec["name"])
            orientations = tool_orientations(setup_spec, geometry) if editable != "off" else {}
            drawn_passes = [
                drawn(
                    setup_spec, dict(p, references={}) if k in orientations else p,
                    lambda: operations.translate(
                        p, p["frame"], cylinder_bottom=lambda q, tol: cylinder_bottom(part, p["frame"], q, tol)
                    ), p["tool_name"], geometry,
                )
                for k, p in enumerate(setup_spec["passes"])
            ]
            drawn_milling.append((setup, setup_spec, elsewhere, geometry, drawn_passes, orientations))

    app.userInterface.workspaces.itemById("CAMEnvironment").activate()
    cam = cam_of(design)
    sheets = Sheets(design, job)
    summary = []
    # (operation, its summary row), to suppress or generate once all are made.
    created = []
    # Each setup's and operation's id, and the previews selecting it shows.
    previews = {}
    # A turned part's lathe setups come first, each with its operations; milling then takes on
    # the stock the lathe leaves. They select no sheet, so they leave Fusion's CAM import open
    # for the milling passes' toolpaths below.
    for index, (setup_spec, geometry, actions) in enumerate(drawn_lathe):
        setup = create_lathe_setup(cam, setup_spec, job.job, part, geometry, index == 0)
        rows = []
        for action, prepared in zip(setup_spec["actions"], actions):
            step(f"Making {setup_spec['name']}, {action['name']}")
            row = {"name": action["name"], "kind": action["operation"], "operations": []}
            if "failed" in action:
                row["failed"] = action["failed"]
            if cld == "on":
                row["cld"] = "not imported: MW toolpaths for turning are not written as CLD"
            if editable != "off":
                create_operations(setup, action, prepared, tools, part, sheets, created, row)
            elif "failed" in action:
                note_failed(setup, action, row)
            rows.append(row)
        summary.append({"setup": setup_spec["name"], "passes": rows, "fusion_setup": setup.name})
    # tp-rs's own toolpaths are imported first, every milling setup's: once a sheet's STEP is
    # imported for an editable operation, Fusion's CAM import refuses every file for the rest of
    # the job. Each is then moved behind its pass's editable operations, which take their stock
    # as what the operations before them leave, and would find tp-rs's pass already cut.
    built = []
    for index, (setup, setup_spec, elsewhere, geometry, drawn_passes, orientations) in enumerate(drawn_milling):
        planned = setup_spec["direction"]
        mine = stated_for(stated or [], planned) or {}
        stock = mine.get("stock")
        stock_error = None
        made = setup is None
        if made:
            if stock is None:
                stock = initial_stock(job) if index == 0 and not lathe else None
            elif isinstance(stock, str):  # "previous"
                stock = None
            own = stock is not None and not isinstance(stock, dict)
            setup = create_setup(cam, setup_spec, None if own else stock, part, geometry, own_stock=own)
            if own:
                stock_error = statement.choose_stock(setup, stock)
            expected, strict = setup_spec["wcs"], bool(mine.get("frame_stated"))
        else:
            if stock is not None:
                stock_error = statement.choose_stock(setup, stock)
            expected, strict = mine.get("check_wcs"), True
        fixtures = None
        if mine.get("fixtures"):
            fixtures = statement.set_fixtures(setup, mine["fixtures"]) or "selected"
        frame = setup_frame(setup)
        mismatch = statement.frame_mismatch(setup.name, frame, expected, strict) if expected else None
        error = mismatch if strict else None
        report["setups"].append(statement.setup_row(
            setup.name, planned, made, frame, stock, fixtures, error, None if strict else mismatch, stock_error))
        if error:
            # Stopped before any operation: the setup stays as it is, for the person to look at.
            built.append((setup_spec, setup, [], [], {}, error))
            continue
        setup_previews = previews.setdefault(setup.operationId, [])
        passes = []
        heading_rows = []
        if elsewhere:
            heading = {"name": "Not in your setup", "kind": None, "operations": []}
            note(setup, heading["name"], elsewhere, heading)
            heading_rows.append(heading)
        # A job nothing calculated says so ahead of what it makes in each setup, which posts alone.
        if not job.is_calculated:
            heading = {"name": "Not calculated", "kind": None, "operations": []}
            note(setup, heading["name"], plan.NOT_CALCULATED, heading)
            heading_rows.append(heading)
        for k, (p, prepared) in enumerate(zip(setup_spec["passes"], drawn_passes)):
            before = len(created)
            row = {"name": p["name"], "kind": p["kind"], "operations": []}
            if plan.has_own_frame(p, setup_spec["wcs"]):
                row["tool_direction"] = plan.direction_name(p["frame"]["z_axis"])
            if "failed" in p:
                row["failed"] = p["failed"]
                if editable == "off":
                    note_failed(setup, p, row)
            if cld == "on":
                import_cld(cam, setup, p, setup_spec["wcs"], tools, row, created)
            group = preview_toolpath(design.rootComponent, setup, p)
            setup_previews.append(group)
            imported = [op for op, _ in created[before:]]
            for op in imported:
                previews[op.operationId] = [group]
            passes.append((p, prepared, row, group, imported))
        built.append((setup_spec, setup, passes, heading_rows, orientations, None))
    if stated:
        keep_in_order([setup for _, setup, *_ in built])
    for setup_spec, setup, passes, heading_rows, orientations, error in built:
        # The setup's last operation in pass order so far: each pass's own, or the note left in
        # their place, go to the end, and its imported ones behind them.
        last = None
        for k, (p, prepared, row, group, imported) in enumerate(passes):
            step(f"Making {setup_spec['name']}, {p['name']}")
            if editable == "off":
                continue
            before, count = len(created), setup.operations.count
            create_operations(
                setup, p, prepared, tools, part, sheets, created, row,
                preset_of=lambda tool, strategy: preset(tool, p, strategy), orientation=orientations.get(k),
            )
            for op, _ in created[before:]:
                previews[op.operationId] = [group]
            if setup.operations.count > count:
                last = setup.operations.item(setup.operations.count - 1)
            for op in imported:
                if last is not None:
                    op.moveAfter(last)
                last = op
        summary.append({
            "setup": setup_spec["name"], "passes": heading_rows + [row for _, _, row, _, _ in passes],
            "fusion_setup": setup.name, **({"error": error} if error else {}),
        })
    follow_selection(previews)

    # Fusion refuses to generate all while an imported operation is protected; it needs none.
    editable_ops = [(op, op_row) for op, op_row in created if not op.isProtected]
    # Suppressing an operation discards its toolpath, so a suppressed one is left ungenerated.
    if editable == "suppressed":
        for op, op_row in editable_ops:
            op.isSuppressed = True
            op_row["isSuppressed"] = True
    elif generate and editable_ops:
        future = cam.generateToolpath(collection([op for op, _ in editable_ops]))
        for _, op_row in editable_ops:
            op_row["generating"] = True
        if wait:
            wait_for(future)
    return summary


def wait_for(future):
    """Waits for a generation, on its future: polling each operation's `isGenerating` instead
    slows Fusion's generation ninefold (2706.1.17)."""
    while not future.isGenerationCompleted:
        try:
            adsk.doEvents()
        except SystemError as e:
            # An event handled meanwhile can fail outside our code, as Fusion's console does
            # on finding stdout redirected by the bridge; generation goes on regardless.
            print(f"tp-rs: an event failed while generating: {e}")


class Progress:
    """Counts an import's steps out of `total` to `report(done, total, message)`, where given."""

    def __init__(self, report, total):
        self.report = report
        self.total = total
        self.done = 0

    def __call__(self, message):
        self.done += 1
        if self.report is not None:
            self.report(self.done, self.total, message)


def stated_for(stated, direction):
    """The entry of `stated` (see `populate`) planned in `direction`, or None."""
    return next((s for s in stated if plan.same_axis(s["planned"], direction)), None)


def place_setup(setup_spec, stated):
    """Where an export's milling setup goes: `(setup, spec, elsewhere)`, the user's Fusion setup
    it fills, or None for one to make, the spec as it reads there, and why it goes elsewhere than
    the user stated, or None. See `populate`."""
    mine = stated_for(stated, setup_spec["direction"])
    if mine is None:
        return None, setup_spec, None
    if mine["setup"] is None:
        return None, dict(plan.reframe(setup_spec, mine["wcs"]), name=mine["name"]), None
    wcs = setup_frame(mine["setup"])
    if plan.same_axis(wcs["z_axis"], setup_spec["direction"]):
        return mine["setup"], dict(plan.reframe(setup_spec, wcs), name=mine["setup"].name), None
    elsewhere = (
        f"{mine['setup'].name} no longer machines from {plan.direction_name(setup_spec['direction'])}, "
        "as it did when calculated, so its operations are in this setup of their own"
    )
    return None, setup_spec, elsewhere


def keep_in_order(setups):
    """Move each setup an import made among `setups`, the export's milling setups in order, to
    stand where the export has it: after the one before it, the first before the second. The
    user's own stay where they are, and a setup made takes its stock from the one before it."""
    for k, setup in enumerate(setups):
        if not is_made(setup):
            continue
        if k > 0:
            setup.moveAfter(setups[k - 1])
        elif len(setups) > 1:
            setup.moveBefore(setups[1])


def made_beside(part, kept):
    """The setups earlier imports made holding `part`, a body or an occurrence (any of its
    bodies), but for those in `kept`: those an import into the user's own setups would make
    again."""
    ids = {setup.operationId for setup in kept}
    found = {}
    for body in part_bodies(part):
        for setup in body_setups(body):
            if is_made(setup) and setup.operationId not in ids:
                found.setdefault(setup.operationId, setup)
    return list(found.values())


def delete_previews(design, prefixes):
    """Delete the previews whose ids start with `prefixes` (a string or a tuple of them)."""
    for group in list(design.rootComponent.customGraphicsGroups):
        if group.id.startswith(prefixes):
            group.deleteMe()


def delete_setup(design, setup):
    """Delete a setup and its previews; `[{setup, operations}]`, the operations in it the kit did
    not make (`stated.own_operations`) where an import made it and it held some, else []. Its
    helper occurrence stays, as `clear_setups` leaves those."""
    prefix = preview_prefix(setup)
    name = setup.name
    own = statement.own_operations(setup) if is_made(setup) else []
    if not setup.deleteMe():
        raise RuntimeError(f"Fusion did not delete setup {name}")
    delete_previews(design, prefix)
    return [{"setup": name, "operations": own}] if own else []


def clear_made_in(setup):
    """`stated.clear_made` of `setup`: `[{setup, operations}]` where it is one the user made and
    lost some, else []."""
    deleted = statement.clear_made(setup)
    return [{"setup": setup.name, "operations": deleted}] if deleted and not is_made(setup) else []


def clear_setups(design, setups):
    """Delete what imports made in `setups` (`stated.clear_made`), leaving what the user made
    there, with the previews imports made for them; `{setup, operations}` deleted, for each
    setup an import did not make that lost some (`clear_made_in`). The helper occurrences stay,
    hidden: a setup an earlier import made takes its WCS and stock from its own, and deleting
    geometry a setup selects takes Fusion down (2706.1.17)."""
    cleared = [row for setup in setups for row in clear_made_in(setup)]
    delete_previews(design, tuple(preview_prefix(setup) for setup in setups))
    return cleared


def delete_existing_setups(design, cam, made_only=False):
    """Every setup in the document, or with `made_only` every setup an import made and what
    imports made in the user's own (`stated.clear_made`), then the helper occurrences and
    previews imports made for them. Setups and operations first: deleting geometry a setup
    selects takes Fusion down. With `made_only`, nothing left selects the helpers: an import
    selects them only in the setups and operations it makes. Answers `(cleared, removed)`:
    `{setup, operations}` for each of the user's setups it deleted operations from
    (`clear_made_in`), and for each setup an import made that held operations the kit did not
    make (`delete_setup`)."""
    cleared, removed = [], []
    for setup in list(cam.setups):
        if made_only and not is_made(setup):
            cleared += clear_made_in(setup)
        else:
            removed += delete_setup(design, setup)
    root = design.rootComponent
    for occ in list(root.occurrences):
        if occ.component.name.startswith((GEOMETRY_PREFIX, FACES_PREFIX)):
            occ.deleteMe()
    delete_previews(design, PREVIEW_PREFIX)
    return cleared, removed


def check_modes(editable, cld):
    if editable not in MODES:
        raise ValueError(f"editable must be one of {MODES}, not {editable!r}")
    if cld not in CLD_MODES:
        raise ValueError(f"cld must be one of {CLD_MODES}, not {cld!r}")


def collection(items):
    c = adsk.core.ObjectCollection.create()
    for item in items:
        c.add(item)
    return c


def initial_stock(job):
    """The initial stock as a box, `{frame, size}` in part mm: its bounds in part coordinates,
    which are the block itself for the box stock a job starts from."""
    lower, upper = job.initial_stock_bounds()
    return {
        "frame": {"origin": lower, "x_axis": [1, 0, 0], "z_axis": [0, 0, 1]},
        "size": [u - l for u, l in zip(upper, lower)],
    }


# --- geometry ---------------------------------------------------------------


def point(p):
    return adsk.core.Point3D.create(p[0] * CM_PER_MM, p[1] * CM_PER_MM, p[2] * CM_PER_MM)


def vector(v):
    return adsk.core.Vector3D.create(v[0], v[1], v[2])


def frame_matrix(frame):
    """Matrix of a frame {origin, x_axis, z_axis}, given in part mm."""
    z = vector(frame["z_axis"])
    x = vector(frame["x_axis"])
    y = z.crossProduct(x)
    m = adsk.core.Matrix3D.create()
    m.setWithCoordinateSystem(point(frame["origin"]), x, y, z)
    return m


class Sheets:
    """The export's sheets of faces, each imported once into a hidden occurrence of its own, in
    part coordinates like the part."""

    def __init__(self, design, job):
        self.design = design
        self.job = job
        self.imported = {}

    def faces(self, entry):
        """The sheet's faces, as the root assembly sees them."""
        if entry not in self.imported:
            path = os.path.join(tempfile.mkdtemp(prefix="tp-sheet-"), os.path.basename(entry))
            with open(path, "wb") as f:
                f.write(self.job.entry(entry))
            occ = step.import_file(self.design.rootComponent, path)
            occ.component.name = f"{FACES_PREFIX}{entry}"
            occ.isLightBulbOn = False
            self.imported[entry] = [f for body in step.occurrence_bodies(occ) for f in body.faces]
        return self.imported[entry]


def part_bodies(part):
    """The bodies of `part`, a body or an occurrence."""
    body = adsk.fusion.BRepBody.cast(part)
    return [body] if body else step.occurrence_bodies(part)


def part_design(part):
    """The design `part` is programmed in: the active document's. Never the design a body seen
    through a linked occurrence belongs to, which is another document's (`check_in_active_design`)."""
    return adsk.fusion.Design.cast(app.activeDocument.products.itemByProductType("DesignProductType"))


def foreign_why(part):
    """`(why, linked)`: why `part`, a body or an occurrence, cannot be programmed in the active
    document's design (`assembly.foreign_design`), or None; and whether it is seen through an
    occurrence or is an external reference, which makes it a linked design's where it is foreign."""
    body = adsk.fusion.BRepBody.cast(part)
    occ = None if body else adsk.fusion.Occurrence.cast(part)
    native = (body.parentComponent if body else occ.component).parentDesign.parentDocument
    active = app.activeDocument
    linked = (body or occ).assemblyContext is not None or (occ is not None and occ.isReferencedComponent)
    why = assembly.foreign_design(
        part.name, (active.creationId, active.name), (native.creationId, native.name), linked)
    return why, linked


def check_in_active_design(part):
    """Refuse, with a ValueError saying what to do, a part whose body or component belongs to a
    design other than the active document's: one seen through an external reference."""
    why, _ = foreign_why(part)
    if why:
        raise ValueError(why)


def is_part_design(design):
    """Whether `design` is meant as a single part: Fusion then refuses the components an import
    adds for its helper geometry and sheets, until the design is made hybrid."""
    return design.designIntent == adsk.fusion.DesignIntentTypes.PartDesignIntentType


def part_faces(part, p, tolerance=FACE_TOL_MM):
    """The faces of `part` within `tolerance` of the point `p` (both mm), as the root assembly
    sees them."""
    tokens = {b.entityToken for b in part_bodies(part)}
    found = part_design(part).rootComponent.findBRepUsingPoint(
        point(p), adsk.fusion.BRepEntityTypes.BRepFaceEntityType, tolerance * CM_PER_MM, False
    )
    return [f for f in found if f.body.entityToken in tokens]


def cylinder_at(part, probe, tolerance):
    faces = [f for f in part_faces(part, probe, tolerance)
             if f.geometry.surfaceType == adsk.core.SurfaceTypes.CylinderSurfaceType]
    if len(faces) != 1:
        raise ValueError(f"expected one cylinder through {probe}, found {len(faces)}")
    return faces[0]


def cylinder_bottom(part, frame, probe, tolerance):
    """Use a shared thread offset only when the selected cylinder has two measurable rims."""
    try:
        pause_sketch_batch()
        face = cylinder_at(part, probe, tolerance)
        axis = vector(frame["z_axis"])
        if not axis.normalize():
            return None
        rims = []
        for edge in face.edges:
            circle = adsk.core.Circle3D.cast(edge.geometry)
            if circle is None:
                continue
            if abs(circle.normal.dotProduct(axis)) < 1 - 1e-8:
                return None
            rims.append(plan.wcs_z(frame, [c / CM_PER_MM for c in circle.center.asArray()]))
        return min(rims) if len(rims) == 2 else None
    except (AttributeError, RuntimeError, ValueError):
        return None


class SketchBatch:
    """Helper sketches drawn into one base feature per component while a batch is open.

    In a parametric design each sketch added the plain way is a timeline feature, and Fusion sorts
    the timeline again for every one: 480 sketches of 20 lines took 43 s that way and 28 s inside
    base features, and a 149-pass import halved (2706.1.14). A base feature takes sketches only
    while it is being edited, and one edit at a time, so the batch keeps one open, moves it when
    the component changes, and `pause` closes it for work that needs none open. A direct design
    has no timeline: there the batch does nothing.
    """

    current = None  # the open batch, or None

    def __init__(self):
        self.features = {}  # component entity token -> its base feature
        self.editing = None

    def __enter__(self):
        SketchBatch.current = self
        return self

    def __exit__(self, *_):
        self.pause()
        SketchBatch.current = None

    def pause(self):
        if self.editing is not None:
            self.editing.finishEdit()
            self.editing = None

    def sketch(self, component):
        """A new sketch on the component's XY plane, inside its base feature."""
        token = component.entityToken
        feature = self.features.get(token)
        if feature is None or feature is not self.editing:
            self.pause()
            if feature is None:
                feature = self.features[token] = component.features.baseFeatures.add()
            feature.startEdit()
            self.editing = feature
        return component.sketches.addToBaseOrFormFeature(component.xYConstructionPlane, feature, False)


def new_sketch(component):
    """A sketch on the component's XY plane: in the open batch's base feature where the design has a
    timeline, else added the plain way."""
    batch = SketchBatch.current
    if batch is not None and component.parentDesign.designType == adsk.fusion.DesignTypes.ParametricDesignType:
        return batch.sketch(component)
    return component.sketches.add(component.xYConstructionPlane)


def pause_sketch_batch():
    """Close the open batch's base feature edit, before work that needs none open."""
    if SketchBatch.current is not None:
        SketchBatch.current.pause()


def geometry_component(design, setup_name):
    """A hidden occurrence holding one setup's helper geometry, in part coordinates.

    Its entities are selected through `in_context`, since a CAM selection wants
    them as the root assembly sees them.
    """
    pause_sketch_batch()
    occ = design.rootComponent.occurrences.addNewComponent(adsk.core.Matrix3D.create())
    occ.component.name = f"{GEOMETRY_PREFIX}{setup_name}"
    occ.isLightBulbOn = False
    return occ


def in_context(entities, occ):
    return [e.createForAssemblyContext(occ) for e in entities]


class Sketcher:
    """Draws polylines, chains and points into sketches on a component's XY plane.

    The plane's frame is the component's, which is part coordinates, so
    export points go in unchanged apart from the unit.
    """

    def __init__(self, component, name):
        self.sketch = new_sketch(component)
        self.sketch.name = name
        self.sketch.isComputeDeferred = True

    def polyline(self, points, closed):
        lines = self.sketch.sketchCurves.sketchLines
        pts = [point(p) for p in points]
        if closed and len(pts) > 2 and pts[0].isEqualTo(pts[-1]):
            pts.pop()
        curves = []
        first = prev = None
        for p in pts:
            if prev is None:
                prev = first = self.sketch.sketchPoints.add(p)
                continue
            line = lines.addByTwoPoints(prev, p)
            curves.append(line)
            prev = line.endSketchPoint
        if closed and len(pts) > 2:
            curves.append(lines.addByTwoPoints(prev, first))
        return curves

    def chain(self, pieces, closed):
        """A chain's pieces as connected sketch lines and arcs, in order. An arc Fusion refuses
        goes in as its chord where that stays within `ARC_AS_CHORD_MM` of it.

        Sets `against` when the first curve runs against the chain: Fusion keeps arcs
        counterclockwise about the sketch's normal, and a chain selection runs the way its
        first curve does.
        """
        curves = []
        self.against = False
        first = prev = None
        last = len(pieces) - 1

        def end(p, is_last):
            # A closed chain ends on its first point, which must be the same sketch point.
            return first if closed and is_last else point(p)

        for i, piece in enumerate(pieces):
            pts = piece.get("polyline") or piece["arc"]
            if prev is None:
                prev = first = self.sketch.sketchPoints.add(point(pts[0]))
            if "arc" in piece:
                _, mid, stop = pts
                try:
                    arc = self.sketch.sketchCurves.sketchArcs.addByThreePoints(
                        prev, point(mid), end(stop, i == last)
                    )
                except RuntimeError:
                    if plan.off_chord(pts) > ARC_AS_CHORD_MM:
                        raise
                    # Drawn as its chord, below.
                    pts = [pts[0], stop]
                else:
                    curves.append(arc)
                    # Fusion keeps arcs counterclockwise, so either end may be the one drawn last.
                    a, b = arc.startSketchPoint, arc.endSketchPoint
                    reversed_arc = a.geometry.distanceTo(point(stop)) < b.geometry.distanceTo(point(stop))
                    prev = a if reversed_arc else b
                    if i == 0:
                        self.against = reversed_arc
                    continue
            for j, p in enumerate(pts[1:], start=2):
                line = self.sketch.sketchCurves.sketchLines.addByTwoPoints(
                    prev, end(p, i == last and j == len(pts))
                )
                curves.append(line)
                prev = line.endSketchPoint
        return curves

    def points(self, points):
        return [self.sketch.sketchPoints.add(point(p)) for p in points]

    def done(self):
        self.sketch.isComputeDeferred = False
        return self.sketch


# --- tools ------------------------------------------------------------------


def preset(tool, spec, strategy):
    """A preset carrying the pass's feeds and speeds (mm/min, rpm) and ramp angle, and the feed
    it retracts at where it does not retract at rapid.

    A drill cycle feeds at the plunge rate, so that is where a drill operation's
    cutting feed goes. Presets of some tool types lack some of these; those are skipped.
    """
    feeds = spec["feeds"]
    p = tool.presets.add()
    p.name = "tp-rs"
    drilling = strategy == "drill"
    values = {
        "tool_spindleSpeed": feeds["spindle_rpm"],
        # The ramp turns at the cutting speed, as tp-rs's does.
        "tool_rampSpindleSpeed": feeds["spindle_rpm"],
        "tool_feedCutting": feeds["cutting_feed_rate"],
        "tool_feedEntry": feeds["cutting_feed_rate"],
        "tool_feedExit": feeds["cutting_feed_rate"],
        "tool_feedRamp": feeds["ramp_feed_rate"],
        "tool_feedPlunge": feeds["cutting_feed_rate"] if drilling else feeds["ramp_feed_rate"],
        "tool_feedRetract": feeds.get("retract_feed_rate"),
        "tool_rampAngle": {"expression": f"{spec['ramp_deg']} deg"},
    }
    for name, value in values.items():
        if value is not None and p.parameters.itemByName(name) is not None:
            set_parameter(p, name, value)
    return p


# --- parameters ---------------------------------------------------------------


def set_parameter(obj, name, value):
    """Set a CAM parameter.

    A plain value sets the parameter's value; {"expression": e} sets its
    expression, which is how choice parameters take a value ("'stockPoint'").
    A length goes in as an expression with its unit ("2.5 mm") so nothing here
    has to know which parameters are lengths.
    """
    p = obj.parameters.itemByName(name)
    if p is None:
        raise KeyError(f"no parameter {name!r}")
    try:
        if isinstance(value, dict):
            p.expression = value["expression"]
        else:
            p.value.value = value
    except RuntimeError as e:
        raise RuntimeError(f"setting {name} = {value!r}: {e}") from e


def set_shaft_and_holder_mode(op_input, mode):
    """Set the shaft and holder mode tp-rs's collision response maps to
    (`operations.SHAFT_AND_HOLDER_MODES`) where the strategy offers it; elsewhere Fusion keeps
    its own. Without the check Fusion's adaptive and scallop run the holder through the part."""
    param = op_input.parameters.itemByName("shaftAndHolderMode")
    if mode is None or param is None:
        return
    _, _, values = adsk.cam.ChoiceParameterValue.cast(param.value).getChoices()
    if mode in values:
        set_parameter(op_input, "shaftAndHolderMode", {"expression": mode})


def append_cad_objects(obj, name, entities):
    v = obj.parameters.itemByName(name).value
    v.value = list(v.value) + list(entities)


# --- setups -----------------------------------------------------------------


def create_setup(cam, spec, stock, part, geometry, own_stock=False):
    """A setup with its WCS at the setup's tool frame, where every height the export states is
    measured; the first holds the initial stock, every later one what the setups before it left.
    `stock` is None for what the setups before it left, or a box (`initial_stock`); with
    `own_stock` the stock is left as Fusion makes it, for the user's (`stated.choose_stock`).
    """
    setup_input = cam.setups.createInput(adsk.cam.OperationTypes.MillingOperation)
    setup_input.name = spec["name"]
    setup_input.models = [part]
    setup = cam.setups.add(setup_input)
    statement.mark(setup)
    if own_stock:
        pass
    elif stock is None:
        continue_stock(setup)
    else:
        set_box_stock(setup, stock, geometry)
    set_wcs(setup, spec["wcs"], geometry)
    return setup


def create_lathe_setup(cam, spec, job, part, geometry, first):
    """A turning setup for one lathe setup: its WCS on the turning axis, Z away from the chuck;
    the first holds the initial stock's cylinder, a later one what the setup before it left;
    and the chuck's jaws where the setup grips."""
    setup_input = cam.setups.createInput(adsk.cam.OperationTypes.TurningOperation)
    setup_input.name = spec["name"]
    setup_input.models = [part]
    setup = cam.setups.add(setup_input)
    t = job["turning"]
    if first:
        z_min, z_max, radius = turning.stock_cylinder(job)
        body = adsk.fusion.TemporaryBRepManager.get().createCylinderOrCone(
            point(turning.place(t, z_min)), radius * CM_PER_MM,
            point(turning.place(t, z_max)), radius * CM_PER_MM,
        )
        set_solid_stock(setup, body, geometry)
    else:
        continue_stock(setup)
    wcs = turning.wcs(t, spec)
    set_wcs(setup, wcs, geometry, origin_param="wcs_origin_turning")
    # A turning setup reads its Z line's way its own way: flip it where it disagrees.
    z = setup.workCoordinateSystem.getAsCoordinateSystem()[3]
    if z.dotProduct(vector(wcs["z_axis"])) < 0:
        set_parameter(setup, "wcs_orientation_flipZ", True)
    # The jaws' front face, where the setup grips, on the gripped diameter.
    sketch = Sketcher(geometry.component, "chuck front")
    [front] = sketch.points([turning.place(t, turning.chuck_front(spec), spec["grip"]["diameter"] / 2)])
    sketch.done()
    try:
        set_parameter(setup, "chuckFront_mode", {"expression": "'selection front'"})
        append_cad_objects(setup, "chuckFront_ref", in_context([front], geometry))
        set_parameter(setup, "chuckFront_offset", {"expression": "0 mm"})
    except (RuntimeError, KeyError, AttributeError) as e:
        print(f"tp-rs: {spec['name']}: the chuck stays where Fusion puts it: {e}")
    return setup


def setup_frame(setup):
    """A setup's WCS as it stands, `{origin, x_axis, z_axis}` in part mm, as the root assembly
    sees it. Fusion's CAM states it in mm, not the design's cm, whatever units the document
    shows (2706.1.17: a 40 × 30 × 20 mm block's default WCS origin reads 20, 15, 21 in a document
    showing inches)."""
    origin, x, _, z = setup.workCoordinateSystem.getAsCoordinateSystem()
    return {
        "origin": [origin.x, origin.y, origin.z],
        "x_axis": unit(x),
        "z_axis": unit(z),
    }


def unit(v):
    length = v.length
    return [v.x / length, v.y / length, v.z / length]


def cam_of(design):
    """The design's CAM product, or None for a document never shown in Manufacture, which has no
    setups."""
    try:
        return adsk.cam.CAM.cast(design.parentDocument.products.itemByProductType("CAMProductType"))
    except RuntimeError:
        return None


def body_setups(body):
    """The setups a user may state for a calculation of `body`: the milling setups whose model
    holds it, in the order the browser lists them, but for those suppressed."""
    design = body.parentComponent.parentDesign
    cam = cam_of(design)
    if cam is None:
        return []
    wanted = body_key(body, design)
    return [
        setup
        for setup in cam.setups
        if setup.operationType == adsk.cam.OperationTypes.MillingOperation
        and not setup.isSuppressed
        and any(holds(model, wanted, design) for model in items(setup.models))
    ]


def body_key(body, design):
    """What tells a body apart in the design: its token in its component, and the occurrences it
    is seen through from the design's root (`design_path`), as two of one component's are."""
    return (body.nativeObject or body).entityToken, design_path(body.assemblyContext, design)


def design_path(occurrence, design):
    """The names of the occurrences `occurrence` stands in from the design's root, itself last;
    none for the root. Manufacture shows a setup's model through occurrences of its own, "CAM
    Component:1" and one named for the document (2706.1.17: "CAM Component:1+(Unsaved):1" for a
    body in the root), which this leaves out."""
    parts = occurrence.fullPathName.split("+") if occurrence else []
    tops = {occ.name for occ in design.rootComponent.occurrences}
    while parts and parts[0] not in tops:
        parts.pop(0)
    return tuple(parts)


def holds(model, wanted, design):
    """Whether a setup's model, a body or an occurrence, holds the body `body_key` gave `wanted`."""
    body = adsk.fusion.BRepBody.cast(model)
    if body:
        return body_key(body, design) == wanted
    occ = adsk.fusion.Occurrence.cast(model)
    if occ:
        # Its bodies are seen through it, so their keys carry its path.
        return any(body_key(b, design) == wanted for b in step.occurrence_bodies(occ))
    return False


def items(collection):
    return [collection.item(i) for i in range(collection.count)]


def set_box_stock(setup, stock, geometry):
    m = frame_matrix(stock["frame"])
    size = [s * CM_PER_MM for s in stock["size"]]
    # Frame origin is the box's min corner; a bounding box is placed by its center.
    center = adsk.core.Point3D.create(size[0] / 2, size[1] / 2, size[2] / 2)
    center.transformBy(m)
    x, y, _ = m.getAsCoordinateSystem()[1:]
    obb = adsk.core.OrientedBoundingBox3D.create(center, x, y, size[0], size[1], size[2])
    set_solid_stock(setup, adsk.fusion.TemporaryBRepManager.get().createBox(obb), geometry)


def set_solid_stock(setup, body, geometry):
    """The setup's stock as `body`, a temporary body added to its helper geometry. It is selected
    by that occurrence, not the body: in a parametric design, a selected body drops out of the
    selection on leaving the Manufacture workspace and coming back, and the setup errors."""
    add_body(geometry.component, body).name = "initial stock"
    set_parameter(setup, "job_stockMode", {"expression": "'solid'"})
    setup.parameters.itemByName("job_stockSolid").value.value = [geometry]


def add_body(component, body):
    """Add a temporary body to `component`; a parametric design takes it only inside a base
    feature. Answers the body as the component holds it: what `add` answers there is not it once
    the feature's edit finishes."""
    if component.parentDesign.designType == adsk.fusion.DesignTypes.DirectDesignType:
        return component.bRepBodies.add(body)
    pause_sketch_batch()
    feature = component.features.baseFeatures.add()
    feature.startEdit()
    try:
        component.bRepBodies.add(body, feature)
    finally:
        feature.finishEdit()
    return component.bRepBodies.item(component.bRepBodies.count - 1)


def continue_stock(setup):
    """The setup's stock as what the setups before it left."""
    set_parameter(setup, "job_continueMachining", True)
    set_parameter(setup, "job_stockMode", {"expression": "'previoussetup'"})


def set_wcs(setup, wcs, geometry, origin_param="wcs_origin_mode"):
    """Orient the WCS by construction lines along its axes and place its origin at a sketch
    point. A turning setup chooses its origin by its own parameter, `wcs_origin_turning`."""
    z_line, x_line = axis_lines(geometry, wcs, "WCS")
    set_parameter(setup, "wcs_orientation_mode", {"expression": "'axesZX'"})
    set_parameter(setup, "wcs_orientation_flipX", False)
    set_parameter(setup, "wcs_orientation_flipZ", False)
    append_cad_objects(setup, "wcs_orientation_axisZ", in_context([z_line], geometry))
    append_cad_objects(setup, "wcs_orientation_axisX", in_context([x_line], geometry))
    set_parameter(setup, origin_param, {"expression": "'point'"})
    append_cad_objects(setup, "wcs_origin_point", in_context([z_line.startSketchPoint], geometry))


def axis_lines(geometry, wcs, name):
    """Fixed construction lines along a frame's Z and X from its origin, drawn into `geometry` in
    the sketch `name`: what a WCS or a tool orientation selects."""
    sketch = Sketcher(geometry.component, name)
    origin = wcs["origin"]
    z_end = [o + 10 * a for o, a in zip(origin, wcs["z_axis"])]
    x_end = [o + 10 * a for o, a in zip(origin, wcs["x_axis"])]
    z_line = sketch.polyline([origin, z_end], closed=False)[0]
    x_line = sketch.polyline([origin, x_end], closed=False)[0]
    for line in (z_line, x_line):
        line.isConstruction = True
        line.isFixed = True
    sketch.done()
    return z_line, x_line


# An operation's tool orientation by lines along its Z and X, from a point: set on its input, the
# lines and point selected once it exists (`orient`). The origin's choice, unconfirmed on Fusion,
# is read back.
TOOL_ORIENTATION = {
    "overrideToolView": True,
    "view_orientation_mode": {"expression": "'axesZX'"},
    "view_origin_mode": {"expression": "'point'"},
}
# What an operation in a tool orientation of its own says of it in the summary.
ORIENTED = "tool orientation of its tool frame, with heights along that axis"


def tool_orientations(setup_spec, geometry):
    """The tool orientation of each pass of a milling setup in a frame of its own
    (`plan.has_own_frame`) that Fusion is to make operations of, by its index: `orient`'s lines
    along its frame, drawn into `geometry` once per frame, and the geometry."""
    lines = {}
    out = {}
    for k, p in enumerate(setup_spec["passes"]):
        if "failed" in p or not plan.has_own_frame(p, setup_spec["wcs"]):
            continue
        key = json.dumps(p["frame"], sort_keys=True)
        if key not in lines:
            name = f"{plan.direction_name(p['frame']['z_axis'])} tool orientation"
            lines[key] = (*axis_lines(geometry, p["frame"], name), geometry)
        out[k] = lines[key]
    return out


def try_set(obj, values, notes):
    """Set `values` as `set_parameter` does, noting in `notes` each one `obj` lacks or refuses, or,
    for an expression, leaves otherwise, rather than raising."""
    for name, value in values.items():
        try:
            set_parameter(obj, name, value)
        except (KeyError, RuntimeError) as e:
            notes.append(str(e.args[0]))
            continue
        kept = obj.parameters.itemByName(name).expression
        if isinstance(value, dict) and kept != value["expression"]:
            notes.append(f"{name} stays {kept}, not {value['expression']}")


def orient(op, z_line, x_line, geometry, notes):
    """Select the tool orientation of an operation made with `TOOL_ORIENTATION`: `axis_lines`'
    lines in `geometry`, unflipped, its origin where they start. Each parameter the operation
    lacks or refuses is noted in `notes`."""
    try_set(op, {"view_orientation_flipZ": False, "view_orientation_flipX": False}, notes)
    for name, entity in (
        ("view_orientation_axisZ", z_line),
        ("view_orientation_axisX", x_line),
        ("view_origin_point", z_line.startSketchPoint),
    ):
        if op.parameters.itemByName(name) is None:
            notes.append(f"no parameter {name!r}")
            continue
        try:
            append_cad_objects(op, name, in_context([entity], geometry))
        except RuntimeError as e:
            notes.append(f"selecting {name}: {e}")


# --- operations ---------------------------------------------------------------


def prepare(spec, translate, tools, tool_name, geometry):
    """What `create_operations` makes of one pass or turning action, its geometry drawn into
    `geometry` before any operation exists (see `populate`): `(drawn, unmapped)`, each Fusion
    operation `translate()` makes of it with what it selects drawn, or why there is none."""
    # A pass tp-rs failed or refused is not rebuilt, however far its plan got: what it refused
    # for (a shaft into the part, stock it cannot clear) the rebuilt operation would do.
    if "failed" in spec:
        return [], None
    if tools.get(spec["tool"]) is None:
        return [], f"no Fusion tool for {tool_name!r}"
    try:
        fusion_ops = translate()
    except operations.Unmapped as e:
        return [], str(e)
    drawn = []
    sketches = geometry.component.sketches
    # Where a pass's operations select the one thing it is drawn once and each selects it: drawn
    # per operation, a floor pass made as a flat per level drew its 13 contours 273 times, and
    # four such passes were 12,000 of an import's 15,000 sketch curves (2706.1.14).
    shared = {}
    for fop in fusion_ops:
        restated = operations.restate_heights(fop.optional, spec.get("references", {}))
        before = sketches.count
        key = id(fop.selection)
        try:
            selection = shared[key] if key in shared else draw(
                fop.selection, geometry, fop.name, spec.get("arc_fit_tolerance")
            )
            points = height_points(restated, geometry, fop.name)
        except Exception as e:
            # What it drew goes with it; what an earlier operation drew, and others select, stays.
            for i in reversed(range(before, sketches.count)):
                sketches.item(i).deleteMe()
            drawn.append(Drawn(fop, restated, None, {}, refusal(e)))
            continue
        shared[key] = selection
        drawn.append(Drawn(fop, restated, selection, points))
    return drawn, None


@dataclass
class Drawn:
    """A Fusion operation to make, with what `draw` drew for its selection and `height_points`
    for the heights `operations.restate_heights` restates (`restated`); or why Fusion would not
    draw them (`refusal`)."""

    fop: operations.FusionOp
    restated: dict
    selection: list | None
    points: dict
    refusal: str | None = None


def draw(selection, geometry, name, tolerance=None):
    """The sketches a selection of curves or points selects, drawn into `geometry`: per chain, its
    curves as the root assembly sees them and whether its first runs against it (see
    `Sketcher.chain`), its polylines fitted within `tolerance`, the pass's arc fit, which tp-rs
    allows its own toolpath; or the points. None for a selection of faces, which draws nothing."""
    if selection is None:
        return None
    if selection["kind"] == "curves":
        # One sketch per chain: a chain selection takes in every curve of its sketch.
        chains = []
        for i, c in enumerate(selection["chains"]):
            pieces = c["pieces"]
            if tolerance:
                # Each sketch entity costs more by the entities already in the design (a line
                # 0.84 ms in an empty one, 16.6 ms beside 9000 others, 2706.1.17), so a polyline
                # goes in as the fewer lines and arcs it fits. A fixed spline of degree 1 would be
                # fewer still, but Fusion machines it otherwise than the polyline it is.
                pieces = [
                    fit
                    for q in pieces
                    for fit in (plan.fitted(q["polyline"], tolerance) if "polyline" in q else [q])
                ]
            sketch = Sketcher(geometry.component, f"{name} {i + 1}")
            curves = sketch.chain(pieces, c["closed"])
            sketch.done()
            chains.append((in_context(curves, geometry), sketch.against))
        return chains
    if selection["kind"] == "points":
        sketch = Sketcher(geometry.component, name)
        pts = sketch.points(selection["points"])
        sketch.done()
        return in_context(pts, geometry)
    return None


def create_operations(setup, spec, prepared, tools, part, sheets, created, row, preset_of=None, orientation=None):
    """Makes the Fusion operations `prepare` drew for one pass or turning action, reporting them in
    its row. `preset_of(tool, strategy)`, where given, makes the preset carrying their feeds; a
    turning action states them as the operation's own parameters instead. `orientation`, where
    given, is `orient`'s lines and their geometry, each operation's tool orientation, said in its
    row's note with whatever of it Fusion would not take."""
    if "failed" in spec:
        note_failed(setup, spec, row)
        return
    drawn, unmapped = prepared
    if unmapped is not None:
        row["unmapped"] = unmapped
        note(setup, spec["name"], f"{spec['name']} has no Fusion operation: {unmapped}", row)
        return
    tool = tools[spec["tool"]]
    for d in drawn:
        fop = d.fop
        if d.refusal is not None:
            not_made(setup, fop.name, d.refusal, row)
            continue
        op = None
        notes = []
        try:
            op_input = setup.operations.createInput(fop.strategy)
            op_input.tool = tool
            op_input.displayName = fop.name
            if preset_of is not None:
                op_input.toolPreset = preset_of(op_input.tool, fop.strategy)
            for name, value in fop.parameters.items():
                set_parameter(op_input, name, value)
            set_present(op_input, fop.optional)
            restate_on_input(op_input, d.restated)
            set_shaft_and_holder_mode(op_input, fop.shaft_and_holder_mode)
            if orientation is not None:
                try_set(op_input, TOOL_ORIENTATION, notes)
            op = setup.operations.add(op_input)
            marked = statement.mark(op)
            if orientation is not None:
                orient(op, *orientation, notes)
            if fop.selection:
                select(op, fop.selection, d.selection, part, sheets)
            for name, value in fop.after_selection.items():
                set_parameter(op, name, value)
            heights = check_heights(op, d.restated, d.points, fop.name)
        except Exception as e:
            if op is not None:
                op.deleteMe()
            not_made(setup, fop.name, refusal(e), row)
            continue
        op_row = {"name": fop.name, "strategy": fop.strategy, **({} if marked else {"unmarked": True})}
        if heights:
            op_row["heights"] = heights
        if orientation is not None:
            op_row["note"] = "; not set: ".join([ORIENTED, ", ".join(notes)]) if notes else ORIENTED
        row["operations"].append(op_row)
        created.append((op, op_row))


def set_present(obj, params):
    """Set those of `params` that `obj` has: not every strategy has every height, nor every
    parameter `FusionOp.optional` holds."""
    for name, value in params.items():
        if obj.parameters.itemByName(name) is not None:
            set_parameter(obj, name, value)


def restate_on_input(op_input, restated):
    """The heights `operations.restate_heights` restates, set on the operation's input, as a
    parameter set on the operation costs it 0.14 s (Chronicle3). One the input refuses stays WCS z,
    and `check_heights` tries it again on the operation."""
    for height, (z, reference) in restated.items():
        try:
            set_present(op_input, operations.from_reference(height, z, reference))
        except RuntimeError:
            set_present(op_input, operations.from_wcs(height, z))


def height_points(restated, geometry, name):
    """The sketch points the heights restated from a feature's point measure from, drawn for the
    operation `name`, by the point: those of every height restated, as which of them the strategy
    has is known only once the operation exists."""
    points = sorted({tuple(r["point"]) for _, r in restated.values() if r["point"] is not None})
    if not points:
        return {}
    sketch = Sketcher(geometry.component, f"{name} heights")
    drawn = sketch.points(points)
    sketch.done()
    return dict(zip(points, in_context(drawn, geometry)))


def check_heights(op, restated, points, name):
    """Holds each height `operations.restate_heights` restated to its z where Fusion places the
    reference, reading it back, which costs nothing, and selects a feature's point among `points`
    (`height_points`): one Fusion places off tp-rs's z by a hair takes the offset that keeps its z,
    and one Fusion places elsewhere or will not take stays WCS z, with any restated height level
    with it. Answers each height's reference by name, or `wcs`, leaving out those the strategy
    does not have."""
    params = op.parameters
    present = {
        height: restating
        for height, restating in restated.items()
        if params.itemByName(f"{height}_mode") is not None and params.itemByName(f"{height}_value") is not None
    }
    out = {}
    for height, (z, reference) in present.items():
        reason = restate(op, height, z, reference, points)
        if reason is not None:
            print(f"tp-rs: {name}: {height} stays WCS z: {reason}")
        out[height] = reference["from"] if reason is None else "wcs"
    wcs_zs = {present[height][0] for height, state in out.items() if state == "wcs"}
    for height, (z, _) in present.items():
        if z in wcs_zs:
            set_present(op, operations.from_wcs(height, z))
            out[height] = "wcs"
    return out


def restate(op, height, z, reference, points):
    """Restates `height`, at WCS `z`, from `reference` on the operation: its mode where the input
    did not take it, a feature's point, and the offset that keeps its z where Fusion places the
    reference off tp-rs's z by a hair. Answers why not where it cannot, else `None`."""
    params = op.parameters
    try:
        wanted = operations.choice(operations.REFERENCE_MODES[reference["from"]])["expression"]
        if params.itemByName(f"{height}_mode").expression != wanted:
            set_parameter(op, f"{height}_mode", {"expression": wanted})
        if reference["point"] is not None and not list(params.itemByName(f"{height}_ref").value.value):
            params.itemByName(f"{height}_ref").value.value = [points[tuple(reference["point"])]]
        offset = params.itemByName(f"{height}_offset").value.value / CM_PER_MM
        fusion_z = height_z(op, height) - offset
        if not operations.places_alike(reference, fusion_z):
            return f"Fusion's {reference['from']} stands at {fusion_z:.6f}, tp-rs's at {reference['z']:.6f}"
        if not operations.lands_at(height_z(op, height), z):
            set_parameter(op, f"{height}_offset", operations.mm(operations.offset_from(z, fusion_z)))
        if not operations.lands_at(height_z(op, height), z):
            return f"from {reference['from']} it lands at {height_z(op, height):.6f}, not {z:.6f}"
    except (RuntimeError, AttributeError) as e:
        return str(e)
    return None


def height_z(op, height):
    """The WCS z Fusion places an operation's height at, mm."""
    return op.parameters.itemByName(f"{height}_value").value.value / CM_PER_MM


def note(setup, name, text, row):
    """A Manual NC comment, in the place of an operation that is not there or at the head of a setup
    nothing checked, saying why: it shows in the setup and posts as a comment."""
    op_input = setup.operations.createInput("manual")
    op_input.displayName = f"{name} (note)"
    set_parameter(op_input, "manualType", {"expression": "'comment'"})
    set_parameter(op_input, "comment", operations.text(text))
    marked = statement.mark(setup.operations.add(op_input))
    row["operations"].append({"name": op_input.displayName, "strategy": "manual", "note": text,
                              **({} if marked else {"unmarked": True})})


def not_made(setup, name, reason, row):
    """The note in the place of the operation `name` Fusion would not make, so that whatever it
    refuses of one operation, a parameter a Fusion version no longer has among them, costs that
    operation alone, and the rest of the job stays."""
    note(setup, name, f"{name} was not made in Fusion: {reason}", row)


def refusal(error):
    """Why Fusion would not make something, as `error` says; its traceback goes to the console,
    for whoever traces it."""
    print(f"tp-rs: {traceback.format_exc()}")
    return str(error.args[0]) if error.args else type(error).__name__


def note_failed(setup, spec, row):
    """The warning a failed pass leaves in the setup, in place of its operations."""
    note(setup, spec["name"], plan.failure_note(spec), row)


def import_cld(cam, setup, spec, wcs, tools, row, created):
    """A protected operation holding the pass's own toolpath, imported as Autodesk CLD and
    given the pass's tool, spindle and feeds."""
    if not spec.get("toolpath"):
        row.setdefault("cld", "no toolpath")
        return
    refusal = cld.refusal(spec, wcs)
    if refusal:
        row["cld"] = refusal
        return
    name = f"{spec['name']} (MW)"
    path = os.path.join(tempfile.mkdtemp(prefix="tp-cld-"), "pass.AutodeskCLD")
    with open(path, "w") as f:
        f.write(cld.write(name, spec, wcs))
    count = setup.operations.count
    options = cam.importManager.createAutodeskCLDImportOptions()
    options.fullFilename = path
    options.importObject = setup
    if not cam.importManager.execute(options) or setup.operations.count != count + 1:
        row["cld"] = "Fusion did not import it"
        return
    op = setup.operations.item(count)
    # An imported operation is protected; it takes edits only while unprotected.
    op.isProtected = False
    marked = statement.mark(op)
    tool = tools.get(spec["tool"])
    if tool is not None:
        op.tool = tool
    for param, expression in cld.feed_parameters(spec).items():
        op.parameters.itemByName(param).expression = expression
    op.isProtected = True
    op_row = {"name": name, "strategy": op.strategy, "isProtected": True, **({} if marked else {"unmarked": True})}
    _, varied = cld.feeds(spec)
    if varied:
        op_row["feeds"] = f"fastest kept where they vary: {', '.join(varied)}"
    row["operations"].append(op_row)
    created.append((op, op_row))


def select(op, selection, drawn, part, sheets):
    """Select on `op` what `selection` names: the curves or points `draw` drew for it (`drawn`),
    a sheet's faces, or the part's own."""
    param = op.parameters.itemByName(selection["param"])
    if selection["kind"] == "curves":
        curves = param.value.getCurveSelections()
        for c, (entities, against) in zip(selection["chains"], drawn):
            chain = curves.createNewChainSelection()
            chain.isOpen = not c["closed"]
            chain.isReverted = c.get("reversed", False) != against
            chain.inputGeometry = entities
        param.value.applyCurveSelections(curves)
    elif selection["kind"] == "sheet":
        # Every face of the sheet: the faces a pass machines, needing none of the part's to
        # match them (tp-rs ACTION_PLAN.md, B-rep or mesh).
        curves = param.value.getCurveSelections()
        contour = curves.createNewFaceContourSelection()
        contour.inputGeometry = sheets.faces(selection["step"])
        param.value.applyCurveSelections(curves)
    elif selection["kind"] == "sheet_faces":
        # The sheet's faces themselves, for a parameter taking faces rather than a contour.
        param.value.value = sheets.faces(selection["step"])
    elif selection["kind"] == "cylinders":
        # The part's cylinders through the given points, or as near as the selection allows:
        # the holes or studs a thread goes on.
        tolerance = selection.get("tolerance", FACE_TOL_MM)
        faces = []
        for p in selection["points"]:
            face = cylinder_at(part, p, tolerance)
            if face not in faces:
                faces.append(face)
        param.value.value = faces
    elif selection["kind"] == "points":
        param.value.value = drawn
    else:
        raise ValueError(f"unknown selection kind {selection['kind']!r}")


# --- toolpath preview -----------------------------------------------------------

CUTTING = (40, 110, 230)
LINKING = (230, 60, 40)


def preview_prefix(setup):
    """What the ids of a setup's previews start with: its id, which no other setup's shares as its
    name may."""
    return f"{PREVIEW_PREFIX}{setup.operationId}: "


def preview_toolpath(component, setup, spec):
    """Draw the pass's calculated toolpath as custom graphics.

    Custom graphics are not saved with the document; they are a preview to hold
    Fusion's toolpath against while the session lasts. It starts hidden; `follow_selection`
    shows it while its operation or setup is selected.
    """
    group = component.customGraphicsGroups.add()
    group.id = f"{preview_prefix(setup)}{setup.name} {spec['name']}"
    group.isVisible = False
    for run in spec.get("toolpath", []):
        pts = run["points"]
        if len(pts) < 2:
            continue
        coords = [c * CM_PER_MM for p in pts for c in p]
        cg_coords = adsk.fusion.CustomGraphicsCoordinates.create(coords)
        lines = group.addLines(cg_coords, [], True)
        r, g, b = LINKING if run["rapid"] else CUTTING
        lines.color = adsk.fusion.CustomGraphicsSolidColorEffect.create(
            adsk.core.Color.create(r, g, b, 255)
        )
    return group


class _PreviewFollower(adsk.core.ActiveSelectionEventHandler):
    """Shows the previews of the selected setups and operations, and hides the rest."""

    def __init__(self, previews):
        super().__init__()
        self.previews = previews

    def notify(self, args):
        try:
            shown = set()
            for selection in args.currentSelection:
                selected = adsk.cam.OperationBase.cast(selection.entity)
                if selected is not None:
                    shown.update(id(g) for g in self.previews.get(selected.operationId, []))
            for groups in self.previews.values():
                for group in groups:
                    if group.isValid:
                        group.isVisible = id(group) in shown
            app.activeViewport.refresh()
        except Exception as e:
            print(f"tp-rs preview: {e}")


def follow_selection(previews):
    """Show each preview only while its operation or setup is selected.

    The handler is kept on `sys`, not this module, since a reload of tp_import drops the
    module but must still find and replace the previous document's handler.
    """
    event = app.userInterface.activeSelectionChanged
    old = getattr(sys, "_tp_preview_follower", None)
    if old is not None:
        event.remove(old)
    follower = _PreviewFollower(previews)
    event.add(follower)
    sys._tp_preview_follower = follower
