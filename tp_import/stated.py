"""The setups a person states for a load, and what the kit marks as its own, without Fusion: the
statement checked whole before anything changes (`check`), a setup's coordinate system held
against the one it was meant to have, the stock a setup selects, and the frame that keeps a copied
body where it stood. `loader` and `fusion` hand these the objects they read from Fusion; nothing
here imports `adsk`, so `fusion_run.py` checks a statement before sending it.

A statement is a list of setups, each a dict:

    direction  [x, y, z], required: the plan setup it is, matched by its tool axis
    name       the Fusion setup's name; required unless `setup` is given
    wcs        {origin (mm), x_axis, z_axis}: the frame a setup made takes; default the plan's
    setup      the name of an existing Fusion setup to fill, in place of making one
    stock      a body path as `look` prints it, or "previous" (what the setup before left)
    fixtures   a list of occurrence paths
"""

import math

from . import plan

KEYS = ("direction", "name", "wcs", "setup", "stock", "fixtures")
WCS_KEYS = ("origin", "x_axis", "z_axis")
PREVIOUS = "previous"
# How far a setup's coordinate system may read from the one it was meant to have: its origin, mm,
# and each unit axis.
ORIGIN_TOL_MM = 1e-3
AXIS_TOL = 1e-6
# Fusion's WCS orientation modes whose frame its API reads back as set: by axes, or by a
# coordinate system. Model orientation with a flip reads back unflipped (Fusion 2707.1.23).
TRUSTED_WCS_PREFIXES = ("axes",)
TRUSTED_WCS_MODES = ("coordinateSystem", "cSys", "csys")
UNTRUSTED_WCS = ("the setup's WCS is set by model orientation, which Fusion does not report reliably; restate it "
                 "with axes or let the load make the setup")

# The attribute group marking what the kit made, the name marking a setup or an operation an
# import made, and the one marking a body copied from a linked design, valued with its source.
ATTRIBUTES = "Toolpath"
MADE = "made"
COPY_OF = "copyOf"


def vector(value, what, problems, unit=True):
    """`value` as three floats, made unit where `unit`; None, with the problem noted, where it is
    not three finite numbers or is of no length."""
    if (not isinstance(value, (list, tuple)) or len(value) != 3
            or not all(isinstance(c, (int, float)) and not isinstance(c, bool) and math.isfinite(c) for c in value)):
        problems.append(f"{what} is not three numbers: {value!r}")
        return None
    v = [float(c) for c in value]
    if not unit:
        return v
    length = math.hypot(*v)
    if length == 0:
        problems.append(f"{what} has no length")
        return None
    return [c / length for c in v]


def text(value, what, problems):
    if not isinstance(value, str) or not value.strip():
        problems.append(f"{what} is not a name: {value!r}")
        return None
    return value.strip()


def frame(value, where, problems):
    """A stated WCS, its axes made unit; None, with its problems noted, where it is not one."""
    if not isinstance(value, dict):
        problems.append(f"{where}: wcs is not {{origin, x_axis, z_axis}}: {value!r}")
        return None
    extra = sorted(set(value) - set(WCS_KEYS))
    missing = [k for k in WCS_KEYS if k not in value]
    if extra or missing:
        said = ([f"unknown {', '.join(extra)}"] if extra else []) + ([f"no {', '.join(missing)}"] if missing else [])
        problems.append(f"{where}: wcs has {' and '.join(said)}")
        return None
    origin = vector(value["origin"], f"{where}: wcs origin", problems, unit=False)
    x = vector(value["x_axis"], f"{where}: wcs x_axis", problems)
    z = vector(value["z_axis"], f"{where}: wcs z_axis", problems)
    if None in (origin, x, z):
        return None
    if abs(plan.dot(x, z)) > AXIS_TOL:
        problems.append(f"{where}: wcs x_axis {value['x_axis']} is not square to its z_axis {value['z_axis']}")
        return None
    return {"origin": origin, "x_axis": x, "z_axis": z}


