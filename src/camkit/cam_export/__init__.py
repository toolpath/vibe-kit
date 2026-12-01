"""Read tp-rs's CAM export: the experimental zip a plan's toolpaths serve.

``Engine.cam_export(plan)`` downloads it; ``read(zip_bytes | Path)`` decodes
it. ``camkit.cam_export.translate`` turns its passes into Fusion operation
specs. The format is tp-rs's, undocumented outside it and liable to change in
any release; ``CamExport.format_version`` and ``producer`` say what was read.

Ported from toolpath/f360-experiments.
"""

from .reader import CamExport, CamExportError, Toolpath, decode_columns, read
from .records import (
    FORMAT_VERSION,
    ActionPlan,
    Curve,
    ExportAction,
    ExportFeature,
    ExportSetup,
    ExportTool,
    LatheSetup,
    MillingAction,
    MillingSetup,
    MillingTool,
    Tactic,
    TurningAction,
    TurningTool,
    UnknownTactic,
)

__all__ = [
    "FORMAT_VERSION",
    "ActionPlan",
    "CamExport",
    "CamExportError",
    "Curve",
    "ExportAction",
    "ExportFeature",
    "ExportSetup",
    "ExportTool",
    "LatheSetup",
    "MillingAction",
    "MillingSetup",
    "MillingTool",
    "Tactic",
    "Toolpath",
    "TurningAction",
    "TurningTool",
    "UnknownTactic",
    "decode_columns",
    "read",
]
