"""What Fusion will not make of one operation costs that operation alone, and
the setup's kit notes say why (vibe-kit's ``fusion_tests/test_not_made.py``, on
the kit's add-in). Ours leaves nothing of a refused operation; the note is
written by apply as a kit-owned Manual NC operation. A tool Fusion lacks is
blocked at preview (``missing_tool``), before Fusion, so it is not here."""

from __future__ import annotations

from dataclasses import replace

from camkit.cam_export.translate.operations import (
    CurveSelection,
    ParameterWrite,
    SelectedChain,
)
from camkit.cam_export.translate.passes import Arc, Chain
from camkit.fusion import exec as ex
from camkit.geometry import Vec3

from .conftest import TOP, Plate

# Ends in one point, its middle 2 mm off: Fusion draws no arc of it, nor does a
# line stand in for it.
REFUSED_ARC = Chain(
    (Arc(Vec3(0.0, 0.0, 0.0), Vec3(2.0, 0.0, 0.0), Vec3(0.0, 0.0, 0.0)),),
    closed=False,
)


def test_a_parameter_fusion_lacks_refuses_that_operation_alone(plate: Plate) -> None:
    face, tool = plate.spec("1 FacingRough")
    finish, _ = plate.spec("3 FinishFacing")
    setup = plate.prepare("Live refusals", TOP, (face, finish))
    for stage in ("input", "after_selection"):
        bad = replace(
            face,
            name=f"refused {stage}",
            writes=(
                *face.writes,
                ParameterWrite("tp_no_such_parameter", "1 mm", "mm", stage),
            ),
        )
        refused = plate.execute(setup.setup_id, bad, tool)
        assert refused.status != "created" and refused.code == "parameter_refused", (
            refused
        )
        assert refused.operation is None
    made = plate.execute(setup.setup_id, finish, tool)
    assert made.ok, made
    assert plate.operation_names(setup.setup_id) == [finish.name]


def test_a_selection_fusion_will_not_draw_is_refused_and_leaves_nothing(
    plate: Plate,
) -> None:
    face, tool = plate.spec("1 FacingRough")
    assert isinstance(face.selection, CurveSelection)
    bad = replace(
        face,
        name="refused arc",
        selection=replace(
            face.selection, chains=(SelectedChain(REFUSED_ARC, reversed=False),)
        ),
    )
    setup = plate.prepare("Live refused arc", TOP, (bad,))
    [row] = [d for d in setup.drawings if d.key == bad.name]
    assert row.status == "failed" and "refused an arc" in (row.message or ""), row
    refused = plate.execute(setup.setup_id, bad, tool)
    assert refused.status != "created" and refused.operation is None, refused
    assert refused.code == "selection_failed", refused
    assert plate.operation_names(setup.setup_id) == []


def test_kit_notes_are_written_kept_and_removed_as_a_set(plate: Plate) -> None:
    setup = plate.prepare("Live notes", TOP)
    note = ex.Note(
        "live/notes/x#note", "x (note)", "x was not made in Fusion: a live test"
    )

    def replace_notes(notes: list[ex.Note], n: int) -> list[str]:
        rows = plate.fusion.replace_notes(
            setup.setup_id,
            notes,
            workspace_id="live-tests",
            mutation_id=f"notes:{n}",
            document=plate.document,
        )
        return [r.status for r in rows]

    assert replace_notes([note], 1) == ["created"]
    assert plate.operation_names(setup.setup_id) == ["x (note)"]
    assert replace_notes([note], 2) == ["kept"]
    assert replace_notes([], 3) == ["deleted"]
    assert plate.operation_names(setup.setup_id) == []
