"""Dry-run answers to "would this call spend?", read from receipts only.

``Engine.analysis_status``, ``Engine.plan_status`` and
``Engine.toolpaths_status`` compute the fingerprint the
real call would use and read the receipt store. They send no request and write
nothing. They carry only ids and a fingerprint prefix: never keys or URLs.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

type StatusOperation = Literal["analyze", "plan", "toolpaths"]
type CacheState = Literal[
    "cached",
    "in_flight",
    "would_spend",
    "would_reuse_part_only",
    "failed_previously",
    "indeterminate",
    "identity_unknown",
]

CACHE_STATES: tuple[CacheState, ...] = (
    "cached",
    "in_flight",
    "would_spend",
    "would_reuse_part_only",
    "failed_previously",
    "indeterminate",
    "identity_unknown",
)

FINGERPRINT_PREFIX = 12


@dataclass(frozen=True, slots=True)
class CacheStatus:
    """What the next ``analyze``, ``plan`` or ``toolpaths`` call would do.

    ``state``:

    - ``cached``: a finished receipt exists. The result is returned without a
      new job. A session that has not served it yet first re-reads it with an
      unmetered GET (which also re-checks product access); this status does
      not perform that read.
    - ``in_flight``: the work was claimed or queued. A queued job is reattached
      and not paid for again. A claimed request that may never have reached the
      server is replayed with its stored idempotency key: at most one spend.
    - ``would_spend``: nothing reusable. A metered job would be queued (after
      unmetered uploads of anything not yet uploaded).
    - ``would_reuse_part_only``: (analysis only) the part upload is on record
      and would be reused, but the analysis itself is not cached: a metered job
      would be queued without uploading again.
    - ``failed_previously``: the job definitely failed. The call raises
      ``JobFailed`` without spending until repeated with ``refresh=True``.
    - ``indeterminate``: an earlier outcome could not be established. The call
      raises until repeated with ``refresh=True``.
    - ``identity_unknown``: the API key has not been validated in this session,
      so its tenant (part of every fingerprint) is unknown. Call
      ``engine.identity()`` (unmetered) first. Treat as possibly metered.

    ``metered`` is True when the next call may spend. ``refresh=True`` always
    reports ``would_spend``. ``fingerprint`` is a short prefix; ``job_id``,
    ``part_id`` and ``plan_id`` are those recorded, when known.
    """

    operation: StatusOperation
    state: CacheState
    metered: bool
    detail: str
    fingerprint: str | None = None
    job_id: str | None = None
    part_id: str | None = None
    plan_id: str | None = None

    def __repr__(self) -> str:
        return f"CacheStatus({self.operation} {self.state} metered={self.metered})"

    def summary(self) -> str:
        spend = "will spend" if self.metered else "will not spend"
        return f"{self.operation}: {self.state} ({spend}). {self.detail}"


__all__ = [
    "CACHE_STATES",
    "FINGERPRINT_PREFIX",
    "CacheState",
    "CacheStatus",
    "StatusOperation",
]
