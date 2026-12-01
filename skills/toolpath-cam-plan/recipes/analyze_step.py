"""Analyze a STEP file with the Toolpath Engine and summarize its features.

STEP only: Fusion may be closed. METERED: each run with --go queues one
analysis, because a standalone Engine session keeps its results in memory.
Without --go it only says so. Use a job workspace (``Workspace.active()``) to
reuse an analysis across runs.

    camkit run analyze_step.py PART.step --go [--direction X Y Z]... [--limit N]
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

from camkit.engine import Engine
from camkit.errors import CamKitError
from camkit.geometry import Vec3


def report_error(e: CamKitError) -> int:
    print(f"error [{e.code}]: {e.message}", file=sys.stderr)
    for choice in e.choices:
        print(
            "  - " + ", ".join(f"{k}={v}" for k, v in choice.items()), file=sys.stderr
        )
    return e.exit_code


def fmt(v: Vec3) -> str:
    return "(" + ", ".join(f"{c:.4g}" for c in v) + ")"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", type=Path, help="STEP file to analyze")
    parser.add_argument(
        "--direction",
        type=float,
        nargs=3,
        action="append",
        default=[],
        metavar=("X", "Y", "Z"),
        help="extra machining direction to analyze (part space)",
    )
    parser.add_argument("--limit", type=int, default=10, help="rows per list")
    parser.add_argument("--go", action="store_true", help="spend: 1 analysis")
    args = parser.parse_args(argv)
    step: Path = args.step.expanduser().resolve()
    raw_dirs: list[list[float]] = args.direction
    limit: int = args.limit
    if not step.is_file():
        print(f"error [source_unreadable]: no file at {step}", file=sys.stderr)
        return 2
    if not args.go:
        print(
            f"METERED next: 1 analysis of {step.name}, paid again on every run of "
            "this recipe. Nothing was spent. Tell the user, and with their go rerun "
            "with --go."
        )
        return 0

    try:
        directions = [Vec3(x, y, z).normalized() for x, y, z in raw_dirs]
        with Engine.open() as engine:
            report = engine.analyze(step, directions=directions)
    except CamKitError as e:
        return report_error(e)

    print(repr(report))
    if report.bounding_box_mm is not None:
        lo, hi = report.bounding_box_mm
        print(f"bounding box (mm): {fmt(lo)} .. {fmt(hi)}")
    print(f"candidate directions: {len(report.candidate_directions)}")
    for d in report.candidate_directions[:limit]:
        print(f"  {fmt(d)}")
    kinds = Counter(f.feature_type for f in report.features)
    print("features by type: " + ", ".join(f"{k}={n}" for k, n in kinds.most_common()))
    print(report.features.summary(limit))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
