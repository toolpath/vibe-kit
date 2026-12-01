"""Calculate a recorded plan's toolpaths (METERED) to get its CAM export.

Run pinned to the document, inside its job workspace:

    camkit run --document HANDLE calculate_toolpaths.py [--plan PLAN_ID] [--go]

Apply builds Fusion operations from the plan's CAM export, which the Engine
serves only after a toolpath calculation. Without --go this only reports
(unmetered): whether the analysis and plan are recorded, and whether the
toolpaths are already calculated. With --go it calculates them once (a
recorded or already calculated result is reused, never paid again) and reads
the export into the workspace, then prints the time per setup and the
refused, empty and longest actions (an unmetered read). The Engine gives the
plan's actions new ids on a calculation; the kit's operations do not depend on
them. Nothing is written to Fusion.

--plan takes the id of the plan the user approved (plan_top_first.py prints
it), or top-only, top-first or free to state that request again. Without
--plan the part's one recorded plan is used; with several it stops and lists
them.
"""

from __future__ import annotations

import argparse
import sys

from camkit import Workspace
from camkit.engine import Plan
from camkit.errors import CamKitError
from camkit.workspace import JobShop


def report_error(e: CamKitError) -> int:
    print(f"error [{e.code}]: {e.message}", file=sys.stderr)
    for choice in e.choices:
        print(
            "  - " + ", ".join(f"{k}={v}" for k, v in choice.items()), file=sys.stderr
        )
    return e.exit_code


def show_times(job: Workspace, plan: Plan, shop: JobShop) -> None:
    print(job.engine.toolpaths(plan).summary())
    seconds = shop.machine.tool_change_seconds if shop.machine is not None else None
    extra = (
        "set [machine].tool_change_seconds to add them"
        if seconds is None
        else f"{plan.tool_changes * seconds:.0f} s more at {seconds:g} s each"
    )
    print(f"tool changes: {plan.tool_changes}, not in the time; {extra}")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--plan",
        metavar="PLAN",
        help="plan id (or top-only, top-first, free); default: the one recorded",
    )
    parser.add_argument("--target", help="occurrence path ('' = root)")
    parser.add_argument("--go", action="store_true", help="spend: calculate them")
    args = parser.parse_args(argv)
    try:
        # Analysis and plan must be recorded: only the toolpaths may spend.
        with Workspace.active(reuse_only=True) as job:
            source = job.capture_selected_component(args.target)
            shop = job.shop_inputs(source)
            report = job.engine.analyze(source.step)
            plan = job.select_plan(report, args.plan, source=source, shop=shop)
            print(repr(plan))
            status = job.engine.toolpaths_status(plan)
            print(status.summary())
            export = job.cam_export(plan)
            if export is not None:
                print(f"already calculated: {export!r}; nothing to spend")
                show_times(job, plan, shop)
                return 0
        if not args.go:
            print(
                "\nMETERED next: 1 toolpath calculation. Nothing was spent. Tell the "
                "user, and with their go rerun with --go."
            )
            return 0
        with Workspace.active() as job:
            export = job.calculate_toolpaths(plan)
            print(f"calculated: {export!r}")
            show_times(job, plan, shop)
    except CamKitError as e:
        return report_error(e)
    print("Toolpaths only: nothing was written to Fusion.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
