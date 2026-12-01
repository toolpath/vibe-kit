"""Preview, apply and generate every pass of a recorded plan in the active
Fusion document.

Run pinned to the document, inside its job workspace:

    camkit run --document HANDLE apply_setup.py [--plan PLAN_ID]
    camkit run --document HANDLE apply_setup.py --plan PLAN_ID --write
        [--setup N] [--passes KEY ...] [--hold 1,2,3,4:0,1,0]

Without --write it only previews: nothing is written to Fusion. --write
(after the user's go on that preview) builds it. --plan takes the id of the
plan the user approved (plan_top_first.py prints it), or top-only, top-first
or free to state that request again; without --plan the part's one recorded
plan is used, and with several it stops and lists them.

Engine: reuse only. The plan and its calculated toolpaths (the CAM export)
must already be recorded: toolpath-cam-plan's plan_top_first.py and
calculate_toolpaths.py make them. Otherwise the run stops with ``would_spend``
or ``toolpaths_required`` before anything metered is sent; a plan made before
directions were added to the part stops with ``plan_report_changed`` (plan
again). Reading a recorded export or the maps is unmetered.

Tools the plan takes from a Fusion library or file are not in the document
yet: the preview lists them as tools to add, and --write adds them to the
document library first (by GUID; no tool already there is changed). A design
with no Manufacture data yet (a part opened from STEP) gets it with --write.

Every pass of the CAM export becomes native Fusion operations through the
kit's executor (one setup per plan setup, all setups in plan order unless
--setup is given; each later setup continues from the stock the one before it
left). --hold SETUPS[:X,Y,Z] puts consecutive plan setups into one Fusion
setup (3+2), facing X,Y,Z (default: the first setup's direction), each tilted
setup's operations in a tool orientation of its own. With --write the ready
passes are built (an untested pass kind only with --allow-untested KIND),
generated and read back, then each operation Fusion flags gets its known fix,
one round (--no-fix skips it). Nothing is deleted and the Fusion document is
not saved.
"""

from __future__ import annotations

import argparse
import sys

from camkit import Workspace
from camkit.cam_export import CamExport
from camkit.engine import LibraryRef, Plan
from camkit.errors import CamKitError, InvalidInput
from camkit.geometry import Frame, Vec3
from camkit.ids import ToolLibraryId
from camkit.workspace import Capture, Hold, JobShop
from camkit.workspace.apply import ApplyResult, OnExisting
from camkit.workspace.preview import Override, Preview
from camkit.workspace.verify import GenerationReport


def recorded_plan(
    job: Workspace,
    source: Capture,
    shop: JobShop,
    which: str | None,
    library_id: str | None,
) -> Plan:
    """The plan the user approved, as recorded (never a new one): ``which`` is
    its id, or top-only, top-first or free; None takes the one recorded."""
    crib: LibraryRef | None = None
    if library_id is not None:
        row = job.state.library_snapshot(library_id)
        if row is None:
            raise InvalidInput("unknown_library", f"No snapshot of {library_id}")
        crib = LibraryRef(ToolLibraryId(library_id), row.digest, "recorded crib")
    report = job.engine.analyze(source.step)
    try:
        return job.select_plan(report, which, source=source, shop=shop, crib=crib)
    except CamKitError as e:
        older = [
            p
            for p in job.plans()
            if p.state == "succeeded" and p.report_id != str(report.report_id)
        ]
        if e.code == "would_spend" and older:
            raise InvalidInput(
                "plan_report_changed",
                "The part's analysis changed since its recorded plans (directions "
                "were added): plan again with toolpath-cam-plan, then calculate "
                "its toolpaths.",
            ) from e
        raise


def report_error(e: CamKitError) -> int:
    print(f"error [{e.code}]: {e.message}", file=sys.stderr)
    for choice in e.choices:
        print(
            "  - " + ", ".join(f"{k}={v}" for k, v in choice.items()), file=sys.stderr
        )
    return e.exit_code


def value(text: str) -> Override:
    """An --edit value: true/false, an integer, or an expression ('2.5 mm')."""
    if text.lower() in ("true", "false"):
        return text.lower() == "true"
    return int(text) if text.lstrip("-").isdigit() else text


def hold(text: str) -> Hold:
    """A --hold value: plan setups '1,2,3,4', optionally ':X,Y,Z' its facing."""
    setups, _, facing = text.partition(":")
    direction = None
    if facing:
        x, y, z = (float(c) for c in facing.split(","))
        direction = Vec3(x, y, z).normalized()
    return Hold(tuple(int(i) for i in setups.split(",")), direction)


def show_preview(preview: Preview, limit: int, values: bool) -> None:
    print(preview.summary(limit))
    for p in list(preview.passes)[:limit]:
        if p.evidence is not None:
            print("  " + p.evidence.summary(3).replace("\n", "\n  "))
        for op in p.operations if values else ():
            print(f"    values of {op.name} ({op.tool.line()}):")
            print("\n".join(f"      {x.line()}" for x in op.parameters))
            for d in op.divergence:
                print(f"      diverges from Engine: {d}")