def check(entries, job_setups, holds=None):
    """The statement `entries` checked against the export's setups (`job_setups`, the job's
    `setups`), every problem at once in one ValueError; with `holds`, the importer's refusal.
    Answers each entry ready for `fusion.populate`'s `stated`, but for what only Fusion can
    resolve: `{planned, name, wcs, frame_stated, check_wcs, setup, stock, fixtures, index}`,
    `planned` the plan setup's own direction, `index` its index in the export, `wcs` the frame a
    setup made takes (the stated one, else the plan's; None where an existing setup is filled),
    `frame_stated` whether the person stated it, `check_wcs` the frame a filled setup must read
    as (the stated one, or None), `setup` the name of the setup to fill or None, `stock` a body
    path, "previous" or None, `fixtures` paths or None. "previous" on the plan's first setup,
    with no turning before it, is refused: there is no earlier setup to continue from."""
    if entries and holds:
        plan.check_holds(holds, job_setups, stated=True)
    if not isinstance(entries, list):
        raise ValueError(f"setups is a list of {{direction, name, ...}}, not {type(entries).__name__}")
    milling = [(i, s) for i, s in enumerate(job_setups) if plan.is_milling(s)]
    first = milling[0][0] if milling and all(plan.is_milling(s) for s in job_setups[:milling[0][0]]) else None
    problems = []
    out = []
    taken = {}
    for k, entry in enumerate(entries):
        where = f"setups[{k}]"
        if not isinstance(entry, dict):
            problems.append(f"{where} is not a {{direction, name, ...}} object: {entry!r}")
            continue
        unknown = sorted(set(entry) - set(KEYS))
        if unknown:
            problems.append(f"{where} has unknown {', '.join(unknown)}: it takes {', '.join(KEYS)}")
        if "direction" not in entry:
            problems.append(f"{where} has no direction")
            direction = None
        else:
            direction = vector(entry["direction"], f"{where}: direction", problems)
        setup = text(entry["setup"], f"{where}: setup", problems) if entry.get("setup") is not None else None
        name = None
        if entry.get("name") is not None:
            name = text(entry["name"], f"{where}: name", problems)
        elif entry.get("setup") is None:
            problems.append(f"{where} has no name: name the setup to make, or the setup to fill with setup")
        wcs = frame(entry["wcs"], where, problems) if entry.get("wcs") is not None else None
        stock = text(entry["stock"], f"{where}: stock", problems) if entry.get("stock") is not None else None
        fixtures = None
        if entry.get("fixtures") is not None:
            if not isinstance(entry["fixtures"], list):
                problems.append(f"{where}: fixtures is not a list of occurrence paths: {entry['fixtures']!r}")
            else:
                fixtures = [text(f, f"{where}: fixture {j}", problems) for j, f in enumerate(entry["fixtures"])]
        if direction is None:
            continue
        found = next(((i, s) for i, s in milling if plan.same_axis(s["direction"], direction)), None)
        if found is None:
            planned = ", ".join(f"{plan.direction_name(s['direction'])} {s['direction']}" for _, s in milling)
            problems.append(f"{where}: the plan has no setup in direction {entry['direction']}; "
                            f"its milling setups are {planned or 'none'}")
            continue
        index, spec = found
        if index in taken:
            problems.append(f"{where} and setups[{taken[index]}] both state direction {entry['direction']}")
            continue
        taken[index] = k
        if wcs is not None and not plan.same_axis(wcs["z_axis"], spec["direction"]):
            problems.append(f"{where}: wcs z_axis {entry['wcs']['z_axis']} is not its direction {entry['direction']}")
        if stock == PREVIOUS and index == first:
            problems.append(f"{where}: stock \"previous\" on the plan's first setup: there is no earlier setup to "
                            "continue from")
        out.append({
            "index": index,
            "planned": spec["direction"],
            "name": name or setup,
            "wcs": None if setup is not None else wcs or spec["wcs"],
            "frame_stated": wcs is not None,
            "check_wcs": wcs if setup is not None else None,
            "setup": setup,
            "stock": stock,
            "fixtures": fixtures,
        })
    if problems:
        raise ValueError(f"the setups stated have {len(problems)} problem{'s' if len(problems) > 1 else ''}: "
                         + "; ".join(problems))
    return out


