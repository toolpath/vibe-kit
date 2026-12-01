"""Build the CAM Kit acceptance plate in a new Fusion design, then save it.

The plate is synthetic and fully determined by the constants below (mm, part
space). It is built only through the kit's Fusion client and the pinned upstream
modelling tools (``doc_new``, ``sketch_create``, ``sketch_add_geometry``,
``model_extrude``, ``model_create_component``, ``assembly_move``,
``doc_save_as``), so rerunning it gives the same body.

Those modelling tools are registered only by a development build of the add-in
(``uv run --locked python packaging/assemble_addin.py --dev --install``); a
release add-in refuses them, so this script needs the dev build.

    uv run --locked python examples/fixture/create_plate.py            # root body
    uv run --locked python examples/fixture/create_plate.py --placed   # in a moved occurrence
    uv run --locked python examples/fixture/create_plate.py --expected # print expected.toml

``--library`` also switches to Manufacture and adds the synthetic shop tools of
``shop-library.json`` to the document library. ``--save`` saves the new design
to ``--project``/``--folder`` (it refuses a name that already exists there).
Without it the design stays open and unsaved.

Fusion rewrites a flat end mill's ``geometry/tip-diameter`` when the document is
saved and reopened, so read the document library again after a save before
uploading it to Engine.
"""

from __future__ import annotations

import argparse
import math
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from camkit._json import JSONValue
from camkit.errors import CamKitError
from camkit.fusion import Fusion

# -- the part (mm, part space; the top face is z = 0) ---------------------------

PLATE_X = (-24.0, 24.0)
PLATE_Y = (-19.0, 19.0)
PLATE_Z = (-10.0, 0.0)


@dataclass(frozen=True, slots=True)
class Hole:
    name: str
    mouth: tuple[float, float, float]
    """Centre of the hole's opening on the part surface."""
    axis: tuple[float, float, float]
    """Machining direction: from the floor (or exit) towards the mouth."""
    diameter: float
    depth: float
    through: bool


@dataclass(frozen=True, slots=True)
class Pocket:
    name: str
    center: tuple[float, float]
    size: tuple[float, float]
    corner_radius: float
    depth: float


THROUGH_DIAMETER = 6.0
HOLES = (
    Hole(
        "through_a", (-14.0, -9.0, 0.0), (0.0, 0.0, 1.0), THROUGH_DIAMETER, 10.0, True
    ),
    Hole("through_b", (-14.0, 9.0, 0.0), (0.0, 0.0, 1.0), THROUGH_DIAMETER, 10.0, True),
    Hole("blind_top", (2.0, -9.0, 0.0), (0.0, 0.0, 1.0), 5.0, 6.0, False),
    Hole("side", (24.0, -9.0, -5.0), (1.0, 0.0, 0.0), 4.0, 8.0, False),
)
POCKET = Pocket(
    "pocket", center=(12.0, 7.0), size=(16.0, 12.0), corner_radius=4.0, depth=4.0
)

# The plan's sample stock and setup frame (shop.toml): part-space stock box and a
# world-space frame on the stock top.
STOCK_LOWER = (-25.0, -20.0, -10.0)
STOCK_UPPER = (25.0, 20.0, 2.0)

# The placed variant: the plate's component is turned 90 deg about world X, then
# moved, so its part +Z points along world -Y.
PLACED_ROTATE_X_DEG = 90.0
PLACED_TRANSLATION = (40.0, 15.0, 30.0)

LIBRARY = Path(__file__).resolve().parent / "shop-library.json"
NAME = "CAM Kit fixture plate"
PLACED_NAME = "CAM Kit fixture plate (placed)"
COMPONENT_NAME = "Fixture plate"


# -- helpers ------------------------------------------------------------------


def _obj(value: JSONValue, what: str) -> Mapping[str, JSONValue]:
    if not isinstance(value, dict):
        raise SystemExit(f"{what}: expected an object, got {type(value).__name__}")
    return value


