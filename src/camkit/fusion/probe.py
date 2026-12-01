"""Nearest-face queries against a target body (the ``kit_probe`` host tool).

    from camkit.fusion import Fusion, probe

    with Fusion.connect() as fusion:
        hits = probe(fusion, points, target, revision)

Points and distances are mm in the target's component (part) space. The host
answers with Fusion's own closest-point measure, which is exact for every
surface kind (freeform included) and respects face trims.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field

from camkit._json import JSONValue, arr, integer, number, obj, opt, string
from camkit._json import field as required
from camkit.errors import FusionError, InvalidInput
from camkit.geometry import Vec3

from .client import HostCaller
from .records import CaptureTarget

MAX_PROBE_POINTS = 2000
"""Points per host call; :func:`probe` splits larger requests."""
PROBE_TIMEOUT_S = 85.0
DEFAULT_REACH_MM = 1.0
"""Faces farther than this from a point are not reported for it."""


@dataclass(frozen=True, slots=True)
class ProbeHit:
    """The nearest face to one point and the runner-up (``None`` when no face
    lies within the reach)."""

    face_index: int | None
    distance_mm: float | None
    second_face_index: int | None = None
    second_distance_mm: float | None = None

    @classmethod
    def decode(cls, value: object, path: str) -> ProbeHit:
        row = arr(value, path)
        if len(row) != 4:
            raise FusionError("host_error", f"{path}: expected 4 values")

        def face(v: object, p: str) -> int | None:
            return None if v is None else integer(v, p)

        def dist(v: object, p: str) -> float | None:
            return None if v is None else number(v, p)

        return cls(
            face(row[0], f"{path}[0]"),
            dist(row[1], f"{path}[1]"),
            face(row[2], f"{path}[2]"),
            dist(row[3], f"{path}[3]"),
        )


@dataclass(frozen=True, slots=True)
class FaceProbe:
    """One hit per queried point, in query order, for one body revision."""

    occurrence_path: str
    body_revision: str
    face_count: int
    method: str
    hits: tuple[ProbeHit, ...] = field(repr=False)

    def __len__(self) -> int:
        return len(self.hits)

    def __iter__(self) -> Iterator[ProbeHit]:
        return iter(self.hits)

    def summary(self, limit: int = 10) -> str:
        found = sum(1 for h in self.hits if h.face_index is not None)
        shown = ", ".join(
            f"{h.face_index}@{h.distance_mm:.3g}"
            if h.face_index is not None and h.distance_mm is not None
            else "-"
            for h in self.hits[: max(0, limit)]
        )
        where = self.occurrence_path or "<root>"
        return (
            f"probe of {where} rev {self.body_revision} ({self.method}): "
            f"{found}/{len(self.hits)} points on a face [{shown}]"
        )


def probe(
    host: HostCaller,
    points: Sequence[Vec3],
    target: CaptureTarget | str,
    revision: str | None = None,
    *,
    reach_mm: float = DEFAULT_REACH_MM,
) -> FaceProbe:
    """The nearest face of the target body to each point (mm, component space).

    The host refuses with ``revision_changed`` unless the body is still at
    ``revision`` (default: the target's). Requests over
    :data:`MAX_PROBE_POINTS` are split into several calls.
    """
    if isinstance(target, CaptureTarget):
        occurrence, revision = target.occurrence_path, revision or target.body_revision
    else:
        occurrence = target
    if not revision:
        raise InvalidInput("invalid_input", "probe() needs the expected body revision")
    if not reach_mm > 0:
        raise InvalidInput("invalid_input", "reach_mm must be positive")
    hits: list[ProbeHit] = []
    header: dict[str, object] = {}
    for start in range(0, len(points), MAX_PROBE_POINTS):
        chunk = points[start : start + MAX_PROBE_POINTS]
        args: dict[str, JSONValue] = {
            "target": occurrence,
            "revision": revision,
            "points": [[p.x, p.y, p.z] for p in chunk],
            "reach_mm": reach_mm,
        }
        page = obj(host.call("kit_probe", args, timeout_s=PROBE_TIMEOUT_S), "kit_probe")
        rows = arr(required(page, "hits", "kit_probe", _raw), "kit_probe.hits")
        if len(rows) != len(chunk):
            raise FusionError(
                "host_error",
                f"kit_probe answered {len(rows)} hits for {len(chunk)} points",
            )
        hits += [
            ProbeHit.decode(r, f"kit_probe.hits[{start + i}]")
            for i, r in enumerate(rows)
        ]
        header = dict(page)
    if not points:
        return FaceProbe(occurrence, revision, 0, "fusion_measure", ())
    face_count = required(header, "face_count", "kit_probe", integer)
    for h in hits:
        for f in (h.face_index, h.second_face_index):
            if f is not None and not 0 <= f < face_count:
                raise FusionError("host_error", f"kit_probe named face {f}")
    return FaceProbe(
        occurrence_path=occurrence,
        body_revision=required(header, "body_revision", "kit_probe", string),
        face_count=face_count,
        method=opt(header, "method", "kit_probe", string) or "fusion_measure",
        hits=tuple(hits),
    )


def _raw(value: object, path: str) -> object:
    return value


__all__ = ["DEFAULT_REACH_MM", "MAX_PROBE_POINTS", "FaceProbe", "ProbeHit", "probe"]
