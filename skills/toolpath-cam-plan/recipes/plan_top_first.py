"""Plan the active Fusion part from the top first, then see what another setup buys.

Run pinned to the document, inside its job workspace:

    camkit run --document HANDLE --save-as plan_top_first.py - < plan_top_first.py
    camkit run --document HANDLE <saved path> [--go] [--target OCCURRENCE]

Without --go nothing metered is sent: recorded results are reused and printed,
and the first analysis or plan that would spend stops the run with what it
costs (exit 0). With --go (after the user agreed) it spends: one analysis and
one or two plans, each reused on later runs with the same capture and shop
inputs. The second plan is made when the top-only plan has shortfalls or
untouched regions (regions no action names). Stops before any Engine call if
shop inputs are missing or the tool library cannot be read. The tool crib is
shop.toml's [library] when set, else the document's own tool library (a part
opened from STEP has none: set [library]; tool_libraries.py lists them). Each
plan prints its id: ask the user which plan they approve and pass that id as
--plan to calculate_toolpaths.py, apply_setup.py and check_motion.py.
Planning only: nothing is written to Fusion.
"""

from __future__ import annotations

import argparse
import sys

from camkit import Workspace
from camkit.engine import CacheStatus, Plan
from camkit.errors import CamKitError
from camkit.workspace import JobShop
from camkit.workspace.checks import machine_limit_findings


def report_error(e: CamKitError) -> int:
    print(f"error [{e.code}]: {e.message}", file=sys.stderr)
    for choice in e.choices:
        print(
            "  - " + ", ".join(f"{k}={v}" for k, v in choice.items()), file=sys.stderr
        )
    return e.exit_code


def needs_go(status: CacheStatus, cost: str) -> bool:
    """Print the status; True when going on would spend (and --go is absent)."""
    print(status.summary())
    if status.metered:
        print(
            f"\nMETERED next: {cost}. Nothing was spent. Tell the user, and with "
            "their go rerun with --go."
        )
    return status.metered


def show_plan(name: str, plan: Plan, shop: JobShop, limit: int) -> None:
    print(f"\n== {name}: {plan!r}")
    print(f"next steps use: --plan {plan.plan_id}")
    # Apply recipes take this id (--library-id) to reuse the plan later.
    print(f"crib library: {', '.join(plan.tool_library_ids)}")
    print(plan.setups.summary(limit))
    print(plan.shortfalls.summary(limit))
    print(plan.untouched_regions.summary(limit))
    seconds = shop.machine.tool_change_seconds if shop.machine is not None else None
    extra = (
        ""
        if seconds is None
        else f", {plan.tool_changes * seconds:.0f} s at {seconds:g} s each"
    )
    print(f"tool changes: {plan.tool_changes} (not in the Engine's time{extra})")
    if plan.trimmed_features:
        print(plan.trimmed_features.summary(limit))
    if plan.unreadable_tool_keys:
        print(f"unreadable tool keys: {', '.join(plan.unreadable_tool_keys)}")
    cap = shop.machine.max_rpm if shop.machine is not None else None
    print(machine_limit_findings(plan, cap).summary(limit))


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--target", help="occurrence path ('' = root); default: selection"
    )
    parser.add_argument("--limit", type=int, default=10, help="rows per list")
    parser.add_argument("--go", action="store_true", help="spend: analyze and plan")
    args = parser.parse_args(argv)
    target: str | None = args.target
    limit: int = args.limit
    go: bool = args.go

    try:
        # Without --go the session is reuse-only: nothing metered can be sent.
        with Workspace.active(reuse_only=not go) as job:
            print(f"workspace: {job.workspace_id} {job.path}")
            source = job.capture_selected_component(target)
            print(source.summary())
            shop = job.shop_inputs(source)
            print(shop.summary(limit))
            # No [library]: the crib defaults to the document's tool library.
            missing = [
                m for m in shop.missing_for("constrained_plan") if m != "library"
            ]
            if missing:
                print(
                    f"missing shop inputs: {', '.join(missing)}. Ask the user for "
                    f"them and add them to {shop.path}. No Engine call was made.",
                    file=sys.stderr,
                )
                return 2

            # The library is read now (free), so no analysis is paid for a plan
            # that could not be made.
            print(job.check_crib(shop))
            plans = "1 plan, plus 1 more if the top-only plan leaves regions"
            if not go and needs_go(job.analysis_status(source), f"1 analysis, {plans}"):
                return 0
            report = job.engine.analyze(source.step)
            print(repr(report))
            top = report.direction_along(source.to_part_direction(shop.frame.z_axis))

            status = job.plan_status(report, shop=shop, only_directions=[top])
            if not go and needs_go(status, plans):
                return 0
            first = job.plan(report, shop=shop, only_directions=[top])
            show_plan("top only", first, shop, limit)

            if first.shortfalls or first.untouched_regions:
                status = job.plan_status(report, shop=shop, start_directions=[top])
                if not go and needs_go(status, "1 plan (top first)"):
                    return 0
                alternative = job.plan(report, shop=shop, start_directions=[top])
                show_plan("top first, planner may add setups", alternative, shop, limit)
                print("\n== comparison (top only -> with added setups)")
                print(first.compare(alternative).summary(limit))
            else:
                print(
                    "\nTop-only plan reports no shortfalls and every region is "
                    "named by an action; no alternative planned."
                )
    except CamKitError as e:
        return report_error(e)

    print(
        "\nPlanning only: nothing was written to Fusion and no toolpath was generated."
        " Ask the user which plan they approve; the next recipes take its id."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