def _str(value: JSONValue, what: str) -> str:
    if not isinstance(value, str):
        raise SystemExit(f"{what}: expected a string")
    return value


def _vec(value: JSONValue, what: str) -> tuple[float, float, float]:
    if not (isinstance(value, list) and len(value) == 3):
        raise SystemExit(f"{what}: expected three numbers")
    out = [float(v) for v in value if isinstance(v, int | float)]
    if len(out) != 3:
        raise SystemExit(f"{what}: expected three numbers")
    return (out[0], out[1], out[2])


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def _sub(a: Sequence[float], b: Sequence[float]) -> tuple[float, float, float]:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


class Builder:
    """Calls the modelling tools against one new document."""

    def __init__(self, fusion: Fusion, document: str) -> None:
        self.fusion = fusion
        self.document = document
        self._sketches = 0

    def call(
        self, tool: str, args: Mapping[str, JSONValue], *, write: bool = True
    ) -> Mapping[str, JSONValue]:
        document = self.document if write else None
        return _obj(self.fusion.call(tool, args, document=document), tool)

    def sketch(
        self, *, plane: str = "xy", on_face: str = ""
    ) -> tuple[str, Mapping[str, JSONValue]]:
        self._sketches += 1
        args: dict[str, JSONValue] = {"name": f"fixture_{self._sketches:02d}"}
        if on_face:
            args["on_face"] = on_face
        else:
            args["plane"] = plane
        made = self.call("sketch_create", args)
        frame = _obj(made.get("frame"), "sketch_create.frame")
        return _str(made.get("sketch_name"), "sketch_create.sketch_name"), frame

    def draw(self, sketch: str, geometry: list[JSONValue]) -> None:
        self.call(
            "sketch_add_geometry",
            {"sketch_name": sketch, "geometry": geometry, "units": "mm"},
        )

    def extrude(self, sketch: str, distance: float, operation: str) -> None:
        self.call(
            "model_extrude",
            {
                "sketch_name": sketch,
                "profile_index": 0,
                "distance": distance,
                "units": "mm",
                "operation": operation,
            },
        )


def _rounded_rectangle(p: Pocket) -> list[JSONValue]:
    """Four lines and four quarter arcs (counterclockwise) on the xy plane."""
    cx, cy = p.center
    hx, hy = p.size[0] / 2, p.size[1] / 2
    r = p.corner_radius
    x0, x1, y0, y1 = cx - hx, cx + hx, cy - hy, cy + hy
    lines: list[JSONValue] = [
        {"kind": "line", "x1": x0 + r, "y1": y0, "x2": x1 - r, "y2": y0},
        {"kind": "line", "x1": x1, "y1": y0 + r, "x2": x1, "y2": y1 - r},
        {"kind": "line", "x1": x1 - r, "y1": y1, "x2": x0 + r, "y2": y1},
        {"kind": "line", "x1": x0, "y1": y1 - r, "x2": x0, "y2": y0 + r},
    ]
    corners = (
        (x1 - r, y0 + r, (x1 - r, y0), (x1, y0 + r)),
        (x1 - r, y1 - r, (x1, y1 - r), (x1 - r, y1)),
        (x0 + r, y1 - r, (x0 + r, y1), (x0, y1 - r)),
        (x0 + r, y0 + r, (x0, y0 + r), (x0 + r, y0)),
    )
    arcs: list[JSONValue] = [
        {
            "kind": "center_arc",
            "cx": ccx,
            "cy": ccy,
            "x1": a[0],
            "y1": a[1],
            "x2": b[0],
            "y2": b[1],
        }
        for ccx, ccy, a, b in corners
    ]
    return lines + arcs


