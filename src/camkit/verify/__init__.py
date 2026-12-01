"""Motion verification: gouges, uncut surface, shank/holder contact and rapid
collisions, measured by sweeping each tool along its motion over samples of
the part's analysis mesh. Every finding names its region (and, with
``camkit.maps``, its Fusion faces and features).

    from camkit.verify import sample_surface, verify_motion

    surface = sample_surface(mesh, report.regions)
    result = verify_motion(surface, export, report=report, plan=plan)
    print(result.summary())

Two motion sources go through the same check: Toolpath's own moves from the
CAM export (``export_motions``) and Fusion's posted G-code
(``gcode.parse`` + ``gcode.posted_motion``). ``MotionReport.not_verified``
lists what is never checked (fixtures, machine kinematics, stock removal):
a report without findings is not a claim that a program is collision-free.

Ported from toolpath/vibe-kit (``verify/``), typed and extended.
"""

from .check import CheckParameters, RegionResult, SurfaceCheck, check
from .compare import Deviation, Stray, compare
from .gcode import Program, parse, posted_motion
from .motion import (
    MOVE_KINDS,
    MoveKind,
    OperationMotion,
    Path,
    export_motions,
    toolpath_motion,
)
from .report import (
    NOT_PROOF,
    NOT_VERIFIED,
    ExpectedUnmachined,
    FaceRef,
    Finding,
    MotionReport,
    NotCheckedItem,
    OperationSummary,
    RegionSummary,
    plan_expectations,
    verify_motion,
)
from .surface import Surface, sample_surface
from .tool_shape import NotChecked, ToolShape, tool_shape

__all__ = [
    "MOVE_KINDS",
    "NOT_PROOF",
    "NOT_VERIFIED",
    "CheckParameters",
    "Deviation",
    "ExpectedUnmachined",
    "FaceRef",
    "Finding",
    "MotionReport",
    "MoveKind",
    "NotChecked",
    "NotCheckedItem",
    "OperationMotion",
    "OperationSummary",
    "Path",
    "Program",
    "RegionResult",
    "RegionSummary",
    "Stray",
    "Surface",
    "SurfaceCheck",
    "ToolShape",
    "check",
    "compare",
    "export_motions",
    "parse",
    "plan_expectations",
    "posted_motion",
    "sample_surface",
    "tool_shape",
    "toolpath_motion",
    "verify_motion",
]
