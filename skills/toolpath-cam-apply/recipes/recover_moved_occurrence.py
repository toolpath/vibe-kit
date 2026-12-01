"""Recover after the part was moved, re-placed or edited since capture.

Run pinned to the document, inside its job workspace:

    camkit run --document HANDLE recover_moved_occurrence.py [--measure-op ID]
    camkit run --document HANDLE recover_moved_occurrence.py --setup 0

Re-captures the target (a local STEP export when it changed), then shows which
kit edits were made against an earlier capture and which shop inputs must be
measured again, with the reasons. ``--measure-op`` reads the WCS and stock of
an existing Fusion setup (any operation id in it) as measured values; they
apply only where shop.toml has none. ``--setup`` re-previews that plan setup.

Engine: reuse only. A moved or edited part usually has a new capture, so its
analysis and plan are new work: the run then stops with ``would_spend`` and
says what is metered. Nothing is written to Fusion; earlier kit operations are
kept as they are.
"""

from __future__ import annotations

import argparse
import sys

from camkit import Workspace
from camkit.engine import LibraryRef, Plan
from camkit.errors import CamKitError, InvalidInput
from camkit.geometry import Vec3
from camkit.ids import ToolLibraryId
from camkit.workspace import Capture, JobShop, ShopOverrides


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
    if e.code == "would_spend":
        print(
            "The capture changed, so the recorded analysis and plan no longer "
            "apply. Re-planning it is METERED: 1 analysis and 1 plan (2 with the "
            "top-first alternative). Ask the user, then run toolpath-cam-plan's "
            "plan_top_first.py and preview again.",
            file=sys.stderr,
        )
    return e.exit_code


def fmt(v: Vec3) -> str:
    return "(" + ", ".join(f"{c:.4g}" for c in v) + ")"


def changes(job: Workspace, cid: int, new: Capture) -> str:
    """Why capture ``cid`` differs from ``new``."""
    old = job.state.capture(cid)
    reasons: list[str] = []
    if old.occurrence_path != new.occurrence_path:
        reasons.append(f"occurrence {old.occurrence_path!r} -> {new.occurrence_path!r}")
    if old.body_revision != new.body_revision:
        reasons.append(f"body revision {old.body_revision} -> {new.body_revision}")
    rotation, translation = old.placement.max_difference(new.placement)
    if rotation > 1e-6 or translation > 1e-4:
        reasons.append(f"placement moved {translation:.4g} mm, rotation {rotation:.3g}")
    if old.document_version != new.document_version:
        reasons.append("document version changed")
    return "; ".join(reasons) or "same body and placement (re-exported)"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", help="occurrence path ('' = root)")
    parser.add_argument("--measure-op", type=int, help="operation id in a setup")
    parser.add_argument("--setup", type=int, help="re-preview this plan setup")
    parser.add_argument(
        "--plan",
        metavar="PLAN",
        help="plan id (or top-only, top-first, free); default: the one recorded",
    )
    parser.add_argument("--library-id", help="reuse a plan made with this upload")
    parser.add_argument("--limit", type=int, default=10, help="rows per list")
    args = parser.parse_args(argv)
    measure_op: int | None = args.measure_op
    setup_idx: int | None = args.setup
    limit: int = args.limit

    try:
        with Workspace.active(reuse_only=True) as job:
            source = job.capture_selected_component(args.target)
            print(source.summary())
            stale: dict[int, list[str]] = {}
            for r in job.state.mutations(workspace_id=job.workspace_id):
                if r.capture_id is not None and r.capture_id != source.capture_id:
                    stale.setdefault(r.capture_id, []).append(
                        f"{r.key.plan_id} setup {r.key.setup_idx} "
                        f"{r.key.pass_key or 'setup'} ({r.state})"
                    )
            for cid, edits in stale.items():
                why = changes(job, cid, source)
                print(f"{len(edits)} kit edit(s) bound to capture {cid}: {why}")
                print("\n".join(f"  {e}" for e in edits[:limit]))
            if stale:
                print(
                    "Their WCS, stock and faces were bound to that capture. They are "
                    "kept as is; verify_job.py reads their current state."
                )

            measured: ShopOverrides | None = None
            if measure_op is not None:
                measured = job.measure_setup(source, measure_op)
                if measured.frame is not None:
                    f = measured.frame
                    print(
                        f"measured frame: origin {fmt(f.origin)} X {fmt(f.x_axis)} "
                        f"Z {fmt(f.z_axis)} (world mm)"
                    )
                if measured.stock is not None:
                    s = measured.stock
                    print(
                        f"measured stock: {fmt(s.lower_mm)}..{fmt(s.upper_mm)} mm "
                        "in the setup frame"
                    )
            shop = job.shop_inputs(source, measured=measured)
            print(shop.summary(limit))
            for name, why in shop.remeasure.items():
                print(f"remeasure {name}: {why}")
            if shop.remeasure:
                print(
                    "Ask the user for the new values (or a Fusion setup to measure) "
                    f"and update {shop.path} with their OK. No preview was made."
                )
                return 2
            if setup_idx is None:
                print("Pass --setup N to preview a recorded plan on this capture.")
                return 0
            plan = recorded_plan(job, source, shop, args.plan, args.library_id)
            if not 0 <= setup_idx < len(plan.setups):
                raise InvalidInput(
                    "unknown_setup", f"Plan {plan.plan_id} has no setup {setup_idx}"
                )
            preview = job.preview(source, plan.setups[setup_idx], plan=plan, shop=shop)
            print(preview.summary(limit))
    except CamKitError as e:
        return report_error(e)
    print("\nPreview only: nothing was written to Fusion.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