def build(fusion: Fusion, *, placed: bool) -> str:
    """Create the plate in a new design and return its document handle."""
    created = _obj(fusion.call("doc_new", {}), "doc_new")
    session = _str(created.get("document_handle"), "doc_new.document_handle")
    document = f"{fusion.instance_id}/{session}"
    b = Builder(fusion, document)
    if placed:
        b.call("model_create_component", {"name": COMPONENT_NAME, "activate": True})

    # Plate: a rectangle on the top plane extruded down to z = -10.
    outline, _ = b.sketch()
    b.draw(
        outline,
        [
            {
                "kind": "rectangle",
                "x1": PLATE_X[0],
                "y1": PLATE_Y[0],
                "x2": PLATE_X[1],
                "y2": PLATE_Y[1],
            }
        ],
    )
    b.extrude(outline, PLATE_Z[0] - PLATE_Z[1], "new")

    # Top holes and the pocket: one sketch each on the top plane, cut downwards.
    for hole in HOLES:
        if hole.axis != (0.0, 0.0, 1.0):
            continue
        name, _ = b.sketch()
        b.draw(
            name,
            [
                {
                    "kind": "circle",
                    "cx": hole.mouth[0],
                    "cy": hole.mouth[1],
                    "radius": hole.diameter / 2,
                }
            ],
        )
        b.extrude(name, -hole.depth, "cut")
    pocket, _ = b.sketch()
    b.draw(pocket, _rounded_rectangle(POCKET))
    b.extrude(pocket, -POCKET.depth, "cut")

    # Side hole: a circle on the YZ origin plane (one profile), cut from the +X end
    # face inwards by offsetting the extrude start along the plane normal.
    for hole in HOLES:
        if hole.axis == (0.0, 0.0, 1.0):
            continue
        name, frame = b.sketch(plane="yz")
        origin = _vec(frame.get("origin_mm"), "frame.origin_mm")
        normal = _vec(frame.get("normal"), "frame.normal")
        x_axis = _vec(frame.get("x_world", frame.get("x_local")), "frame x axis")
        y_axis = _vec(frame.get("y_world", frame.get("y_local")), "frame y axis")
        if abs(abs(_dot(normal, hole.axis)) - 1) > 1e-9:
            raise SystemExit(f"yz sketch normal {normal} is not along {hole.axis}")
        rel = _sub(hole.mouth, origin)
        u, v = _dot(rel, x_axis), _dot(rel, y_axis)
        b.draw(
            name, [{"kind": "circle", "cx": u, "cy": v, "radius": hole.diameter / 2}]
        )
        b.call(
            "model_extrude",
            {
                "sketch_name": name,
                "profile_index": 0,
                "start_offset": _dot(rel, normal),
                "distance": -hole.depth * _dot(hole.axis, normal),
                "units": "mm",
                "operation": "cut",
            },
        )

    if placed:
        dx, dy, dz = PLACED_TRANSLATION
        b.call(
            "assembly_move",
            {
                "occurrence": f"{COMPONENT_NAME}:1",
                "rotate_x": PLACED_ROTATE_X_DEG,
                "dx": dx,
                "dy": dy,
                "dz": dz,
                "units": "mm",
            },
        )
    return document


def save(
    fusion: Fusion, document: str, *, name: str, project: str, folder: str
) -> None:
    saved = fusion.call(
        "doc_save_as",
        {"name": name, "project": project, "folder": folder, "create_path": True},
        document=document,
    )
    print(saved)


# -- expected features (programmer-style, from the constants above) ------------


def _fmt(v: Sequence[float]) -> str:
    return "[" + ", ".join(f"{x:g}" for x in v) + "]"


