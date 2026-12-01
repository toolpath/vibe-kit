"""The preset map a Fusion tool library is planned under.

Ported from toolpath/f360-experiments ``tests/test_tool_library.py``.
"""

from __future__ import annotations

import pytest
from toolpath.generated.models import PresetMap

from camkit.cam_export.translate import presets
from camkit.errors import InvalidInput


def tool(*names: str, kind: str = "flat end mill") -> dict[str, object]:
    return {"type": kind, "start-values": {"presets": [{"name": n} for n in names]}}


def library(*tools: dict[str, object]) -> dict[str, object]:
    return {"data": list(tools)}


def test_purposes_are_the_api_preset_map_keys() -> None:
    # Every purpose round-trips through the SDK's closed PresetMap, in order.
    decoded = PresetMap.from_dict({p: ["x"] for p in presets.PURPOSES})
    assert list(decoded.to_dict()) == list(presets.PURPOSES)
    assert len(presets.PURPOSES) == 16


def test_a_shops_one_default_preset_prices_every_purpose() -> None:
    shop = library(
        tool("Vorgabe-Voreinstellung"), tool("Vorgabe-Voreinstellung", kind="drill")
    )
    assert presets.preset_map(shop) == {
        p: ["Vorgabe-Voreinstellung"] for p in presets.PURPOSES
    }


def test_fusions_samples_name_the_material_and_the_operation() -> None:
    drill = tool(
        "Default preset",
        "Aluminum - Drilling",
        "Low Carbon Steel - Drilling",
        kind="drill",
    )
    endmill = tool(
        "Default preset",
        "Aluminum - Roughing",
        "Aluminum - Slotting",
        "Aluminum - Finishing",
        "Low Carbon Steel - Roughing",
    )
    got = presets.preset_map(library(drill, endmill))
    assert got["drill"] == ["Aluminum - Drilling", "Default preset"]
    assert got["adaptiveRough"] == ["Aluminum - Roughing", "Default preset"]
    assert got["slot"] == ["Aluminum - Slotting", "Default preset"]
    assert got["wallFinish"] == ["Aluminum - Finishing", "Default preset"]
    assert got["tap"] == ["Default preset"]
    steel = presets.preset_map(library(drill, endmill), "LowCarbonSteel")
    assert steel["drill"] == ["Low Carbon Steel - Drilling", "Default preset"]
    assert steel["slot"] == ["Default preset"]


def test_the_legacy_apps_names_come_first_its_preferred_ahead() -> None:
    legacy = library(
        tool(
            "AluWrought_Face_Finish",
            "AluWrought_Face_Finish_Preferred",
            "AluWrought_Adaptive_Rough",
            "Alu_heavy_roughing",
            "Aluminum - Roughing",
        ),
        tool("Alu_slotting"),
    )
    got = presets.preset_map(legacy)
    assert got["face"] == ["AluWrought_Face_Finish_Preferred", "AluWrought_Face_Finish"]
    assert got["adaptiveRough"] == [
        "AluWrought_Adaptive_Rough",
        "Alu_heavy_roughing",
        "Aluminum - Roughing",
    ]
    assert got["slot"] == ["Alu_slotting"]
    assert "slot" not in presets.preset_map(legacy, "StainlessSteel")
    assert "wallFinish" not in got


def test_tools_defaults_are_read_most_common_first() -> None:
    mixed = library(
        tool("Default Preset"), tool("Default preset"), tool("Default preset")
    )
    assert presets.preset_map(mixed)["slot"] == ["Default preset", "Default Preset"]


def test_a_name_every_tool_states_is_a_default_but_one_some_state_is_not() -> None:
    shop = library(tool("Préréglage par défaut", "17-4"), tool("Préréglage par défaut"))
    assert presets.preset_map(shop)["slot"] == ["Préréglage par défaut"]
    drills = library(
        tool("Aluminum - Drilling", kind="drill"),
        tool("Aluminum - Drilling", kind="drill"),
    )
    assert presets.preset_map(drills) == {"drill": ["Aluminum - Drilling"]}


def test_a_library_stating_no_preset_maps_nothing() -> None:
    assert presets.preset_map(library(tool(), {"type": "probe"})) == {}
    assert presets.preset_map({}) == {}


def test_a_material_the_api_has_no_chart_for_is_refused() -> None:
    with pytest.raises(InvalidInput, match="no material 'Titanium'"):
        presets.preset_map(library(tool("Default preset")), "Titanium")
