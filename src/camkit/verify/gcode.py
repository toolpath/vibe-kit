"""Posted G-code (Fanuc dialect, as Fusion's generic ``fanuc.cps`` writes it)
read into classified moves, then mapped into part coordinates.

Read: G0/G1/G2/G3 (arcs by I/J/K centre offsets or R radius, in the G17/G18/G19
plane, helical where the third axis moves), G90/G91, G20/G21, G43/G49 (tool
length compensation: positions are the tip only while it is on), T/M6 tool
changes, F, the drilling cycles G73/G74/G76/G81-G89 with G98/G99 and G80, and
the Fanuc tilted work plane ``G68.2 X Y Z I J K`` (Euler ZXZ) with G53.1/G69,
which is how a 3+2 operation posts without a machine definition.

Not read, and said so in :attr:`Program.unsupported` rather than guessed:
rotary axis positions (A/B/C words; mapping them needs the machine's
kinematics), G68 rotation, G51 scaling, cutter radius compensation (G41/G42:
the programmed path is then not the tool centre), tool centre point control
(G43.4/G43.5, simultaneous 5-axis), G28/G30/G53 machine-coordinate moves (the
position is unknown until the next absolute move), and subprograms (M98).

Ported and extended from toolpath/vibe-kit (``devtools/compare.py``
``parse_gcode``/``arc``/``to_pcs``).
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Final

import numpy as np

from camkit.geometry import Frame

from ._array import F64, I64
from .motion import FEED, PLUNGE, RAPID, OperationMotion, Path, Source, classify

ARC_CHORD_MM: Final = 0.005
"""Arcs are split into chords this close to the arc."""
CANNED_CYCLES: Final = frozenset({73, 74, 76, 81, 82, 83, 84, 85, 86, 87, 88, 89})
FEED_RETRACT_CYCLES: Final = frozenset({74, 84, 85, 89})
"""Cycles that leave the hole at feed (tapping, boring)."""
INCH_MM: Final = 25.4
# Per arc plane: the two axes it turns in (their cross product is the plane's
# normal), and the centre-offset word of each.
PLANES: Final = {17: ((0, 1), "IJ"), 18: ((2, 0), "KI"), 19: ((1, 2), "JK")}
_WORD = re.compile(r"([A-Z])\s*([-+]?(?:\d+\.?\d*|\.\d+))")
_COMMENT = re.compile(r"\(.*?\)|;.*$")


@dataclass(frozen=True, slots=True, eq=False)
class ProgramPath:
    """A continuous run in the program's WCS (mm): ``points`` (n, 3), a move
    code per move, the tool number, and the tilted work plane (a rotation
    whose columns are the plane's axes in the WCS, and its origin) or None."""

    points: F64
    kinds: I64
    tool: int | None
    plane_rotation: F64 | None
    plane_origin: F64 | None


@dataclass(frozen=True, slots=True)
class Program:
    """A parsed program. ``unsupported`` lists what was not read (and where);
    ``notes`` other facts (units, compensation)."""

    paths: tuple[ProgramPath, ...]
    tools: tuple[int, ...]
    lines: int
    unsupported: tuple[str, ...] = ()
    notes: tuple[str, ...] = field(default=())

    @property
    def readable(self) -> bool:
        """Nothing the reader could not place: no unsupported construct."""
        return not self.unsupported


def euler_zxz(alpha: float, beta: float, gamma: float) -> F64:
    """Rotation of a Fanuc G68.2 tilted work plane: rotating Euler ZXZ, deg."""

    def rz(t: float) -> F64:
        c, s = math.cos(math.radians(t)), math.sin(math.radians(t))
        return np.array([[c, -s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]])

    def rx(t: float) -> F64:
        c, s = math.cos(math.radians(t)), math.sin(math.radians(t))
        return np.array([[1.0, 0.0, 0.0], [0.0, c, -s], [0.0, s, c]])

    out: F64 = rz(alpha) @ rx(beta) @ rz(gamma)
    return out


def arc_points(
    start: F64,
    end: F64,
    centre_offsets: tuple[float | None, float | None, float | None],
    radius: float | None,
    plane: int,
    ccw: bool,
) -> list[F64]:
    """Points along an arc after ``start``, through ``end``; the axis off the
    plane moves linearly (a helix). Raises ValueError for an impossible arc."""
    (a, b), _ = PLANES[plane]
    w = 3 - a - b
    if radius is not None:
        dx, dy = end[a] - start[a], end[b] - start[b]
        chord = math.hypot(dx, dy)
        if chord == 0 or chord > 2 * abs(radius) + 1e-6:
            raise ValueError(f"an R arc of radius {radius} cannot span {chord:.4f}")
        h = math.sqrt(max(radius * radius - chord * chord / 4, 0.0))
        # Left of the chord for a CCW arc under 180 degrees; R < 0 takes the long way.
        side = 1.0 if ccw == (radius > 0) else -1.0
        ca = start[a] + dx / 2 - side * h * dy / chord
        cb = start[b] + dy / 2 + side * h * dx / chord
        r = abs(radius)
    else:
        oa, ob = centre_offsets[a], centre_offsets[b]
        ca, cb = start[a] + (oa or 0.0), start[b] + (ob or 0.0)
        r = math.hypot(start[a] - ca, start[b] - cb)
    a0 = math.atan2(start[b] - cb, start[a] - ca)
    a1 = math.atan2(end[b] - cb, end[a] - ca)
    sweep = a1 - a0
    if ccw and sweep <= 1e-12:
        sweep += 2 * math.pi
    if not ccw and sweep >= -1e-12:
        sweep -= 2 * math.pi
    step = 2 * math.acos(max(-1.0, 1 - ARC_CHORD_MM / r)) if r > ARC_CHORD_MM else 7.0
    n = max(2, math.ceil(abs(sweep) / max(step, 1e-6)))
    out: list[F64] = []
    for i in range(1, n + 1):
        t = i / n
        angle = a0 + sweep * t
        p = np.zeros(3)
        p[a] = ca + r * math.cos(angle)
        p[b] = cb + r * math.sin(angle)
        p[w] = start[w] + (end[w] - start[w]) * t
        out.append(p)
    out[-1] = end.copy()
    return out


def _words(line: str) -> Iterator[tuple[str, float]]:
    for letter, number in _WORD.findall(line):
        yield letter, float(number)


class _Builder:
    """Accumulates runs: a run breaks on unknown positions, tool and plane
    changes."""

    def __init__(self) -> None:
        self.paths: list[ProgramPath] = []
        self.points: list[F64] = []
        self.kinds: list[int] = []
        self.tool: int | None = None
        self.rotation: F64 | None = None
        self.origin: F64 | None = None

    def flush(self) -> None:
        if len(self.points) >= 2:
            self.paths.append(
                ProgramPath(
                    np.array(self.points),
                    np.array(self.kinds, dtype=np.int64),
                    self.tool,
                    self.rotation,
                    self.origin,
                )
            )
        self.points, self.kinds = [], []

    def move(self, start: F64, ends: list[F64], kind: int) -> None:
        if not self.points:
            self.points.append(start.copy())
        for e in ends:
            self.points.append(e.copy())
            self.kinds.append(kind)


def parse(text: str) -> Program:
    """Read a posted program into runs of classified moves (WCS mm)."""
    out = _Builder()
    pos = np.zeros(3)
    known = [False, False, False]
    modal, plane, absolute, scale = 0, 17, True, 1.0
    retract_to_initial, cycle_initial, cycle_r, cycle_z = True, 0.0, 0.0, 0.0
    pending_tool: int | None = None
    pending_plane: tuple[F64, F64] | None = None
    length_comp = False
    tools: list[int] = []
    unsupported: dict[str, list[int]] = {}
    notes: set[str] = set()
    lines = text.splitlines()

    def flag(what: str, number: int) -> None:
        unsupported.setdefault(what, []).append(number)

    for number, raw in enumerate(lines, start=1):
        line = _COMMENT.sub("", raw).upper().strip()
        if not line or (line.startswith(("%", "O")) and "G" not in line):
            continue
        gs: list[float] = []
        ms: list[int] = []
        words: dict[str, float] = {}
        for letter, value in _words(line):
            if letter == "G":
                gs.append(value)
            elif letter == "M":
                ms.append(int(value))
            elif letter != "N":
                words[letter] = value
        gi = [round(g * 10) for g in gs]  # G53.1 -> 531, G68.2 -> 682, G43.4 -> 434
        for g in gi:
            if g in (0, 10, 20, 30):
                modal = g // 10
            elif g in (170, 180, 190):
                plane = g // 10
            elif g == 900:
                absolute = True
            elif g == 910:
                absolute = False
            elif g == 200:
                scale = INCH_MM
                notes.add("inch program (G20), read as mm")
            elif g == 210:
                scale = 1.0
            elif g == 430:
                length_comp = True
            elif g == 490:
                length_comp = False
            elif g == 980:
                retract_to_initial = True
            elif g == 990:
                retract_to_initial = False
            elif g == 800:
                if modal in CANNED_CYCLES:
                    modal = 0
            elif g // 10 in CANNED_CYCLES and g % 10 == 0:
                if modal not in CANNED_CYCLES:
                    cycle_initial = pos[2]
                modal = g // 10
            elif g == 682:
                euler = (words.get("I", 0.0), words.get("J", 0.0), words.get("K", 0.0))
                origin = np.array(
                    [words.get(k, 0.0) * scale for k in "XYZ"], dtype=float
                )
                pending_plane = (euler_zxz(*euler), origin)
            elif g == 531:
                if pending_plane is not None:
                    out.flush()
                    out.rotation, out.origin = pending_plane
                    known = [False, False, False]
            elif g == 690:
                out.flush()
                out.rotation = out.origin = None
                pending_plane = None
                known = [False, False, False]
            elif g in (410, 420):
                flag("cutter radius compensation (G41/G42)", number)
            elif g == 680:
                flag("G68 coordinate rotation", number)
            elif g == 510:
                flag("G51 scaling", number)
            elif g in (434, 435):
                flag("tool centre point control (G43.4/G43.5, 5-axis)", number)
        if 6 in ms:
            if "T" in words:
                pending_tool = int(words["T"])
            if pending_tool is not None:
                out.flush()
                out.tool = pending_tool
                tools.append(pending_tool)
                known = [False, False, False]
        elif "T" in words:
            pending_tool = int(words["T"])
        if 98 in ms:
            flag("subprogram call (M98)", number)
        if any(k in words for k in "ABC") and not any(g == 682 for g in gi):
            flag("rotary axis positions (A/B/C need the machine's kinematics)", number)
            out.flush()
            known = [False, False, False]
        machine = any(g in (280, 300, 530) for g in gi)
        axes = [k for k in "XYZ" if k in words]
        if machine:
            # Machine-coordinate moves: the named axes leave the WCS.
            out.flush()
            for k in axes:
                known["XYZ".index(k)] = False
            if not axes:
                known = [False, False, False]
            continue
        # A G2/G3 with only I/J/K is a full circle back to where it starts.
        circle = modal in (2, 3) and any(k in words for k in "IJK")
        if any(g == 682 for g in gi) or not (axes or circle):
            continue
        target = pos.copy()
        for k in axes:
            i = "XYZ".index(k)
            v = words[k] * scale
            if absolute:
                target[i] = v
            elif known[i]:
                target[i] = pos[i] + v
        if modal in CANNED_CYCLES:
            if not absolute:
                flag("drilling cycle in incremental mode (G91)", number)
                continue
            if "R" in words:
                cycle_r = words["R"] * scale
            if "Z" in words:
                cycle_z = words["Z"] * scale
            x, y = target[0], target[1]
            if all(known):
                level = max(pos[2], cycle_r)
                above = np.array([x, y, level])
                r_point = np.array([x, y, cycle_r])
                bottom = np.array([x, y, cycle_z])
                back = np.array(
                    [x, y, cycle_initial if retract_to_initial else cycle_r]
                )
                out.move(pos, [above, r_point], RAPID)
                out.move(pos, [bottom], PLUNGE)
                leave = FEED if modal in FEED_RETRACT_CYCLES else RAPID
                if leave == FEED:
                    out.move(pos, [r_point], FEED)
                    out.move(pos, [back], RAPID)
                else:
                    out.move(pos, [back], RAPID)
                pos = back
            else:
                pos = np.array([x, y, cycle_initial if retract_to_initial else cycle_r])
                known = [True, True, True]
            continue
        if not all(known):
            # The first move after an unknown position defines it.
            for k in axes:
                known["XYZ".index(k)] = True
            pos = target
            out.flush()
            continue
        if modal == 0:
            out.move(pos, [target], RAPID)
        elif modal == 1:
            out.move(pos, [target], FEED)
        elif modal in (2, 3):
            centre = (
                words.get("I", None if "I" not in words else 0.0),
                words.get("J", None if "J" not in words else 0.0),
                words.get("K", None if "K" not in words else 0.0),
            )
            offsets = tuple(None if c is None else c * scale for c in centre)
            radius = words["R"] * scale if "R" in words else None
            try:
                ends = arc_points(
                    pos,
                    target,
                    (offsets[0], offsets[1], offsets[2]),
                    radius,
                    plane,
                    ccw=modal == 3,
                )
            except ValueError as e:
                flag(f"impossible arc ({e})", number)
                ends = [target]
            out.move(pos, ends, FEED)
        pos = target
    out.flush()
    if not length_comp and tools:
        notes.add("no G43 tool length compensation was active at the end")
    return Program(
        paths=tuple(out.paths),
        tools=tuple(tools),
        lines=len(lines),
        unsupported=tuple(
            f"{what} at line{'s' if len(at) > 1 else ''} "
            + ", ".join(str(n) for n in at[:5])
            + (f" (+{len(at) - 5} more)" if len(at) > 5 else "")
            for what, at in unsupported.items()
        ),
        notes=tuple(sorted(notes)),
    )


def to_part(points: F64, wcs: Frame) -> F64:
    """WCS points (mm) in part coordinates: ``origin + x X + y Y + z Z``."""
    x = np.array(wcs.x_axis.as_tuple())
    z = np.array(wcs.z_axis.as_tuple())
    m = np.stack([x, np.cross(z, x), z])
    out: F64 = points @ m + np.array(wcs.origin.as_tuple())
    return out


def posted_motion(
    program: Program,
    wcs: Frame,
    *,
    name: str,
    action: int | None,
    setup: int | None,
    tool: str,
    axial_stock: float,
    radial_stock: float,
    tolerance: float,
    operation_id: int | None = None,
    top: float | None = None,
    source: Source = "fusion",
) -> OperationMotion:
    """A posted operation's moves in part coordinates.

    ``wcs`` is the setup's WCS in part coordinates (what the program's
    coordinates are relative to). A tilted work plane (G68.2) turns its runs
    and their tool axis; G0 is ``rapid``, every fed move ``feed`` (or
    ``plunge`` straight down the axis, or in a drilling cycle). The program's
    unsupported constructs come along as ``unread``."""
    x = np.array(wcs.x_axis.as_tuple())
    z = np.array(wcs.z_axis.as_tuple())
    rows = np.stack([x, np.cross(z, x), z])
    paths: list[Path] = []
    for p in program.paths:
        pts, axis_wcs = p.points, np.array([0.0, 0.0, 1.0])
        if p.plane_rotation is not None and p.plane_origin is not None:
            pts = pts @ p.plane_rotation.T + p.plane_origin
            axis_wcs = p.plane_rotation[:, 2]
        part = to_part(pts, wcs)
        axis = axis_wcs @ rows
        fed = np.where(p.kinds == PLUNGE, PLUNGE, FEED).astype(np.int64)
        kinds = classify(part, fed, p.kinds == RAPID, axis)
        paths.append(Path(part, kinds, axis))
    return OperationMotion(
        name=name,
        source=source,
        action=action,
        setup=setup,
        tool=tool,
        axial_stock=axial_stock,
        radial_stock=radial_stock,
        tolerance=tolerance,
        paths=tuple(paths),
        operation_id=operation_id,
        top=top,
        wcs=wcs,
        notes=program.notes,
        unread=program.unsupported,
    )


__all__ = [
    "ARC_CHORD_MM",
    "Program",
    "ProgramPath",
    "arc_points",
    "euler_zxz",
    "parse",
    "posted_motion",
    "to_part",
]