def frame_mismatch(name, actual, expected, withheld=True):
    """Why the setup `name`'s WCS as Fusion reads it (`actual`) is not the one it was meant to
    have (`expected`), both `{origin (mm), x_axis, z_axis}`; None where it is, its origin within
    `ORIGIN_TOL_MM` and each axis within `AXIS_TOL`. `withheld` says no operations were made in
    it (a frame the person stated); else that they were, in the frame Fusion has."""
    def unit(v):
        length = math.hypot(*v)
        return [c / length for c in v]

    off = math.dist(actual["origin"], expected["origin"]) > ORIGIN_TOL_MM or any(
        math.dist(unit(actual[k]), unit(expected[k])) > AXIS_TOL for k in ("x_axis", "z_axis"))
    if not off:
        return None

    def said(f):
        return ", ".join(f"{k.split('_')[0]} {[round(c, 6) for c in f[k]]}" for k in WCS_KEYS)

    then = ("so no operations were made in it. Check the setup's WCS in Fusion, then load again" if withheld else
            "and its operations were made all the same: check the setup's WCS in Fusion before using them")
    return f"setup '{name}': Fusion reads its WCS as {said(actual)}, not the {said(expected)} it was meant to have, {then}"


def setup_row(name, planned, made, frame, stock, fixtures, error=None, frame_note=None, stock_error=None):
    """A milling setup a load made or filled, as `fusion.populate`'s report lists it. `stock` is
    what was asked: on a setup made, None (what the setups before it left), a box or the user's
    solid; on one filled, None (its own, kept), "previous" or the user's solid; `stock_error` why
    it was not set. `fixtures` is None where none were stated, "selected", or why they were not
    set (`set_fixtures`). `error` is a stated frame Fusion reads otherwise, `frame_note` the
    plan's frame read otherwise (`frame_mismatch`)."""
    if made:
        said = "previous" if stock is None else "box" if isinstance(stock, dict) else "selected"
    else:
        said = "kept" if stock is None else PREVIOUS if isinstance(stock, str) else "selected"
    fixtures_said = fixtures if fixtures in (None, "selected") else {"error": fixtures}
    row = {"name": name, "planned": planned, ("made" if made else "filled"): True,
           "frame": {k: [round(c, 6) for c in frame[k]] for k in WCS_KEYS},
           "stock": {"error": stock_error} if stock_error else said,
           "fixtures": fixtures_said or ("none" if made else "kept")}
    changed = [] if made else (["stock"] if stock is not None and not stock_error else []) + (
        ["fixtures"] if fixtures == "selected" else [])
    if changed:
        row["changed"] = changed
    if frame_note:
        row["frameNote"] = frame_note
    if error:
        row["error"] = error
    return row


def row_errors(rows):
    """The sentences a load's result `error` gathers from its setup rows: a stated frame read
    otherwise, and stock or fixtures that were not set (`setup_row`)."""
    out = []
    for row in rows:
        if row.get("error"):
            out.append(row["error"])
        for key, what in (("stock", "stock"), ("fixtures", "fixtures")):
            if isinstance(row.get(key), dict) and row[key].get("error"):
                out.append(f"setup '{row['name']}': its {what} was not set and is as it was ({row[key]['error']}); "
                           "the operations were made: tell the person")
    return out


UNMARKED = ("Fusion did not accept the kit's mark on {} operations; a later load cannot tell them from yours.")


def unmarked(summary):
    """How many operations of an import's `summary` Fusion would not take the kit's mark on."""
    return sum(1 for row in summary for p in row["passes"] for op in p["operations"] if op.get("unmarked"))


