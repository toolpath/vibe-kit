"""The STEP face reader and sheet matching on plate A's CAM export."""

from __future__ import annotations

import math

import pytest

from camkit.maps import match_sheet_faces, read_step_faces

from . import plate

EXPORT = plate.PLATE / "cam_export" / "plate_a_top"


def test_the_pocket_sheet_matches_the_pocket_faces() -> None:
    sheet = read_step_faces((EXPORT / "surfaces" / "1.step").read_bytes())
    assert [f.surface_type for f in sheet].count("cylinder") == 4
    assert len(sheet) == 9
    matches = match_sheet_faces(sheet, plate.kit_faces())
    assert [m.faces for m in matches] == [(i,) for i in range(2, 11)]
    assert all(m.max_offset_mm is not None and m.max_offset_mm < 1e-9 for m in matches)


def test_the_exported_part_keeps_fusions_face_order() -> None:
    """tp-rs writes ``part.step`` in the uploaded file's face order, the same
    as Fusion's ``body.faces``; its regions number the faces the other way."""
    part = read_step_faces((EXPORT / "part.step").read_bytes())
    matches = match_sheet_faces(part, plate.kit_faces())
    assert [m.faces for m in matches] == [(i,) for i in range(21)]


def test_a_face_of_another_body_matches_nothing() -> None:
    sheet = read_step_faces((EXPORT / "surfaces" / "1.step").read_bytes())
    faces = plate.kit_faces()
    others = type(faces)(
        faces.occurrence_path,
        faces.body_name,
        faces.body_revision,
        tuple(f for f in faces if f.index not in range(2, 11)),
    )
    assert all(m.faces == () for m in match_sheet_faces(sheet, others))


_CONE_STEP = """ISO-10303-21;
HEADER;
ENDSEC;
DATA;
#1=CARTESIAN_POINT('',(0.,0.,0.001));
#2=DIRECTION('',(0.,0.,1.));
#3=DIRECTION('',(1.,0.,0.));
#4=AXIS2_PLACEMENT_3D('',#1,#2,#3);
#5=CONICAL_SURFACE('',#4,0.002,45.);
#6=ADVANCED_FACE('',(),#5,.T.);
#7=(NAMED_UNIT(*)PLANE_ANGLE_UNIT()SI_UNIT($,.RADIAN.));
#8=PLANE_ANGLE_MEASURE_WITH_UNIT(PLANE_ANGLE_MEASURE(0.0174532925),#7);
#9=(CONVERSION_BASED_UNIT('DEGREE',#8)NAMED_UNIT(#10)PLANE_ANGLE_UNIT());
#10=DIMENSIONAL_EXPONENTS(0.,0.,0.,0.,0.,0.,0.);
#11=(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT($,.METRE.));
ENDSEC;
END-ISO-10303-21;
"""


def test_a_file_in_metres_and_degrees_reads_in_mm_and_degrees() -> None:
    """A degree is a conversion of the radian, which the file names too: it
    read as radians (45 -> 2578 deg). Metres read as mm (x1000 short)."""
    [cone] = read_step_faces(_CONE_STEP)
    assert cone.surface_type == "cone"
    assert cone.half_angle_deg == 45.0
    assert cone.radius_mm == 2.0
    assert cone.origin is not None and cone.origin.z == 1.0
    in_radians = _CONE_STEP.replace("45.)", f"{math.pi / 4!r})").replace(
        "#9=(CONVERSION_BASED_UNIT('DEGREE',#8)NAMED_UNIT(#10)PLANE_ANGLE_UNIT());",
        "",
    )
    [cone] = read_step_faces(in_radians)
    assert cone.half_angle_deg == pytest.approx(45.0)
