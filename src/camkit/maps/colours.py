"""Which colour each Fusion face of the captured body takes, by the feature type
the plan machines it as.

    colours = plan_feature_colours(maps, plan, faces)
    print(colours.summary())

A region is machined as the feature type of the **last** plan action (plan
order) whose feature, or trimmed feature, holds it: a finish after a rough
wins. A face takes the type of its regions (``maps.region_faces`` at
``floor`` or better). Where they differ it takes its largest machined
region's and is counted ``mixed``; a face no action machines is ``uncut``;
one with no region at the floor is ``unmapped``. A coloured face that also
has a region no action machines is counted ``partly_uncut``. Those two keep their own
appearance. Colours come from an 18-colour palette by sorted type, so a type
keeps its colour while the set of types is the same.

Pure: the skill recipe ``colour_features.py`` applies it in Fusion. From
toolpath/vibe-kit (``loader.color_features``), on the maps instead of a
face-by-face nearest-region search.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from camkit._json import JSONValue
from camkit.engine.records import Plan
from camkit.errors import CamKitError
from camkit.fusion.records import FaceSet
from camkit.ids import RegionIndex

from .build import PartMaps
from .evidence import Confidence, at_least

type RGB = tuple[int, int, int]

APPEARANCE_PREFIX: Final = "Toolpath feature: "
"""Every appearance the colouring makes is named this plus the feature type;
clearing removes exactly those."""

PALETTE: Final[tuple[tuple[str, RGB], ...]] = (
    ("blue", (31, 119, 180)),
    ("orange", (255, 127, 14)),
    ("green", (44, 160, 44)),
    ("red", (214, 39, 40)),
    ("purple", (148, 103, 189)),
    ("brown", (140, 86, 75)),
    ("pink", (227, 119, 194)),
    ("olive", (188, 189, 34)),
    ("cyan", (23, 190, 207)),
    ("navy", (0, 32, 128)),
    ("yellow", (255, 221, 0)),
    ("lime", (150, 230, 60)),
    ("maroon", (128, 0, 32)),
    ("teal", (0, 128, 128)),
    ("magenta", (230, 0, 230)),
    ("tan", (210, 180, 140)),
    ("light blue", (150, 200, 255)),
    ("dark green", (0, 90, 40)),
)


@dataclass(frozen=True, slots=True)
class FeatureColours:
    """Face index -> feature type, the colour of each type, and the faces
    left alone, for one body revision."""

    occurrence_path: str
    body_revision: str
    face_count: int
    faces: Mapping[int, str]
    palette: Mapping[str, tuple[str, RGB]]
    uncut: tuple[int, ...]
    mixed: tuple[int, ...]
    unmapped: tuple[int, ...]
    floor: Confidence
    partly_uncut: tuple[int, ...] = ()
    """Coloured faces that also have a region no action machines."""

    def legend(self) -> dict[str, tuple[str, int]]:
        """Each type's colour name and how many faces take it."""
        counts: dict[str, int] = {}
        for t in self.faces.values():
            counts[t] = counts.get(t, 0) + 1
        return {t: (name, counts.get(t, 0)) for t, (name, _) in self.palette.items()}

    def summary(self) -> str:
        lines = [
            f"{len(self.faces)}/{self.face_count} faces coloured by feature type "
            f"(body revision {self.body_revision}, regions at {self.floor} or better)"
        ]
        lines += [
            f"  {name:10} {t}: {n} faces" for t, (name, n) in self.legend().items()
        ]
        lines.append(
            f"  left alone: {len(self.uncut)} uncut, {len(self.unmapped)} with no "
            f"region at {self.floor}; {len(self.mixed)} coloured by their largest "
            "region (regions of more than one type)"
        )
        if self.partly_uncut:
            lines.append(
                f"  partly uncut: {len(self.partly_uncut)} coloured faces also have "
                "a region no action machines (faces "
                + ", ".join(str(f) for f in self.partly_uncut[:20])
                + (" ..." if len(self.partly_uncut) > 20 else "")
                + ")"
            )
        return "\n".join(lines)

    def fusion_args(self) -> dict[str, JSONValue]:
        """The arguments the recipe's Fusion code takes."""
        by_type: dict[str, list[JSONValue]] = {t: [] for t in self.palette}
        for face, t in sorted(self.faces.items()):
            by_type[t].append(face)
        faces: dict[str, JSONValue] = dict(by_type.items())
        rgb: dict[str, JSONValue] = {
            t: [r, g, b] for t, (_, (r, g, b)) in self.palette.items()
        }
        return {
            "occurrence_path": self.occurrence_path,
            "body_revision": self.body_revision,
            "prefix": APPEARANCE_PREFIX,
            "faces": faces,
            "rgb": rgb,
        }


def region_types(plan: Plan) -> dict[RegionIndex, str]:
    """Each machined region's feature type: that of the last action (plan
    order) whose feature or trimmed feature holds it. Tags the plan cannot
    resolve are skipped."""
    out: dict[RegionIndex, str] = {}
    for action in plan.actions:
        for tag in action.feature_tags:
            try:
                feature = plan.feature(tag)
            except KeyError:
                continue
            for r in feature.region_idxs:
                out[r] = feature.feature_type
    return out


def plan_feature_colours(
    maps: PartMaps, plan: Plan, faces: FaceSet, *, floor: Confidence = "high"
) -> FeatureColours:
    """Colour every face of ``faces`` (the maps' body) by its regions' feature
    type. Raises ``stale_map`` when ``faces`` is not at the maps' revision."""
    if faces.body_revision != maps.keys.body_revision:
        raise CamKitError(
            "stale_map",
            f"The faces are of body revision {faces.body_revision}, the maps of "
            f"{maps.keys.body_revision}; build the maps again with job.maps(...).",
        )
    types = region_types(plan)
    area = {r.idx: r.area_mm2 for r in plan.report.regions}
    coloured: dict[int, str] = {}
    uncut: list[int] = []
    mixed: list[int] = []
    partly: list[int] = []
    unmapped: list[int] = []
    for face in faces:
        regions = [
            link.source
            for link in maps.region_faces.reverse(face.index)
            if at_least(link.confidence, floor)
        ]
        if not regions:
            unmapped.append(face.index)
            continue
        machined = sorted(
            (r for r in regions if r in types), key=lambda r: (-area.get(r, 0.0), r)
        )
        if not machined:
            uncut.append(face.index)
            continue
        coloured[face.index] = types[machined[0]]
        if len({types[r] for r in machined}) > 1:
            mixed.append(face.index)
        if len(machined) < len(regions):
            partly.append(face.index)
    used = sorted(set(coloured.values()))
    palette = {t: PALETTE[i % len(PALETTE)] for i, t in enumerate(used)}
    return FeatureColours(
        occurrence_path=faces.occurrence_path,
        body_revision=faces.body_revision,
        face_count=len(faces),
        faces=MappingProxyType(coloured),
        palette=MappingProxyType(palette),
        uncut=tuple(uncut),
        mixed=tuple(mixed),
        unmapped=tuple(unmapped),
        floor=floor,
        partly_uncut=tuple(partly),
    )


__all__ = [
    "APPEARANCE_PREFIX",
    "PALETTE",
    "FeatureColours",
    "plan_feature_colours",
    "region_types",
]
