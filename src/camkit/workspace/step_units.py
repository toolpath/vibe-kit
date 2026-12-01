"""The length unit a STEP file declares, and the export settings that record it.

Fusion's STEP export declares an inch length unit even though the kit asks for
a metric model, so the capture records what the file says, not what was asked.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

UNKNOWN_UNIT = "unknown"
LENGTH_UNITS = ("inch", "mm", "cm", "m", "um", "km", "foot", UNKNOWN_UNIT)
"""Every value :func:`step_length_unit` can return; captures are looked up by it."""

_SI_PREFIX = {"MILLI": "mm", "CENTI": "cm", "$": "m", "MICRO": "um", "KILO": "km"}
_CONVERSION = re.compile(r"CONVERSION_BASED_UNIT\('([A-Z_ ]+)'")
_SI = re.compile(r"SI_UNIT\((\.[A-Z]+\.|\$),\.METRE\.\)")
_CHUNK = 1 << 16


def _unit_of(statement: str) -> str | None:
    """The unit of a STEP statement that declares a length unit, else None."""
    compact = statement.upper().replace(" ", "")
    if "LENGTH_UNIT()" not in compact:
        return None
    conversion = _CONVERSION.search(statement.upper())
    if conversion:
        return conversion.group(1).strip().lower()
    si = _SI.search(compact)
    if si:
        prefix = si.group(1).strip(".")
        return _SI_PREFIX.get(prefix, f"{prefix.lower()}m")
    return None


def step_length_unit(path: Path) -> str:
    """The length unit ``path`` declares, or ``"unknown"``.

    Reads statement by statement and stops at the first length unit, so a large
    file is not loaded whole.
    """
    unit = _first_unit(path)
    return unit if unit in LENGTH_UNITS else UNKNOWN_UNIT


def _first_unit(path: Path) -> str | None:
    pending = ""
    with path.open("r", encoding="latin-1") as stream:
        while chunk := stream.read(_CHUNK):
            *done, pending = (pending + chunk).split(";")
            for statement in done:
                unit = _unit_of(statement)
                if unit is not None:
                    return unit
    return _unit_of(pending)


def export_settings(unit: str) -> str:
    """The capture's export settings: the format, frame and true length unit."""
    return json.dumps(
        {"format": "step", "frame": "component", "units": unit},
        separators=(",", ":"),
    )


def settings_unit(settings: str) -> str | None:
    """The unit an export-settings record carries, or None when unreadable."""
    try:
        value = json.loads(settings).get("units")
    except (ValueError, AttributeError):
        return None
    return value if isinstance(value, str) else None
