"""Tool motion in part coordinates, with every move classified.

A motion is, per operation, polylines of programmed points (the tool's tip,
see ``tool_shape``) in part coordinates (mm), the tool axis per polyline (tip
to spindle) and a kind per move:

- ``rapid``: positioning at rapid traverse (tp-rs's ``rapid`` flag, G0);
- ``feed``: a fed move that cuts (tp-rs ``Cutting`` sections; every fed G-code
  move, since G-code marks no sections);
- ``plunge``: a fed move straight down the tool axis (within 10 degrees), in a
  cutting section or a drilling cycle;
- ``lead``: a fed move of a tp-rs lead-in/out, approach, retract or
  connection section.

Only ``feed`` and ``plunge`` moves count as machining a surface (``cutting``);
every move is checked for gouges, and rapids separately for collisions.

Two sources: :func:`toolpath_motion` reads tp-rs's own moves from a CAM
export's toolpath columns; ``camkit.verify.gcode`` reads Fusion's posted
G-code into the same shape.

Ported from toolpath/vibe-kit (``verify/motion.py``), typed; move kinds are
new.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Final, Literal

import numpy as np

from camkit.cam_export import CamExport, CamExportError
from camkit.cam_export.records import MillingAction, ToolpathSidecar
from camkit.geometry import Frame

from ._array import F64, I64, Bool

type MoveKind = Literal["rapid", "feed", "plunge", "lead"]
MOVE_KINDS: Final[tuple[MoveKind, ...]] = ("rapid", "feed", "plunge", "lead")
RAPID: Final = 0
FEED: Final = 1
PLUNGE: Final = 2
LEAD: Final = 3
CUTTING_CODES: Final = (FEED, PLUNGE)
PLUNGE_WITHIN_DEG: Final = 10.0
"""A fed move this close to straight down the tool axis is a plunge."""

type Source = Literal["toolpath", "fusion"]


@dataclass(frozen=True, slots=True, eq=False)
class Path:
    """One continuous run of programmed points: ``points`` (n, 3) part mm,
    ``kinds`` (n - 1,) move codes (:data:`RAPID`...), ``axis`` (3,) unit."""

    points: F64
    kinds: I64
    axis: F64

    def __post_init__(self) -> None:
        if self.points.ndim != 2 or self.points.shape[1] != 3:
            raise ValueError("points must be (n, 3)")
        if self.kinds.shape != (max(len(self.points) - 1, 0),):
            raise ValueError("kinds must hold one code per move")

    @property
    def lengths(self) -> F64:
        out: F64 = np.linalg.norm(np.diff(self.points, axis=0), axis=1)
        return out


@dataclass(frozen=True, slots=True, eq=False)
class OperationMotion:
    """One operation's motion and what it may leave.

    ``action`` is the export action index it realises (None when unmatched);
    ``operation_id`` the Fusion native id for posted motion. ``axial_stock`` and
    ``radial_stock`` are the pass's own stocks to leave, ``tolerance`` how far
    it may stray from them. ``notes`` say what the reader could not take in.
    """

    name: str
    source: Source
    action: int | None
    setup: int | None
    tool: str
    axial_stock: float
    radial_stock: float
    tolerance: float
    paths: tuple[Path, ...]
    operation_id: int | None = None
    top: float | None = None
    """The pass's top as WCS z (for the motion comparison), when known."""
    wcs: Frame | None = None
    notes: tuple[str, ...] = field(default=())
    unread: tuple[str, ...] = field(default=())
    """What the reader could not place (posted constructs it does not read);
    a motion with any is incomplete and is not checked."""

    def counts(self) -> dict[MoveKind, int]:
        out: dict[MoveKind, int] = dict.fromkeys(MOVE_KINDS, 0)
        for p in self.paths:
            codes, n = np.unique(p.kinds, return_counts=True)
            for c, k in zip(codes, n, strict=True):
                out[MOVE_KINDS[int(c)]] += int(k)
        return out

    def lengths(self) -> dict[MoveKind, float]:
        out: dict[MoveKind, float] = dict.fromkeys(MOVE_KINDS, 0.0)
        for p in self.paths:
            lengths = p.lengths
            for code, kind in enumerate(MOVE_KINDS):
                out[kind] += float(lengths[p.kinds == code].sum())
        return out

    @property
    def has_cutting(self) -> bool:
        return any(bool(np.isin(p.kinds, CUTTING_CODES).any()) for p in self.paths)

    def line(self) -> str:
        c = self.counts()
        lengths = self.lengths()
        fed = lengths["feed"] + lengths["plunge"] + lengths["lead"]
        ident = (
            f"action {self.action}" if self.action is not None else "unmatched"
        ) + (f", op {self.operation_id}" if self.operation_id is not None else "")
        return (
            f"{self.source} {self.name!r} ({ident}): {c['feed']} feed, "
            f"{c['plunge']} plunge, {c['lead']} lead, {c['rapid']} rapid moves; "
            f"fed {fed:.1f} mm, rapid {lengths['rapid']:.1f} mm"
        )


