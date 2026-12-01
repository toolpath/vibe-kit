"""The preset map a Fusion tool library is planned under (the Engine API's
``PresetMap`` for its crib entry): per purpose, preset names in precedence
order, built from the names the library's tools state, under three
conventions, most specific first:

- the legacy app's, which tp-rs reads by default: ``AluWrought_Adaptive_Rough``,
  ``LowCSteel_Slot``, and aluminium's older ``Alu_heavy_roughing``;
- Fusion's own samples': ``<Material> - <Operation>``, the operation one of
  Drilling, Roughing, Slotting and Finishing;
- a tool's default preset: Fusion's own default names, or a name every tool
  of the library states that neither convention gives (a Fusion in another
  language). A tool's first preset is no default by its place.

Ported from toolpath/f360-experiments (``tool_library.py``), typed.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence

from camkit._json import arr, obj
from camkit.engine.inputs import PRESET_PURPOSES, Material
from camkit.errors import InvalidInput

DEFAULT_NAMES = ("Default preset", "Default Preset", "Vorgabe-Voreinstellung")
"""Fusion's default preset names: its samples' two spellings and a German Fusion's."""

CONVENTION = re.compile(
    r"^(AluWrought|LowCSteel|StainlessSteel|Alu)_|^.+ - (Drilling|Roughing|Slotting|Finishing)$"
)
"""A name of either convention: it prices a purpose for a material, no default."""

PURPOSES: tuple[str, ...] = tuple(PRESET_PURPOSES.values())
"""The Engine API ``PresetMap`` keys (wire names), in its order."""

LEGACY_PREFIXES: Mapping[Material, str] = {
    "Aluminum": "AluWrought",
    "LowCarbonSteel": "LowCSteel",
    "StainlessSteel": "StainlessSteel",
}
FUSION_MATERIALS: Mapping[Material, str] = {
    "Aluminum": "Aluminum",
    "LowCarbonSteel": "Low Carbon Steel",
    "StainlessSteel": "Stainless Steel",
}

LEGACY_TOKENS: Mapping[str, tuple[str, ...]] = {
    "face": ("Face_Finish_Preferred", "Face_Finish"),
    "faceRough": ("Face_Rough_Preferred", "Face_Rough"),
    "floorFinish": ("Floor_Finish",),
    "wallFinish": ("Wall_Finish",),
    "surface": ("Surface",),
    "holeFinish": ("Bore_Finish",),
    "holeRough": ("Bore_Rough",),
    "traditionalRough": ("Traditional_Rough",),
    "adaptiveRough": ("Adaptive_Rough",),
    "slot": ("Slot",),
    "drill": ("Drill",),
    "chamfer": ("Chamfer",),
    "keyseat": ("Keyseat",),
    "tap": ("Tap",),
}
"""The legacy app's names, ``<prefix>_<token>``: a purpose's tokens, preferred first."""

OLDER_ALUMINUM: Mapping[str, str] = {
    "face": "Alu_facing",
    "faceRough": "Alu_facing_rough",
    "floorFinish": "Alu_floor_finishing",
    "wallFinish": "Alu_wall_finishing",
    "surface": "Alu_surfacing",
    "holeFinish": "Alu_bore_finishing",
    "holeRough": "Alu_bore_roughing",
    "traditionalRough": "Alu_heavy_roughing",
    "adaptiveRough": "Alu_heavy_roughing",
    "slot": "Alu_slotting",
    "chamfer": "Alu_chamfer",
    "keyseat": "Alu_keyseat",
    "dovetail": "Alu_dovetail",
    "tap": "Alu_tapping",
    "threadMill": "Alu_thread_milling",
}
"""The legacy app's older aluminium names, after its current ones."""

FUSION_OPERATIONS: Mapping[str, str] = {
    "face": "Finishing",
    "wallFinish": "Finishing",
    "floorFinish": "Finishing",
    "surface": "Finishing",
    "holeFinish": "Finishing",
    "chamfer": "Finishing",
    "holeRough": "Roughing",
    "traditionalRough": "Roughing",
    "adaptiveRough": "Roughing",
    "faceRough": "Roughing",
    "slot": "Slotting",
    "drill": "Drilling",
}
"""Fusion's sample operation per purpose; others read only a tool's default."""


def presets_of(tool: object) -> list[str]:
    """The preset names a library ``data`` entry states, in its order."""
    if not isinstance(tool, dict):
        return []
    start = tool.get("start-values")
    raw = start.get("presets") if isinstance(start, dict) else None
    if not isinstance(raw, list):
        return []
    names = []
    for p in raw:
        name = p.get("name") if isinstance(p, dict) else None
        if isinstance(name, str) and name:
            names.append(name)
    return names


def default_names(tools: Sequence[object]) -> list[str]:
    """The names tools give their default preset, most common first."""
    stating = [set(presets_of(t)) for t in tools if presets_of(t)]
    if not stating:
        return []
    everywhere = set.intersection(*stating)
    counts = Counter(name for names in stating for name in names)
    return [
        name
        for name, _ in counts.most_common()
        if name in DEFAULT_NAMES or (name in everywhere and not CONVENTION.search(name))
    ]


def preset_map(library: object, material: str = "Aluminum") -> dict[str, list[str]]:
    """The ``PresetMap`` for ``library`` (Fusion's tool library JSON) and a job
    cut from ``material``: per purpose, the library's legacy names for that
    material, then Fusion's, then its tools' defaults. A purpose with no name
    stated is left out (the job's material prices it)."""
    prefix = next((v for k, v in LEGACY_PREFIXES.items() if k == material), None)
    fusion_material = next(
        (v for k, v in FUSION_MATERIALS.items() if k == material), None
    )
    if prefix is None or fusion_material is None:
        raise InvalidInput("invalid_material", f"no material {material!r}")
    data = obj(library, "library").get("data") if isinstance(library, dict) else None
    tools = [] if data is None else list(arr(data, "library.data"))
    stated = {name for t in tools for name in presets_of(t)}
    defaults = default_names(tools)
    presets: dict[str, list[str]] = {}
    for purpose in PURPOSES:
        names = [f"{prefix}_{token}" for token in LEGACY_TOKENS.get(purpose, ())]
        if material == "Aluminum" and purpose in OLDER_ALUMINUM:
            names.append(OLDER_ALUMINUM[purpose])
        if purpose in FUSION_OPERATIONS:
            names.append(f"{fusion_material} - {FUSION_OPERATIONS[purpose]}")
        names += defaults
        read = list(dict.fromkeys(n for n in names if n in stated))
        if read:
            presets[purpose] = read
    return presets
