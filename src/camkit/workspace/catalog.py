"""What this workspace has recorded: plans (from Engine receipts) and the tool
library snapshots their cribs were uploaded from. Local reads only."""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from camkit._json import JSONValue, fingerprint, loads
from camkit.engine import Receipt, Records
from camkit.errors import CamKitError

from .state import LibrarySnapshotRow, file_sha256

type PlanMode = Literal["only_directions", "start_directions", "unrestricted"]

SHOP_FINGERPRINT_PREFIX = 12


@dataclass(frozen=True, slots=True)
class RecordedPlan:
    """A plan this workspace requested. ``shop_fingerprint`` digests the shop
    part of the request (material, stock, workholding, machine, presets)
    without the crib or directions, so plans with equal shop inputs share it.
    ``report_id``, ``kernel_version`` and ``setups`` are known for plans read
    back by this kit version (None for older receipts)."""

    plan_id: str
    state: str
    job_id: str | None
    part_id: str | None
    report_id: str | None
    preparation_id: str | None
    kernel_version: str | None
    setups: int | None
    mode: PlanMode
    library_ids: tuple[str, ...]
    shop_fingerprint: str
    created_at: float

    def line(self) -> str:
        setups = "?" if self.setups is None else str(self.setups)
        libs = ",".join(self.library_ids) or "-"
        return (
            f"{self.plan_id} {self.state} {self.mode} setups={setups} "
            f"report={self.report_id} prep={self.preparation_id} library={libs} "
            f"shop={self.shop_fingerprint}"
        )


@dataclass(frozen=True, slots=True)
class RecordedSnapshot:
    """An archived crib library: Engine library id, content digest, tools."""

    tool_library_id: str
    digest: str
    tool_count: int | None
    archived: bool
    created_at: float

    def line(self) -> str:
        tools = "?" if self.tool_count is None else str(self.tool_count)
        ok = "" if self.archived else " (archive missing or damaged)"
        return f"{self.tool_library_id} sha256={self.digest[:12]} tools={tools}{ok}"


def _dict(v: JSONValue) -> dict[str, JSONValue]:
    return dict(v) if isinstance(v, dict) else {}


def _text(v: JSONValue) -> str | None:
    return v if isinstance(v, str) else None


def _plan(receipt: Receipt) -> RecordedPlan | None:
    try:
        request = _dict(loads(receipt.request))
        result = _dict(loads(receipt.result)) if receipt.result else {}
    except CamKitError:
        return None
    body = _dict(request.get("body"))
    spec = _dict(body.get("planSpec"))
    crib = body.get("toolCrib")
    libraries = tuple(
        lib
        for entry in (crib if isinstance(crib, list) else [])
        if (lib := _text(_dict(entry).get("toolLibraryId"))) is not None
    )
    mode: PlanMode = "unrestricted"
    if spec:
        mode = (
            "only_directions"
            if spec.get("additionalDirections") == []
            else "start_directions"
        )
    shop = {k: v for k, v in body.items() if k not in ("toolCrib", "planSpec")}
    path = _text(request.get("path")) or ""
    part = path.split("/")[3] if path.count("/") >= 4 else None
    setups = result.get("setups")
    plan_id = receipt.resource_id or _text(result.get("plan_id"))
    if plan_id is None:
        return None
    return RecordedPlan(
        plan_id=plan_id,
        state=receipt.state,
        job_id=receipt.job_id,
        part_id=part,
        report_id=_text(result.get("report_id")),
        preparation_id=_text(spec.get("preparationId"))
        or _text(result.get("preparation_id")),
        kernel_version=_text(result.get("kernel_version")),
        setups=setups if isinstance(setups, int) else None,
        mode=mode,
        library_ids=libraries,
        shop_fingerprint=fingerprint(shop)[:SHOP_FINGERPRINT_PREFIX],
        created_at=receipt.created_at,
    )


def recorded_plans(receipts: Iterable[Receipt]) -> Records[str, RecordedPlan]:
    """Plans of ``plan`` receipts that were queued (they have a plan id)."""
    plans = [p for r in receipts if r.operation == "plan" if (p := _plan(r))]
    return Records(plans, key=lambda p: p.plan_id, label="recorded plan")


def recorded_snapshots(
    rows: Iterable[LibrarySnapshotRow],
) -> Records[str, RecordedSnapshot]:
    out: list[RecordedSnapshot] = []
    for row in rows:
        count: int | None = None
        archived = False
        try:
            archived = (
                row.artifact.is_file() and file_sha256(row.artifact) == row.digest
            )
            if archived:
                data = json.loads(row.artifact.read_bytes())
                entries = data.get("data") if isinstance(data, dict) else None
                count = len(entries) if isinstance(entries, list) else None
        except (OSError, ValueError):
            archived = False
        out.append(
            RecordedSnapshot(
                row.tool_library_id, row.digest, count, archived, row.recorded_at
            )
        )
    return Records(out, key=lambda s: s.tool_library_id, label="library snapshot")


__all__ = [
    "PlanMode",
    "RecordedPlan",
    "RecordedSnapshot",
    "recorded_plans",
    "recorded_snapshots",
]
