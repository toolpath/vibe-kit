"""List the active part's features, filtered locally by type and hole diameter.

Run pinned to the document, inside its job workspace:

    camkit run --document HANDLE list_features.py [--type Hole] \
        [--min-diameter MM] [--max-diameter MM] [--direction X Y Z] [--limit N]

Reuses the workspace's analysis of the unchanged capture (plan_top_first.py
records one). Without one it stops with ``would_spend``; --go (after the user
agreed) runs the analysis, which is METERED. Datasheets are read in batches of
25 and are not metered. Type and direction filters run before any datasheet
read; diameter filters need them.
"""

from __future__ import annotations

import argparse
import sys

from camkit import Workspace
from camkit.engine import Datasheet, Feature, HoleFacts
from camkit.errors import CamKitError
from camkit.geometry import Vec3

DIRECTION_TOLERANCE_DEG = 0.1


def report_error(e: CamKitError) -> int:
    print(f"error [{e.code}]: {e.message}", file=sys.stderr)
    for choice in e.choices:
        print(
            "  - " + ", ".join(f"{k}={v}" for k, v in choice.items()), file=sys.stderr
        )
    return e.exit_code


def diameter_ok(sheet: Datasheet, lo: float | None, hi: float | None) -> bool:
    if lo is None and hi is None:
        return True
    if not isinstance(sheet.facts, HoleFacts):
        return False
    d = sheet.facts.diameter_mm
    return (lo is None or d >= lo) and (hi is None or d <= hi)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--type", help="substring of feature_type, e.g. Hole, Pocket")
    parser.add_argument("--min-diameter", type=float, help="hole diameter >= (mm)")
    parser.add_argument("--max-diameter", type=float, help="hole diameter <= (mm)")
    parser.add_argument(
        "--direction",
        type=float,
        nargs=3,
        metavar=("X", "Y", "Z"),
        help="machining direction in Fusion world space (e.g. 0 0 1 for +Z)",
    )
    parser.add_argument("--target", help="occurrence path ('' = root)")
    parser.add_argument("--limit", type=int, default=20, help="rows to print")
    parser.add_argument("--go", action="store_true", help="spend: analyze if needed")
    args = parser.parse_args(argv)
    kind: str | None = args.type
    lo: float | None = args.min_diameter
    hi: float | None = args.max_diameter
    raw_dir: list[float] | None = args.direction
    target: str | None = args.target
    limit: int = args.limit

    try:
        with Workspace.active(reuse_only=not args.go) as job:
            source = job.capture_selected_component(target)
            report = job.engine.analyze(source.step)
            want: Vec3 | None = None
            if raw_dir is not None:
                world = Vec3(raw_dir[0], raw_dir[1], raw_dir[2]).normalized()
                want = source.to_part_direction(world)

            def keep(f: Feature) -> bool:
                if kind is not None and kind.lower() not in f.feature_type.lower():
                    return False
                return want is None or (
                    f.machining_direction.angle_deg_to(want) <= DIRECTION_TOLERANCE_DEG
                )

            candidates = [f for f in report.features if keep(f)]
            sheets = job.engine.datasheets(report, [f.feature_id for f in candidates])
    except CamKitError as e:
        return report_error(e)

    rows = [s for s in sheets if diameter_ok(s, lo, hi)]
    print(
        f"{len(rows)} of {len(report.features)} features match "
        f"(type={kind}, diameter {lo}..{hi} mm, direction={raw_dir})"
    )
    for s in rows[:limit]:
        print(f"  {s.line()} tag={s.tag}")
    if len(rows) > limit:
        print(f"  ... {len(rows) - limit} more (raise --limit)")
    if sheets.missing:
        print(sheets.missing.summary(limit))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