def described(rows, said):
    """`setup_row`s with what the loader stated in place of "selected": `said` is a list of
    `(planned, stock, fixtures)`, the direction stated, its stock as the result names it, and its
    fixtures' paths."""
    out = []
    for row in rows:
        mine = next((s for s in said if plan.same_axis(s[0], row["planned"])), None)
        row = dict(row)
        if mine is not None and row["stock"] == "selected":
            row["stock"] = mine[1]
        if mine is not None and row["fixtures"] == "selected":
            row["fixtures"] = mine[2]
        out.append(row)
    return out


def trusted_wcs_mode(mode):
    """Whether a setup's WCS orientation mode (its bare value, as `assembly.bare_value` gives it)
    is one Fusion reads back as set (`TRUSTED_WCS_PREFIXES`, `TRUSTED_WCS_MODES`)."""
    return bool(mode) and (mode.startswith(TRUSTED_WCS_PREFIXES) or mode in TRUSTED_WCS_MODES)


def stock_selection(occurrence_path, other_solids):
    """How a setup selects a stock body: `("occurrence", None)` by the occurrence it is seen
    through (`occurrence_path`), as a body selected in a parametric design drops out of the
    selection on leaving Manufacture; else `("body", why)`, for a body in the root, which has no
    occurrence, or one whose occurrence holds `other_solids` solid bodies more, which selecting
    it would make stock too."""
    if occurrence_path is None:
        return "body", ("selected as a body: it is in the root, with no occurrence to select it by; in a parametric "
                        "design Fusion may drop it from the selection on leaving Manufacture, so check the setup's "
                        "stock there, or move the body into a component of its own")
    if other_solids:
        return "body", (f"selected as a body: its occurrence {occurrence_path} holds {other_solids} solid "
                        f"bod{'ies' if other_solids > 1 else 'y'} more, which selecting it would make stock too; "
                        "in a parametric design Fusion may drop it from the selection on leaving Manufacture")
    return "occurrence", None


def inverse_frame(origin, x, y, z):
    """The inverse of a rigid placement given as its origin and unit axes (an occurrence's
    transform as `getAsCoordinateSystem` reads it): what takes a point from the world into the
    occurrence's component. Answers `(origin, x, y, z)` likewise."""
    rows = (x, y, z)
    axes = [[r[i] for r in rows] for i in range(3)]
    return [-plan.dot(r, origin) for r in rows], axes[0], axes[1], axes[2]


def apply_frame(placement, p):
    """The point `p` placed by `(origin, x, y, z)`: origin + p.x x + p.y y + p.z z."""
    origin, x, y, z = placement
    return [o + p[0] * a + p[1] * b + p[2] * c for o, a, b, c in zip(origin, x, y, z)]


def attribute(entity, name):
    """The value of the kit's attribute `name` on `entity`, or None."""
    found = entity.attributes.itemByName(ATTRIBUTES, name)
    return None if found is None else found.value


def mark(entity):
    """Marks a setup or an operation as one an import made: whether Fusion took the mark. A
    refusal, raised or answered, is answered False and never raised: an operation without the
    mark is kept, and only a later load cannot tell it from the person's."""
    try:
        return entity.attributes.add(ATTRIBUTES, MADE, "import") is not None
    except Exception:
        return False


def is_made(entity):
    """Whether an import made `entity`, a setup or an operation, rather than the user."""
    return entity.attributes.itemByName(ATTRIBUTES, MADE) is not None


def all_operations(setup):
    """A setup's operations at any depth (its `allOperations`, as `loader.rows` reads a document's)."""
    return [setup.allOperations.item(i) for i in range(setup.allOperations.count)]


def own_operations(setup):
    """The names of the operations in `setup`, at any depth, that the kit did not make: the
    person's or an agent's own, which deleting the setup takes with it."""
    return [op.name for op in all_operations(setup) if not is_made(op)]