def unit(v: Sequence[float] | F64) -> F64:
    a = np.asarray(v, dtype=float)
    out: F64 = a / np.linalg.norm(a)
    return out


def classify(
    points: F64, fed_kind: I64, rapid: Bool, axis: F64, *, plunge: Bool | None = None
) -> I64:
    """Move codes: rapid where ``rapid``; else ``fed_kind`` per move, made a
    plunge where the move runs down the axis (and ``plunge`` allows it)."""
    seg = np.diff(points, axis=0)
    length = np.linalg.norm(seg, axis=1)
    down = -(seg @ axis)
    steep = down >= np.cos(math.radians(PLUNGE_WITHIN_DEG)) * np.maximum(length, 1e-12)
    steep &= length > 0
    if plunge is not None:
        steep &= plunge
    out: I64 = np.where(rapid, RAPID, np.where(steep, PLUNGE, fed_kind)).astype(
        np.int64
    )
    return out


def read_columns(data: bytes, sidecar: ToolpathSidecar) -> dict[str, F64]:
    """A toolpath sidecar's columns by name (little-endian, back to back), as
    float arrays of shape (count, width)."""
    out: dict[str, F64] = {}
    offset = 0
    for c in sidecar.columns:
        dtype = np.dtype("<f8") if c.type == "f64" else np.dtype("<u4")
        n = c.count * c.width
        if offset + n * dtype.itemsize > len(data):
            raise CamExportError(
                "cam_export_inconsistent",
                f"{sidecar.file}: column {c.name} overruns the file",
            )
        values = np.frombuffer(data, dtype=dtype, count=n, offset=offset)
        out[c.name] = values.astype(np.float64).reshape(c.count, c.width)
        offset += n * dtype.itemsize
    for name in ("points", "rapid"):
        if name not in out:
            raise CamExportError(
                "cam_export_inconsistent", f"{sidecar.file}: no {name} column"
            )
    return out


def toolpath_motion(export: CamExport, action: MillingAction) -> OperationMotion:
    """One milling action's calculated moves, as tp-rs states them; no paths
    where the action has no toolpath (refused, or the job was only planned)."""
    setup = export.setup_of(action)
    axis = unit(setup.wcs.z_axis.as_tuple())
    plan = action.plan
    sidecar = None if plan is None else plan.toolpath
    paths: list[Path] = []
    notes: list[str] = []
    if action.failed is not None:
        notes.append(f"tp-rs reported the action failed: {action.failed}")
    if sidecar is None:
        notes.append("the action has no toolpath in the export")
    else:
        cols = read_columns(export.entry(sidecar.file), sidecar)
        points, rapid = cols["points"], cols["rapid"][:, 0] != 0
        for s in sidecar.sections:
            start, end = s.start, min(s.end, len(points))
            if end - start < 2:
                continue
            # A section's first point repeats the last before it; the move into
            # point i is rapid where rapid[i] is.
            pts = points[start:end]
            moves_rapid = rapid[start + 1 : end]
            cutting = s.kind == "Cutting"
            fed = np.full(end - start - 1, FEED if cutting else LEAD, dtype=np.int64)
            plunge = np.full(end - start - 1, cutting, dtype=bool)
            kinds = classify(pts, fed, moves_rapid, axis, plunge=plunge)
            paths.append(Path(pts, kinds, axis))
    return OperationMotion(
        name=f"{action.index} {action.intent}",
        source="toolpath",
        action=action.index,
        setup=action.setup,
        tool=str(action.tool),
        axial_stock=action.axial_stock_to_leave,
        radial_stock=action.radial_stock_to_leave,
        tolerance=0.0 if plan is None else plan.tolerance,
        paths=tuple(paths),
        top=None if plan is None else plan.heights.top,
        wcs=setup.wcs,
        notes=tuple(notes),
    )


def export_motions(export: CamExport) -> tuple[OperationMotion, ...]:
    """Every milling action's motion, in machining order."""
    return tuple(toolpath_motion(export, a) for a in export.milling_actions())


__all__ = [
    "CUTTING_CODES",
    "FEED",
    "LEAD",
    "MOVE_KINDS",
    "PLUNGE",
    "RAPID",
    "MoveKind",
    "OperationMotion",
    "Path",
    "Source",
    "classify",
    "export_motions",
    "read_columns",
    "toolpath_motion",
    "unit",
]
