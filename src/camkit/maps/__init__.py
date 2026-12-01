"""Forward and reverse maps between Toolpath data and the Fusion document.

    with Workspace.active() as job:
        maps = job.maps(report, plan)        # built once, cached in the workspace
        print(maps.summary())
        print(maps.face(10).summary())       # regions, features, actions, operations
        print(maps.action(action_id).summary())

Every link carries :class:`Evidence` with a :data:`Confidence`
(``exact``/``high``/``medium``/``low``/``ambiguous``/``none``). Region to face
is geometric until the Engine names a region's source face; see
``camkit.maps.regions``.
"""

from .analytic import AnalyticFaces, analytic_probe
from .build import PartMaps, Related, View, build_part_maps
from .evidence import (
    CONFIDENCES,
    Confidence,
    Evidence,
    Link,
    LinkMap,
    Method,
    at_least,
)
from .records import (
    MAPS_VERSION,
    DocumentToolRef,
    FeatureFaces,
    LibraryEntryRef,
    MapKeys,
    NativeRecord,
    SupportGeometry,
    ToolMatch,
)
from .regions import (
    FaceVote,
    RegionMatch,
    RegionMatches,
    RegionSample,
    match_regions,
    sample_regions,
)
from .step_faces import SheetFaceMatch, StepFace, match_sheet_faces, read_step_faces
from .support import SupportSet

__all__ = [
    "CONFIDENCES",
    "MAPS_VERSION",
    "AnalyticFaces",
    "Confidence",
    "DocumentToolRef",
    "Evidence",
    "FaceVote",
    "FeatureFaces",
    "LibraryEntryRef",
    "Link",
    "LinkMap",
    "MapKeys",
    "Method",
    "NativeRecord",
    "PartMaps",
    "RegionMatch",
    "RegionMatches",
    "RegionSample",
    "Related",
    "SheetFaceMatch",
    "StepFace",
    "SupportGeometry",
    "SupportSet",
    "ToolMatch",
    "View",
    "analytic_probe",
    "at_least",
    "build_part_maps",
    "match_regions",
    "match_sheet_faces",
    "read_step_faces",
    "sample_regions",
]
