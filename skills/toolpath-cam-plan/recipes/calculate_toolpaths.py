"""Calculate a recorded plan's toolpaths (METERED) to get its CAM export.

Run pinned to the document, inside its job workspace:

    camkit run --document HANDLE calculate_toolpaths.py [--plan top-only] [--go]

Apply builds Fusion operations from the plan's CAM export, which the Engine
serves only after a toolpath calculation. Without --go this only reports
(unmetered): whether the analysis and plan are recorded, and whether the
toolpaths are already calculated. With --go it calculates them once (a
recorded or already calculated result is reused, never paid again) and reads
the export into the workspace. The Engine gives the plan's actions new ids on
a calculation; the kit's operations do not depend on them. Nothing is
written to Fusion.
"""

from __future__ import annotations

import argparse
import sys

from camkit import Workspace
from camkit.errors import CamKitError


def report_error(e: CamKitError) -> int:
    print(f"error [{e.code}]: {e.message}", file=sys.stderr)
    return e.exit_code


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--plan", choices=("top-only", "top-first", "free"), default="top-only"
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
            top = report.direction_along(source.to_part_direction(shop.frame.z_axis))
            if args.plan == "free":
                plan = job.plan(report, shop=shop)
            elif args.plan == "top-only":
                plan = job.plan(report, shop=shop, only_directions=[top])
            else:
                plan = job.plan(report, shop=shop, start_directions=[top])
            print(repr(plan))
            status = job.engine.toolpaths_status(plan)
            print(status.summary())
            export = job.cam_export(plan)
            if export is not None:
                print(f"already calculated: {export!r}; nothing to spend")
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
    except CamKitError as e:
        return report_error(e)
    print("Toolpaths only: nothing was written to Fusion.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