def clear_made(setup):
    """Deletes the operations earlier imports made in `setup`, at any depth (`all_operations`),
    leaving what the person made there, their folders and patterns too, emptied or not; the
    names deleted. An operation made before imports marked theirs (the kit before this change
    never loaded into a person's setup) is the person's."""
    deleted = []
    for child in all_operations(setup):
        if not is_made(child):
            continue
        name = child.name
        if not child.deleteMe():
            raise RuntimeError(f"Fusion did not delete {name} from {setup.name}")
        deleted.append(name)
    return deleted


def copy_of(bodies, source):
    """The body among `bodies` the kit copied from the part path `source`, or None."""
    return next((b for b in bodies if attribute(b, COPY_OF) == source), None)


FIXTURE_ON = "job_fixtureGroup"
FIXTURE_SELECTION = "job_fixture"


def set_fixtures(setup, occurrences):
    """Selects `occurrences` as the setup's fixtures, all or nothing: `FIXTURE_ON` turned on and
    `FIXTURE_SELECTION` selecting them (Fusion 2707.1.23). Both are looked up first; where either
    is missing, or Fusion raises or keeps fewer than were selected, both are put back as they were
    and the answer says why; else None."""
    on, selection = (setup.parameters.itemByName(n) for n in (FIXTURE_ON, FIXTURE_SELECTION))
    missing = [n for n, p in ((FIXTURE_ON, on), (FIXTURE_SELECTION, selection)) if p is None]
    if missing:
        return f"this Fusion's setup has no parameter {' or '.join(missing)}"
    wanted = list(occurrences)

    def apply():
        on.value.value = True
        selection.value.value = wanted
        kept = len(list(selection.value.value))
        if kept != len(wanted):
            raise ValueError(f"Fusion kept {kept} of the {len(wanted)} fixtures selected")

    return all_or_nothing(apply, [(selection, list(selection.value.value)), (on, on.value.value)])


def now(parameter):
    """A parameter's value as `all_or_nothing` holds it against the one before: a selection as a list."""
    value = parameter.value.value
    return value if isinstance(value, (bool, int, float, str)) or value is None else list(value)


STOCK_MODE = "job_stockMode"
STOCK_SOLID = "job_stockSolid"
CONTINUE = "job_continueMachining"


def choose_stock(setup, stock):
    """Sets the setup's stock, all or nothing: "previous" (what the setups before it left), or
    the solid `stock`, a body or an occurrence (`stock_selection`). Where Fusion raises, or
    selects nothing, the stock parameters are put back as they were and the answer says why;
    else None."""
    mode, solid, cont = (setup.parameters.itemByName(n) for n in (STOCK_MODE, STOCK_SOLID, CONTINUE))
    previous = isinstance(stock, str) and stock == PREVIOUS
    needed = (STOCK_MODE, mode), (CONTINUE, cont) if previous else (STOCK_SOLID, solid)
    missing = [n for n, p in needed if p is None]
    if missing:
        return f"this Fusion's setup has no parameter {' or '.join(missing)}"

    def apply():
        if previous:
            cont.value.value = True
            mode.expression = "'previoussetup'"
            return
        mode.expression = "'solid'"
        solid.value.value = [stock]
        if not list(solid.value.value):
            raise ValueError("Fusion did not keep the stock selected")

    before = [(p, list(p.value.value) if p is solid else p.value.value) for p in (solid, cont) if p is not None]
    return all_or_nothing(apply, [(mode, None)] + before, expressions={id(mode): mode.expression})


def all_or_nothing(apply, before, expressions=None):
    """`apply()`, or where it raises, each parameter of `before`, `(parameter, value)`, that
    `apply` changed put back (its expression where `expressions` holds one by its id) and why it
    failed in words; None where it did not. One left as it was is not written again: Fusion may
    refuse that write as it refused the first."""
    try:
        apply()
        return None
    except Exception as e:
        why = str(e) or type(e).__name__
    for parameter, value in before:
        try:
            if expressions and id(parameter) in expressions:
                if parameter.expression != expressions[id(parameter)]:
                    parameter.expression = expressions[id(parameter)]
            elif now(parameter) != value:
                parameter.value.value = value
        except Exception as e:
            why += f"; putting it back failed too: {e}"
    return why