def coverage(
    preview: Preview, result: ApplyResult | None, generated: GenerationReport | None
) -> None:
    print(f"\n== coverage of setup {preview.setup.setup_idx}: {len(preview)} pass(es)")
    for p in preview.passes:
        if not p.ready:
            print(f"  {p.name}: not applied: {p.status} ({p.code})")
            continue
        for op in p.operations:
            if result is None:
                status = "ready (preview, nothing written)"
            else:
                o = next((x for x in result if x.pass_key == op.pass_key), None)
                status = "not requested" if o is None else f"{o.status} ({o.code})"
                g = None if generated is None else generated.results.get(op.pass_key)
                if g is not None:
                    status += f", path {g.state}" + (" +warning" if g.warning else "")
                    if g.stock_cleared:
                        status += (
                            " (likely cleared on continued stock: check_motion.py)"
                        )
            print(f"  {p.name} -> {op.strategy}: {status}")


def run_setup(
    job: Workspace,
    source: Capture,
    plan: Plan,
    export: CamExport,
    idx: int,
    args: argparse.Namespace,
) -> Preview:
    frame: Frame | None = None
    if args.frame is not None:
        f = args.frame
        frame = Frame(Vec3(*f[0:3]), Vec3(*f[3:6]), Vec3(*f[6:9]))
    overrides: dict[str, dict[str, Override]] = {}
    for item in args.edit:
        target, _, assignment = str(item).partition(":")
        name, _, raw = assignment.partition("=")
        overrides.setdefault(target, {})[name] = value(raw)
    preview = job.preview(
        source,
        plan.setups[idx],
        plan=plan,
        cam_export=export,
        frame=frame,
        overrides=overrides,
        assume_independent=args.assume_independent,
        holds=[hold(h) for h in args.hold],
    )
    show_preview(preview, args.limit, args.values)
    if not args.write or not preview.ready:
        coverage(preview, None, None)
        print(
            "\nPreview only: nothing was written to Fusion."
            + (" With the user's go, rerun with --write." if preview.ready else "")
        )
        return preview
    wanted = set(args.passes or [])
    chosen = [
        op
        for op in preview.ready
        if not wanted or wanted & {op.signature, op.pass_name, op.action_id or ""}
    ]
    on_existing: OnExisting = "additional_setup" if args.additional_setup else "refuse"
    result = job.apply(
        chosen, on_existing=on_existing, allow_untested=args.allow_untested
    )
    print("\n" + result.summary(args.limit))
    fresh = any(o.status == "applied" for o in result)
    generated = None
    if result.applied and (fresh or args.regenerate):
        generated = job.generate_and_verify(result)
        print("\n" + generated.summary(args.limit))
        print(f"Generation failures: {len(generated.failures)}")
        if not args.no_fix:
            fixed = job.fix_flagged(generated, preview)
            if len(fixed):
                print("\n" + fixed.summary(args.limit))
    elif result.applied:
        print("\nNothing new was created; verify_job.py reads the path states.")
    coverage(preview, result, generated)
    return preview


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--setup", type=int, help="one plan setup (default: all)")
    parser.add_argument("--passes", nargs="+", help="signatures, names or action ids")
    parser.add_argument(
        "--write", action="store_true", help="build it in Fusion (else: preview)"
    )
    parser.add_argument("--values", action="store_true", help="print every value")
    parser.add_argument(
        "--plan",
        metavar="PLAN",
        help="plan id (or top-only, top-first, free); default: the one recorded",
    )
    parser.add_argument("--library-id", help="reuse a plan made with this upload")
    parser.add_argument("--target", help="occurrence path ('' = root)")
    parser.add_argument(
        "--frame", type=float, nargs=9, help="WCS origin, X, Z axes (world mm)"
    )
    parser.add_argument("--edit", action="append", default=[], help="PASS:name=value")
    parser.add_argument("--assume-independent", nargs="+", default=[])
    parser.add_argument("--allow-untested", nargs="+", default=[], help="pass kinds")
    parser.add_argument("--additional-setup", action="store_true")
    parser.add_argument(
        "--regenerate", action="store_true", help="generate already applied ones too"
    )
    parser.add_argument(
        "--hold",
        action="append",
        default=[],
        help="3+2: plan setups in one Fusion setup, SETUPS[:X,Y,Z]",
    )
    parser.add_argument(
        "--no-fix", action="store_true", help="leave flagged operations as made"
    )
    parser.add_argument("--limit", type=int, default=10, help="rows per list")
    args = parser.parse_args(argv)
    try:
        with Workspace.active(reuse_only=True) as job:
            source = job.capture_selected_component(args.target)
            print(source.summary())
            shop = job.shop_inputs(source)
            plan = recorded_plan(job, source, shop, args.plan, args.library_id)
            print(f"{plan!r} crib library {', '.join(plan.tool_library_ids)}")
            export = job.cam_export(plan)
            if export is None:
                raise CamKitError(
                    "toolpaths_required",
                    f"Plan {plan.plan_id} needs a toolpath calculation: metered. "
                    "Run toolpath-cam-plan's calculate_toolpaths.py with the user's "
                    "go, then rerun.",
                )
            if args.setup is not None and not 0 <= args.setup < len(plan.setups):
                raise InvalidInput(
                    "unknown_setup",
                    f"Plan {plan.plan_id} has {len(plan.setups)} setup(s): "
                    f"--setup 0..{len(plan.setups) - 1}",
                )
            setups = [args.setup] if args.setup is not None else range(len(plan.setups))
            done: set[int] = set()
            for idx in setups:
                if idx in done:
                    continue  # held with an earlier setup
                preview = run_setup(job, source, plan, export, idx, args)
                done.update(preview.setup.member_idxs)
    except CamKitError as e:
        return report_error(e)
    print(
        "\nA valid path shows only that Fusion generated it: no simulation, "
        "collision, fixture or programmer review. The Fusion document is not "
        "saved yet."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
