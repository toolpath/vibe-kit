"""Chains drawn into the helper geometry (vibe-kit's ``fusion_tests/test_sketch.py``,
on the kit's add-in): an arc Fusion refuses goes in as its chord when that is
close, and the chain runs on. The far case is in ``test_not_made.py``."""

from __future__ import annotations

import math
from dataclasses import replace

from camkit.cam_export.translate.operations import CurveSelection, SelectedChain
from camkit.cam_export.translate.passes import Arc, Chain, Piece
from camkit.geometry import Vec3

from .conftest import TOP, Plate

# A fillet radius whose 5.8 um piece Fusion refused in a scallop boundary.
RADIUS = 0.396875
SHORT_RAD = 0.0058 / RADIUS

CURVES = """
[helper] = [o for o in design.rootComponent.allOccurrences
            if o.component.name == 'Toolpath helper geometry']
# A drawing's sketches are named '<operation> drawing <digest> <chain>'.
[sketch] = [s for s in helper.component.sketches
            if s.name.startswith(args['prefix']) and s.name.endswith(' 1')]
result = {
    'curves': [sketch.sketchCurves.item(i).objectType.split('::')[-1]
               for i in range(sketch.sketchCurves.count)],
    'profiles': sketch.profiles.count,
}
"""


def _arc(start: float, end: float) -> Arc:
    def at(t: float) -> Vec3:
        return Vec3(RADIUS * math.cos(t), RADIUS * math.sin(t), 0.0)

    return Arc(at(start), at((start + end) / 2), at(end))


def _drawn(plate: Plate, name: str, pieces: tuple[Piece, ...], closed: bool) -> object:
    face, _ = plate.spec("1 FacingRough")
    assert isinstance(face.selection, CurveSelection)
    chain = SelectedChain(Chain(pieces, closed=closed), reversed=False)
    spec = replace(face, name=name, selection=replace(face.selection, chains=(chain,)))
    setup = plate.prepare(f"Live {name}", TOP, (spec,))
    [row] = [d for d in setup.drawings if d.key == name]
    assert row.status == "drawn", row
    return plate.read(CURVES, prefix=f"{name} drawing ")


def test_an_arc_fusion_refuses_goes_in_as_its_chord_and_the_chain_runs_on(
    plate: Plate,
) -> None:
    pieces = (_arc(0.0, SHORT_RAD), _arc(SHORT_RAD, 1.0))
    drawn = _drawn(plate, "chord open", pieces, closed=False)
    assert drawn == {"curves": ["SketchLine", "SketchArc"], "profiles": 0}, drawn


def test_a_closed_chain_ending_in_a_refused_arc_closes_on_its_first_point(
    plate: Plate,
) -> None:
    gap = 2 * math.pi - SHORT_RAD
    pieces = (_arc(0.0, gap), _arc(gap, 2 * math.pi))
    drawn = _drawn(plate, "chord closed", pieces, closed=True)
    assert drawn == {"curves": ["SketchArc", "SketchLine"], "profiles": 1}, drawn