def expected_toml() -> str:
    """The features a programmer expects, independent of any matcher."""
    out = [
        "# Expected features of the CAM Kit fixture plate, written by",
        "# `create_plate.py --expected` from the recipe's own dimensions.",
        "# Part space, mm. `axis` is the machining direction (floor -> mouth).",
        "",
        "schema_version = 1",
        f'name = "{NAME}"',
        "",
        "[plate]",
        f"lower_mm = {_fmt((PLATE_X[0], PLATE_Y[0], PLATE_Z[0]))}",
        f"upper_mm = {_fmt((PLATE_X[1], PLATE_Y[1], PLATE_Z[1]))}",
        "",
        "[stock]",
        f"lower_mm = {_fmt(STOCK_LOWER)}",
        f"upper_mm = {_fmt(STOCK_UPPER)}",
        "",
        "[placed]",
        "# The (placed) design's occurrence: rotate about world X, then translate.",
        f"rotate_x_deg = {PLACED_ROTATE_X_DEG:g}",
        f"translation_mm = {_fmt(PLACED_TRANSLATION)}",
    ]
    for hole in HOLES:
        ax = hole.axis
        floor = tuple(m - a * hole.depth for m, a in zip(hole.mouth, ax, strict=True))
        top_only = ax == (0.0, 0.0, 1.0)
        out += [
            "",
            "[[holes]]",
            f'name = "{hole.name}"',
            f"mouth_center_mm = {_fmt(hole.mouth)}",
            f"axis = {_fmt(ax)}",
            f"diameter_mm = {hole.diameter:g}",
            f"depth_mm = {hole.depth:g}",
            f"{'exit' if hole.through else 'floor'}_center_mm = {_fmt(floor)}",
            f"through = {'true' if hole.through else 'false'}",
            f'floor = "{"none" if hole.through else "planar"}"',
            f"reachable_from_top = {'true' if top_only else 'false'}",
        ]
    p = POCKET
    hx, hy = p.size[0] / 2, p.size[1] / 2
    out += [
        "",
        "[[pockets]]",
        f'name = "{p.name}"',
        "axis = [0, 0, 1]",
        f"center_mm = {_fmt((p.center[0], p.center[1], 0.0))}",
        f"lower_mm = {_fmt((p.center[0] - hx, p.center[1] - hy, -p.depth))}",
        f"upper_mm = {_fmt((p.center[0] + hx, p.center[1] + hy, 0.0))}",
        f"corner_radius_mm = {p.corner_radius:g}",
        f"depth_mm = {p.depth:g}",
        f"floor_z_mm = {-p.depth:g}",
        "islands = 0",
        f"max_flat_end_mill_diameter_mm = {2 * p.corner_radius:g}",
    ]
    perimeter = (
        2 * (p.size[0] + p.size[1] - 4 * p.corner_radius)
        + 2 * math.pi * p.corner_radius
    )
    out.append(f"boundary_length_mm = {perimeter:.6f}")
    return "\n".join(out) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0] if __doc__ else None
    )
    parser.add_argument(
        "--placed", action="store_true", help="build in a moved occurrence"
    )
    parser.add_argument("--expected", action="store_true", help="print expected.toml")
    parser.add_argument(
        "--save", action="store_true", help="save to the project/folder"
    )
    parser.add_argument(
        "--library", action="store_true", help="add shop-library.json's tools"
    )
    parser.add_argument("--name", help="saved document name")
    parser.add_argument("--project", default="Default Project")
    parser.add_argument("--folder", default="CAM Kit fixtures")
    args = parser.parse_args(argv)
    if args.expected:
        sys.stdout.write(expected_toml())
        return 0
    try:
        with Fusion.connect() as fusion:
            document = build(fusion, placed=args.placed)
            print(f"built {document}")
            if args.library:
                fusion.call("view_switch_workspace", {"workspace": "manufacture"})
                tools = fusion.import_tools(LIBRARY.read_bytes(), document=document)
                print(tools.summary())
            if args.save:
                name = args.name or (PLACED_NAME if args.placed else NAME)
                save(
                    fusion,
                    document,
                    name=name,
                    project=args.project,
                    folder=args.folder,
                )
    except CamKitError as e:
        print(f"{e.code}: {e.message}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
