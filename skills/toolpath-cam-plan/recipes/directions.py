"""List the directions a plan can state for the active part, or add some.

Run pinned to the document, inside its job workspace:

    camkit run --document HANDLE directions.py [--add X Y Z]... [--world] [--go]

Without --add it lists the part's current analysis (the newest one with every
direction added to it): its candidate directions (what a plan can state, exact
as served), those added to the part, and the others found on the part (can
add). With --add (any length, part space; --world for Fusion world directions
such as a picked face's normal) it adds them to the part and analyzes it
again, then says which became candidates; that analysis becomes the part's
current one, which every recipe then reads. The part keeps an added direction
for good, and takes at most 12. A direction already added, within 0.1 deg
of a candidate, or within 0.1 deg of another --add, is refused here: it would
add nothing.

Reuses the recorded analysis. Without --go a step that would spend stops with
what it costs; --go (after the user agreed) spends 1 analysis, METERED.
"""

from __future__ import annotations

import argparse
import sys

from camkit import Workspace
from camkit.engine import CacheStatus, Report
from camkit.errors import CamKitError
from camkit.geometry import Vec3
from camkit.workspace import Capture

SAME_DEG = 0.1


def report_error(e: CamKitError) -> int:
    print(f"error [{e.code}]: {e.message}", file=sys.stderr)
    for choice in e.choices:
        print(
            "  - " + ", ".join(f"{k}={v}" for k, v in choice.items()), file=sys.stderr
        )
    return e.exit_code


def needs_go(status: CacheStatus, cost: str) -> bool:
    """Print the status; True when going on would spend."""
    print(status.summary())
    if status.metered:
        print(
            f"\nMETERED next: {cost}. Nothing was spent. Tell the user, and with "
            "their go rerun with --go."
        )
    return status.metered


def fmt(v: Vec3) -> str:
    return "(" + ", ".join(f"{c:.4g}" for c in v) + ")"


def show(report: Report, source: Capture, limit: int) -> None:
    d = report.directions()
    print(f"{report!r}\npreparationId {d.preparation_id}")
    for name, vs in (
        ("candidates (a plan can state these)", d.candidates),
        ("added to the part", d.added),
        ("can add (found on the part)", d.can_add),
    ):
        print(f"{name}: {len(vs)}")
        for v in vs[:limit]:
            print(f"  part {fmt(v)}  world {fmt(source.to_world_direction(v))}")
        if len(vs) > limit:
            print(f"  ... {len(vs) - limit} more (raise --limit)")


def refused(report: Report, adds: list[Vec3]) -> list[str]:
    """Why each direction in ``adds`` would add nothing, before spending."""
    why: list[str] = []
    for i, a in enumerate(adds):
        near = [c for c in report.candidate_directions if c.angle_deg_to(a) <= SAME_DEG]
        twin = [e for e in adds[:i] if e.angle_deg_to(a) <= SAME_DEG]
        if any(d.angle_deg_to(a) <= SAME_DEG for d in report.added_directions):
            why.append(f"{fmt(a)} is already added to the part: plan from it")
        elif near:
            why.append(
                f"{fmt(a)} is within {SAME_DEG} deg of candidate {fmt(near[0])}: "
                "use that one as served (report.direction_along)"
            )
        elif twin:
            why.append(
                f"{fmt(a)} is within {SAME_DEG} deg of {fmt(twin[0])} in the same "
                "request: give one of them"
            )
    return why


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--add",
        type=float,
        nargs=3,
        action="append",
        default=[],
        metavar=("X", "Y", "Z"),
        help="a direction to add (any length); repeat for more",
    )
    parser.add_argument(
        "--world", action="store_true", help="--add vectors are Fusion world"
    )
    parser.add_argument("--target", help="occurrence path ('' = root)")
    parser.add_argument("--limit", type=int, default=20, help="rows per list")
    parser.add_argument("--go", action="store_true", help="spend: 1 analysis")
    args = parser.parse_args(argv)
    raw: list[list[float]] = args.add
    limit: int = args.limit
    go: bool = args.go

    try:
        with Workspace.active(reuse_only=not go) as job:
            source = job.capture_selected_component(args.target)
            adds = [Vec3(x, y, z).normalized() for x, y, z in raw]
            if args.world:
                adds = [source.to_part_direction(a) for a in adds]

            current = job.analysis_status(source)
            if not adds:
                if not go and needs_go(current, "1 analysis"):
                    return 0
                show(job.engine.analyze(source.step), source, limit)
                return 0

            if not current.metered:  # check against what the part serves, unpaid
                why = refused(job.engine.analyze(source.step), adds)
                if why:
                    print("\n".join(why), file=sys.stderr)
                    return 2
            status = job.analysis_status(source, directions=adds)
            cost = (
                f"1 analysis from {len(adds)} added direction(s); the part keeps "
                "them for good"
            )
            if not go and needs_go(status, cost):
                return 0
            report = job.engine.analyze(source.step, directions=adds)
    except CamKitError as e:
        return report_error(e)

    show(report, source, limit)
    for a in adds:
        near = [c for c in report.candidate_directions if c.angle_deg_to(a) <= SAME_DEG]
        if near:
            print(f"{fmt(a)}: candidate {fmt(near[0])}")
        else:
            print(f"{fmt(a)}: added nothing (its analysis failed)")
    print(
        "\nThe part's current analysis is now this report: every recipe reads it, "
        "and a script gets it again, unpaid, with job.engine.analyze(source.step). "
        "Read the features again before planning: they may have changed, and "
        "preparationId with them. Plans made before this add are not used again: "
        "plan again."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
