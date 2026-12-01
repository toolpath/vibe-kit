"""Colour the part's faces in Fusion by the feature type the plan machines
them as, or take those colours off again.

Run pinned to the document, inside its job workspace:

    camkit run --document HANDLE colour_features.py [--plan PLAN_ID] [--write]
    camkit run --document HANDLE colour_features.py --clear

--plan takes a plan id (or top-only, top-first, free); without it the part's
one recorded plan is used. Without --write it only prints the legend: each feature type, its colour and
how many faces take it, and the faces left alone (uncut, or with no region
matched at --floor) or partly uncut. With --write it makes one appearance per type in the
design, named "Toolpath feature: <type>" from a library paint, and sets it on
those faces of the captured body; faces it coloured before and no longer
should lose that colour, and appearances of types no face takes go. --clear takes every "Toolpath feature: " colour off
every face of the design and deletes those appearances. Both write to the
document (it becomes modified, nothing is saved) through kit_python in write
mode: the call is recorded in the workspace with its receipt. Unmetered.
"""

from __future__ import annotations

import argparse
import json
import sys

from camkit import Workspace
from camkit.errors import CamKitError
from camkit.fusion import PythonResult
from camkit.maps import plan_feature_colours
from camkit.maps.colours import APPEARANCE_PREFIX

PAINT = "Paint - Enamel Glossy (Yellow)"
"""The library appearance each colour is copied from (the earlier importer's choice)."""

# Runs in Fusion (kit_python, write mode). `args`: prefix, paint, and for
# colouring occurrence_path, body_revision, faces {type: [face index]} and
# rgb {type: [r, g, b]}; with `clear`, nothing else.
CODE = r"""
prefix = args["prefix"]


def ours(face):
    a = face.appearance
    return a is not None and a.name.startswith(prefix)


def library_paint(name):
    libraries = app.materialLibraries
    for i in range(libraries.count):
        try:  # a library without the name raises rather than return None
            found = libraries.item(i).appearances.itemByName(name)
        except RuntimeError:
            found = None
        if found is not None:
            return found
    raise RuntimeError(f"no appearance library holds {name!r}")


def appearance(kind, rgb):
    name = prefix + kind
    found = design.appearances.itemByName(name)
    if found is None:
        found = design.appearances.addByCopy(library_paint(args["paint"]), name)
    colour = adsk.core.ColorProperty.cast(
        found.appearanceProperties.itemByName("Color")
    )
    colour.value = adsk.core.Color.create(rgb[0], rgb[1], rgb[2], 255)
    return found


if args.get("clear"):
    cleared = 0
    for c in range(design.allComponents.count):
        bodies = design.allComponents.item(c).bRepBodies
        for b in range(bodies.count):
            faces = bodies.item(b).faces
            for f in range(faces.count):
                if ours(faces.item(f)):
                    faces.item(f).appearance = None
                    cleared += 1
    deleted, kept = [], []
    named = [design.appearances.item(i) for i in range(design.appearances.count)]
    for a in named:
        if a.name.startswith(prefix):
            name = a.name
            (deleted if a.deleteMe() else kept).append(name)
    result = {"cleared": cleared, "deleted": deleted, "not_deleted": kept}
else:
    # Every face first: a write may move the body's revision on, and kit.face
    # refuses a revision other than the one the maps were built on.
    first = kit.face(
        {
            "occurrence_path": args["occurrence_path"],
            "body_revision": args["body_revision"],
            "face_index": 0,
        }
    )
    body = first.body.nativeObject or first.body
    faces = [body.faces.item(i) for i in range(body.faces.count)]
    before = body.revisionId
    want = {i: kind for kind, idx in args["faces"].items() for i in idx}
    made = {kind: appearance(kind, rgb) for kind, rgb in args["rgb"].items()}
    coloured = {kind: 0 for kind in made}
    uncoloured = 0
    for i, face in enumerate(faces):
        if i in want:
            face.appearance = made[want[i]]
            coloured[want[i]] += 1
        elif ours(face):
            face.appearance = None
            uncoloured += 1
    # Types no face takes any more: their appearances go, unless still in use.
    deleted = []
    named = [design.appearances.item(i) for i in range(design.appearances.count)]
    for a in named:
        if a.name.startswith(prefix) and a.name[len(prefix) :] not in made:
            name = a.name
            try:
                if a.deleteMe():
                    deleted.append(name)
            except RuntimeError:
                pass
    result = {
        "coloured": coloured,
        "uncoloured": uncoloured,
        "deleted": deleted,
        "face_count": len(faces),
        "revision_before": before,
        "revision_after": body.revisionId,
    }
"""


def show(out: PythonResult) -> int:
    print(out.summary())
    if not out.ok:
        return 1
    print(json.dumps(out.result, indent=1, ensure_ascii=False))
    # Seen live (Fusion 2706.1.17): the receipt does not track appearances.
    print("The receipt does not track appearances: the result above is the change.")
    r = out.result
    if isinstance(r, dict) and r.get("revision_before") != r.get("revision_after"):
        print(
            "The body has a new revision now: maps and captures made before are "
            "stale; capture the part again before planning or applying."
        )
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--plan",
        metavar="PLAN",
        help="plan id (or top-only, top-first, free); default: the one recorded",
    )
    parser.add_argument("--target", help="occurrence path ('' = root)")
    parser.add_argument(
        "--floor",
        choices=("exact", "high", "medium", "low"),
        default="high",
        help="least region -> face confidence a face is coloured by",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true", help="write the colours")
    mode.add_argument("--clear", action="store_true", help="take them off")
    args = parser.parse_args(argv)
    try:
        with Workspace.active(reuse_only=True) as job:
            if args.clear:
                out = job.fusion_python(
                    CODE,
                    mode="write",
                    args={"clear": True, "prefix": APPEARANCE_PREFIX},
                )
                return show(out)
            source = job.capture_selected_component(args.target)
            shop = job.shop_inputs(source)
            report = job.engine.analyze(source.step)
            plan = job.select_plan(report, args.plan, source=source, shop=shop)
            maps = job.maps(report, plan, source=source)
            faces = job.fusion.faces(source.occurrence_path, source.body_revision)
            colours = plan_feature_colours(maps, plan, faces, floor=args.floor)
            print(colours.summary())
            if not args.write:
                print(
                    "Nothing was written; run again with --write to colour the faces."
                )
                return 0
            out = job.fusion_python(
                CODE,
                mode="write",
                args={**colours.fusion_args(), "paint": PAINT},
            )
            return show(out)
    except CamKitError as e:
        print(f"error [{e.code}]: {e.message}", file=sys.stderr)
        for choice in e.choices:
            print(
                "  - " + ", ".join(f"{k}={v}" for k, v in choice.items()),
                file=sys.stderr,
            )
        return e.exit_code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
