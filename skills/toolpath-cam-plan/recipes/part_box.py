"""Print the captured part's size and placement, to propose stock and a frame.

Run pinned to the document, inside its job workspace:

    camkit run --document HANDLE part_box.py [--target OCCURRENCE]

Reads the body's bounding box from Fusion (part space, which is the STEP's
own frame and the frame [stock] is written in) and the placement that maps it
into Fusion world space (the frame [frame] is written in), plus the box in
world mm. When the analysis is already recorded it also prints the Engine's
box. Free: writes nothing and spends nothing. It gives facts only: ask the
user for the stock margins, grip and the setup frame; never choose them.
"""

from __future__ import annotations

import argparse
import itertools
import sys

from camkit import Workspace
from camkit.errors import CamKitError
from camkit.geometry import Vec3

# Runs in Fusion (kit_python, read mode): the native body's box is in its
# component's space, which is the space the kit's STEP capture is written in.
CODE = r"""
path = args["occurrence_path"]
component = design.rootComponent
if path:
    found = [o for o in design.rootComponent.allOccurrences if o.fullPathName == path]
    if len(found) != 1:
        raise RuntimeError(f"{len(found)} occurrences named {path!r}")
    component = found[0].component
body = component.bRepBodies.itemByName(args["body_name"])
if body is None:
    raise RuntimeError(f"no body named {args['body_name']!r}")
box = body.boundingBox
result = {
    "revision": body.revisionId,
    "min": [kit.mm(box.minPoint.x), kit.mm(box.minPoint.y), kit.mm(box.minPoint.z)],
    "max": [kit.mm(box.maxPoint.x), kit.mm(box.maxPoint.y), kit.mm(box.maxPoint.z)],
}
"""


def vec(raw: object) -> Vec3 | None:
    if not isinstance(raw, list) or len(raw) != 3:
        return None
    if not all(isinstance(c, int | float) for c in raw):
        return None
    return Vec3(float(raw[0]), float(raw[1]), float(raw[2]))


def fmt(v: Vec3) -> str:
    return "(" + ", ".join(f"{c:.4g}" for c in v) + ")"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", help="occurrence path ('' = root)")
    args = parser.parse_args(argv)
    try:
        with Workspace.active(reuse_only=True) as job:
            source = job.capture_selected_component(args.target)
            print(source.summary())
            out = job.fusion_python(
                CODE,
                args={
                    "occurrence_path": source.occurrence_path,
                    "body_name": source.body_name,
                },
            )
            if not out.ok or not isinstance(out.result, dict):
                print(out.summary(), file=sys.stderr)
                return 1
            engine = None
            if not job.analysis_status(source).metered:
                engine = job.engine.analyze(source.step).bounding_box_mm
    except CamKitError as e:
        print(f"error [{e.code}]: {e.message}", file=sys.stderr)
        return e.exit_code
    lo, hi = vec(out.result.get("min")), vec(out.result.get("max"))
    if lo is None or hi is None:
        print("Fusion returned no box", file=sys.stderr)
        return 1
    if out.result.get("revision") != source.body_revision:
        print("note: the body changed since this capture; run again", file=sys.stderr)
    size = hi - lo
    print(f"part box (part mm, Fusion): min {fmt(lo)} max {fmt(hi)}, size {fmt(size)}")
    if engine is not None:
        print(
            f"part box (part mm, Engine analysis): min {fmt(engine[0])} max {fmt(engine[1])}"
        )
    corners = [
        source.to_world_point(Vec3(x, y, z))
        for x, y, z in itertools.product((lo.x, hi.x), (lo.y, hi.y), (lo.z, hi.z))
    ]
    xs, ys, zs = (
        [c.x for c in corners],
        [c.y for c in corners],
        [c.z for c in corners],
    )
    wlo, whi = Vec3(min(xs), min(ys), min(zs)), Vec3(max(xs), max(ys), max(zs))
    print(f"part box (world mm, axis-aligned): min {fmt(wlo)} max {fmt(whi)}")
    print(
        "\n[stock] is a box in part mm; [frame] is in world mm. Show these and ask "
        "the user for the stock (margins, grip, bar size) and the setup frame."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
