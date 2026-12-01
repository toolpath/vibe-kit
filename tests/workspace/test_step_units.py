"""The length unit read from a STEP file's own declaration."""

from __future__ import annotations

from pathlib import Path

import pytest

from camkit.workspace.step_units import (
    LENGTH_UNITS,
    export_settings,
    settings_unit,
    step_length_unit,
)

PLATE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "plate"
    / "cam_export"
    / "plate_a_top"
    / "part.step"
)
HEADER = "ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\n"
ANGLE = "#11=(NAMED_UNIT(*)PLANE_ANGLE_UNIT()SI_UNIT($,.RADIAN.));\n"


def _step(tmp_path: Path, units: str) -> Path:
    path = tmp_path / "part.step"
    path.write_text(HEADER + units + ANGLE + "ENDSEC;\nEND-ISO-10303-21;\n")
    return path


@pytest.mark.parametrize(
    ("declaration", "unit"),
    [
        ("#10=(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.MILLI.,.METRE.));\n", "mm"),
        ("#10=(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.CENTI.,.METRE.));\n", "cm"),
        ("#10=(LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT($, .METRE.));\n", "m"),
        (
            "#9=LENGTH_MEASURE_WITH_UNIT(LENGTH_MEASURE(25.4),#8);\n"
            "#10=(CONVERSION_BASED_UNIT('INCH',#9)LENGTH_UNIT()NAMED_UNIT(#12));\n",
            "inch",
        ),
        (
            "#10=(\n  CONVERSION_BASED_UNIT('INCH', #9)\n  LENGTH_UNIT()\n"
            "  NAMED_UNIT(#12)\n);\n",
            "inch",
        ),
        ("#10=SOMETHING_ELSE();\n", "unknown"),
    ],
)
def test_the_declared_length_unit_is_read(
    tmp_path: Path, declaration: str, unit: str
) -> None:
    assert step_length_unit(_step(tmp_path, declaration)) == unit
    assert unit in LENGTH_UNITS


def test_an_angle_conversion_unit_is_not_the_length_unit(tmp_path: Path) -> None:
    angle = "#9=(CONVERSION_BASED_UNIT('DEGREE',#8)NAMED_UNIT(#7)PLANE_ANGLE_UNIT());\n"
    length = "#10=(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.MILLI.,.METRE.));\n"
    assert step_length_unit(_step(tmp_path, angle + length)) == "mm"


def test_the_unit_is_found_beyond_the_first_read_chunk(tmp_path: Path) -> None:
    filler = "#1=CARTESIAN_POINT('',(0.,0.,0.));\n" * 4000  # > 64 KiB
    unit = "#10=(CONVERSION_BASED_UNIT('INCH',#9)LENGTH_UNIT()NAMED_UNIT(#12));\n"
    assert step_length_unit(_step(tmp_path, filler + unit)) == "inch"


def test_the_plate_fixture_declares_millimetres() -> None:
    assert step_length_unit(PLATE) == "mm"


def test_the_recorded_settings_carry_the_true_unit() -> None:
    assert export_settings("inch") == (
        '{"format":"step","frame":"component","units":"inch"}'
    )
    assert settings_unit(export_settings("inch")) == "inch"
    # Rows written before the unit was read recorded "mm" for an inch STEP.
    assert settings_unit('{"format":"step","frame":"component","units":"mm"}') == "mm"
    assert settings_unit("{}") is None and settings_unit("not json") is None


@pytest.mark.parametrize(
    "declaration",
    [
        "#10=(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.NANO.,.METRE.));\n",
        "#10=(CONVERSION_BASED_UNIT('MIL',#9)LENGTH_UNIT()NAMED_UNIT(#12));\n",
    ],
)
def test_a_unit_outside_the_lookup_list_reads_as_unknown(
    tmp_path: Path, declaration: str
) -> None:
    # Captures are looked up under every LENGTH_UNITS value, so a unit outside
    # it would be recorded under a key no lookup finds and re-exported forever.
    assert step_length_unit(_step(tmp_path, declaration)) == "unknown"
