"""How far Fusion's posted motion strays from Toolpath's own, per pass.

Toolpath's cutting moves (feed and plunge) and every fed Fusion move (G-code
marks no sections) at or below the pass's top are sampled every ``SAMPLE_MM``;
the distance from each sample to the other side (sampled every
``REFERENCE_MM``) gives a median,
95th percentile and maximum, each way, beside the fed lengths. A pass
*agrees* when Fusion cuts wherever Toolpath does (Toolpath->Fusion p95 within
``AGREE_P95_MM``); Fusion's own leads, links or pass layout show in the other
direction only. Above the top both sides move through air and differ freely.

Ported from toolpath/vibe-kit (``devtools/compare.py``: ``at_or_below``,
``sample``, ``stray``), typed and without the private bridge.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Literal

import numpy as np
from scipy.spatial import cKDTree

from ._array import F64
from .motion import CUTTING_CODES, RAPID, OperationMotion

SAMPLE_MM: Final = 0.25
REFERENCE_MM: Final = 0.02
"""The side measured against is sampled this finely, so the sampling phase
adds at most half of it to a distance."""
TOP_TOL_MM: Final = 0.01
"""How far over a pass's top a move still counts as at it (posts round to
three decimals)."""
AGREE_P95_MM: Final = 0.1
"""Within this (95th percentile, both ways) the two motions agree."""

type Verdict = Literal["agree", "differ", "not_compared"]


@dataclass(frozen=True, slots=True)
class Stray:
    p50_mm: float
    p95_mm: float
    max_mm: float


@dataclass(frozen=True, slots=True)
class Deviation:
    """One pass: Toolpath's motion against the Fusion operations made from it."""

    action: int
    name: str
    operations: tuple[str, ...]
    toolpath_fed_mm: float
    fusion_fed_mm: float
    fusion_to_toolpath: Stray | None
    toolpath_to_fusion: Stray | None
    verdict: Verdict
    note: str = ""

    def line(self) -> str:
        def fmt(s: Stray | None) -> str:
            if s is None:
                return "-"
            return f"p50 {s.p50_mm:.3f} p95 {s.p95_mm:.3f} max {s.max_mm:.3f}"

        ops = ", ".join(self.operations) or "-"
        note = f" ({self.note})" if self.note else ""
        return (
            f"action {self.action} {self.name!r} vs {ops}: {self.verdict}; fed "
            f"{self.toolpath_fed_mm:.1f} / {self.fusion_fed_mm:.1f} mm; Fusion->"
            f"Toolpath {fmt(self.fusion_to_toolpath)}; Toolpath->Fusion "
            f"{fmt(self.toolpath_to_fusion)}{note}"
        )


def fed_runs(motion: OperationMotion, *, cutting_only: bool = False) -> list[F64]:
    """Fed stretches of every path (consecutive non-rapid moves; with
    ``cutting_only``, consecutive feed and plunge moves)."""
    out: list[F64] = []
    for p in motion.paths:
        fed = np.isin(p.kinds, CUTTING_CODES) if cutting_only else p.kinds != RAPID
        start: int | None = None
        for i, f in enumerate([*fed.tolist(), False]):
            if f and start is None:
                start = i
            elif not f and start is not None:
                out.append(p.points[start : i + 1])
                start = None
    return out


def at_or_below(runs: Sequence[F64], motion: OperationMotion, top: float) -> list[F64]:
    """The stretches of ``runs`` at or below WCS height ``top``, a move that
    crosses it cut where it does."""
    if motion.wcs is None:
        return list(runs)
    o = np.array(motion.wcs.origin.as_tuple())
    z = np.array(motion.wcs.z_axis.as_tuple())
    limit = top + TOP_TOL_MM
    out: list[F64] = []
    for r in runs:
        over = (r - o) @ z - limit
        stretch: list[F64] = []
        for a, b, oa, ob in zip(r[:-1], r[1:], over[:-1], over[1:], strict=True):
            if oa > 0 and ob > 0:
                continue
            cross = a if oa == ob else a + (b - a) * oa / (oa - ob)
            if not stretch:
                stretch = [a if oa <= 0 else cross]
            stretch.append(b if ob <= 0 else cross)
            if ob > 0:
                out.append(np.array(stretch))
                stretch = []
        if stretch:
            out.append(np.array(stretch))
    return out


def sample(runs: Sequence[F64], step: float = SAMPLE_MM) -> tuple[F64, float]:
    """Points every ``step`` along runs, and their total length."""
    pts: list[F64] = []
    length = 0.0
    for r in runs:
        if len(r) == 0:
            continue
        for a, b in itertools.pairwise(r):
            d = float(np.linalg.norm(b - a))
            length += d
            n = max(1, math.ceil(d / step))
            pts.append(a + (b - a) * (np.arange(n)[:, None] / n))
        pts.append(r[-1:])
    return (np.concatenate(pts) if pts else np.zeros((0, 3))), length


def stray(a: F64, b: F64) -> Stray | None:
    """Distances from each point of ``a`` to the nearest of ``b``."""
    if len(a) == 0 or len(b) == 0:
        return None
    d, _ = cKDTree(b).query(a)
    return Stray(
        round(float(np.median(d)), 4),
        round(float(np.percentile(d, 95)), 4),
        round(float(d.max()), 4),
    )


def compare(toolpath: OperationMotion, fusion: Sequence[OperationMotion]) -> Deviation:
    """Toolpath's pass against every Fusion operation made from it, together
    (a pass Fusion splits, such as drill depths, is one length)."""
    names = tuple(m.name for m in fusion)
    action = toolpath.action if toolpath.action is not None else -1
    if not fusion or not any(m.paths for m in fusion):
        return Deviation(
            action,
            toolpath.name,
            names,
            0.0,
            0.0,
            None,
            None,
            "not_compared",
            "no Fusion motion",
        )
    top = toolpath.top if toolpath.top is not None else math.inf
    our_runs = at_or_below(fed_runs(toolpath, cutting_only=True), toolpath, top)
    their_runs = [r for m in fusion for r in at_or_below(fed_runs(m), m, top)]
    ours, ours_len = sample(our_runs)
    theirs, theirs_len = sample(their_runs)
    f2t = stray(theirs, sample(our_runs, REFERENCE_MM)[0])
    t2f = stray(ours, sample(their_runs, REFERENCE_MM)[0])
    if f2t is None or t2f is None:
        verdict: Verdict = "not_compared"
        note = "one side has no fed motion at or below the pass top"
    else:
        verdict = "agree" if t2f.p95_mm <= AGREE_P95_MM else "differ"
        note = (
            ""
            if f2t.p95_mm <= AGREE_P95_MM
            else "Fusion also moves elsewhere (its own leads, links or pass layout)"
        )
    return Deviation(
        action,
        toolpath.name,
        names,
        round(ours_len, 2),
        round(theirs_len, 2),
        f2t,
        t2f,
        verdict,
        note,
    )


__all__ = [
    "AGREE_P95_MM",
    "Deviation",
    "Stray",
    "at_or_below",
    "compare",
    "fed_runs",
    "sample",
    "stray",
]
