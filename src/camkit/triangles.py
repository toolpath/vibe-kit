"""Closest points on triangles, shared by ``camkit.verify`` and ``camkit.maps``
(neither imports the other's internals: ``verify`` reports through ``maps``).
"""

from __future__ import annotations

import numpy as np
import numpy.typing as npt

type F64 = npt.NDArray[np.float64]


def closest_points(tri: F64, p: F64) -> F64:
    """The closest point of each triangle ``tri[i]`` (k, 3, 3) to ``p[i]``
    (Ericson, Real-Time Collision Detection 5.1.5), vectorised."""
    a, b, c = tri[:, 0], tri[:, 1], tri[:, 2]
    ab, ac, ap = b - a, c - a, p - a
    d1 = np.einsum("ij,ij->i", ab, ap)
    d2 = np.einsum("ij,ij->i", ac, ap)
    bp = p - b
    d3 = np.einsum("ij,ij->i", ab, bp)
    d4 = np.einsum("ij,ij->i", ac, bp)
    cp = p - c
    d5 = np.einsum("ij,ij->i", ab, cp)
    d6 = np.einsum("ij,ij->i", ac, cp)
    va = d3 * d6 - d5 * d4
    vb = d5 * d2 - d1 * d6
    vc = d1 * d4 - d3 * d2
    denom = va + vb + vc
    safe = np.where(np.abs(denom) < 1e-300, 1.0, denom)
    v = vb / safe
    w = vc / safe
    out: F64 = a + ab * v[:, None] + ac * w[:, None]
    done = np.zeros(len(p), dtype=bool)

    def put(mask: object, value: F64) -> None:
        m = np.asarray(mask, dtype=bool) & ~done
        out[m] = value[m]
        done[m] = True

    put((d1 <= 0) & (d2 <= 0), a)
    put((d3 >= 0) & (d4 <= d3), b)
    with np.errstate(divide="ignore", invalid="ignore"):
        t_ab = np.where(d1 - d3 != 0, d1 / (d1 - d3), 0.0)
        put((vc <= 0) & (d1 >= 0) & (d3 <= 0), a + ab * t_ab[:, None])
        put((d6 >= 0) & (d5 <= d6), c)
        t_ac = np.where(d2 - d6 != 0, d2 / (d2 - d6), 0.0)
        put((vb <= 0) & (d2 >= 0) & (d6 <= 0), a + ac * t_ac[:, None])
        e = (d4 - d3) + (d5 - d6)
        t_bc = np.where(e != 0, (d4 - d3) / e, 0.0)
        put((va <= 0) & (d4 - d3 >= 0) & (d5 - d6 >= 0), b + (c - b) * t_bc[:, None])
    return out


__all__ = ["closest_points"]
