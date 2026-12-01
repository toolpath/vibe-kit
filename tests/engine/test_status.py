"""Dry-run status: would analyze/plan reuse a receipt or spend? No requests."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from camkit.engine import (
    CacheStatus,
    CribEntry,
    Engine,
    JobFailed,
    JobWaitInterrupted,
    MemoryReceiptStore,
    PlacedBox,
    PlanInputs,
    Report,
)
from camkit.errors import EngineError, InvalidInput
from camkit.geometry import Frame, Vec3

from .conftest import Opener
from .fake import API_KEY, FakeEngine

LIBRARY = b'{"data": [{"guid": "g-1", "type": "drill"}]}'
TOP = Vec3(0.0, 0.0, 1.0)
SIDE = Vec3(1.0, 0.0, 0.0)
PAID = ("create_part", "update_part", "create_plan", "create_library")


def inputs(engine: Engine) -> PlanInputs:
    lib = engine.upload_library(LIBRARY, name="shop.json")
    return PlanInputs(
        material="Aluminum",
        stock=PlacedBox(
            frame=Frame(Vec3(0, 0, 0), Vec3(1, 0, 0), Vec3(0, 0, 1)),
            lower=Vec3(-25, -20, -10),
            upper=Vec3(25, 20, 2),
        ),
        workholding="syntheticVise",
        crib=[CribEntry(lib)],
    )


def calls(fake: FakeEngine) -> int:
    return len(fake.seen)


def test_status_needs_a_validated_key_and_never_asks_the_network(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    engine = open_engine()
    unknown = engine.analysis_status(source)
    assert (unknown.state, unknown.metered) == ("identity_unknown", True)
    assert "identity()" in unknown.detail
    assert calls(fake) == 0
    engine.identity()
    before = calls(fake)
    fresh = engine.analysis_status(source)
    assert (fresh.state, fresh.metered) == ("would_spend", True)
    assert fresh.job_id is None and fresh.plan_id is None
    assert calls(fake) == before


def test_analysis_cached_after_analyze_and_in_a_new_session(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    store = MemoryReceiptStore()
    first = open_engine(store)
    report = first.analyze(source)
    spent = {r: fake.count(r) for r in PAID}
    before = calls(fake)
    status = first.analysis_status(source)
    assert (status.state, status.metered) == ("cached", False)
    assert status.part_id == str(report.part_id) and status.job_id is not None
    assert status.fingerprint is not None and len(status.fingerprint) == 12
    assert "memory" in status.detail
    assert calls(fake) == before

    second = open_engine(store)
    assert second.analysis_status(source).state == "identity_unknown"
    second.identity()
    before = calls(fake)
    again = second.analysis_status(source)
    assert again.state == "cached" and not again.metered
    assert "unmetered GET" in again.detail
    assert calls(fake) == before
    assert second.analyze(source).report_id == report.report_id
    assert {r: fake.count(r) for r in PAID} == spent


def test_other_directions_reuse_only_the_part_and_refresh_spends(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    engine = open_engine()
    engine.analyze(source)
    engine.identity()
    before = calls(fake)
    other = engine.analysis_status(source, directions=[Vec3(0, -1, 0)])
    assert (other.state, other.metered) == ("would_reuse_part_only", True)
    assert other.part_id is not None
    again = engine.analysis_status(source, refresh=True)
    assert (again.state, again.metered) == ("would_spend", True)
    assert "refresh=True" in again.detail
    assert calls(fake) == before


def test_status_follows_the_real_call(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    engine = open_engine()
    engine.identity()
    assert engine.analysis_status(source).metered
    engine.analyze(source)
    assert fake.count("update_part") == 1
    assert not engine.analysis_status(source).metered
    engine.analyze(source)
    assert fake.count("update_part") == 1
    assert engine.analysis_status(source, refresh=True).metered
    engine.analyze(source, refresh=True)
    assert fake.count("update_part") == 2


def test_plan_status_tracks_shop_inputs_while_analysis_stays_cached(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    engine = open_engine()
    report = engine.analyze(source)
    shop = inputs(engine)
    top = report.direction_along(TOP)
    before = calls(fake)
    fresh = engine.plan_status(report, shop, only_directions=[top])
    assert (fresh.state, fresh.metered) == ("would_spend", True)
    assert fresh.part_id == str(report.part_id) and fresh.plan_id is None
    assert calls(fake) == before

    plan = engine.plan(report, shop, only_directions=[top])
    spent = fake.count("create_plan")
    before = calls(fake)
    done = engine.plan_status(report, shop, only_directions=[top])
    assert (done.state, done.metered) == ("cached", False)
    assert done.plan_id == str(plan.plan_id) and done.job_id is not None
    assert engine.plan_status(report, shop, only_directions=[top], refresh=True).metered

    steel = replace(shop, material="StainlessSteel")
    assert engine.plan_status(report, steel, only_directions=[top]).state == (
        "would_spend"
    )
    assert engine.plan_status(report, shop).state == "would_spend"  # unrestricted
    assert engine.analysis_status(source).state == "cached"
    assert calls(fake) == before
    engine.plan(report, shop, only_directions=[top])
    assert fake.count("create_plan") == spent


def test_plan_status_rejects_what_plan_rejects(
    open_engine: Opener, source: Path
) -> None:
    engine = open_engine()
    report = engine.analyze(source)
    shop = inputs(engine)
    with pytest.raises(InvalidInput) as both:
        engine.plan_status(report, shop, only_directions=[TOP], start_directions=[TOP])
    assert both.value.code == "conflicting_directions"
    with pytest.raises(InvalidInput) as bad:
        engine.plan_status(report, shop, only_directions=[Vec3(1, 1, 1)])
    assert bad.value.code == "direction_not_candidate"


def test_queued_receipt_is_in_flight(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    engine = open_engine()
    fake.on("events", httpx.ConnectError("down"))
    with pytest.raises(JobWaitInterrupted) as lost:
        engine.analyze(source)
    before = calls(fake)
    status = engine.analysis_status(source)
    assert (status.state, status.metered) == ("in_flight", False)
    assert status.job_id == lost.value.job_id
    assert "reattach" in status.detail
    assert calls(fake) == before
    engine.analyze(source)
    assert fake.count("update_part") == 1
    assert engine.analysis_status(source).state == "cached"


def test_claimed_but_unsent_receipt_is_in_flight_and_may_spend(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    engine = open_engine()
    report = engine.analyze(source)
    shop = inputs(engine)
    fake.on("create_plan", httpx.ConnectError("down"))
    with pytest.raises(EngineError):
        engine.plan(report, shop)
    status = engine.plan_status(report, shop)
    assert status.state == "in_flight" and status.metered
    assert "idempotency" in status.detail


def test_failed_receipt_is_failed_previously_until_refresh(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    engine = open_engine()
    fake.job_error = "body_not_found: no solid"
    with pytest.raises(JobFailed):
        engine.analyze(source)
    before = calls(fake)
    status = engine.analysis_status(source)
    assert (status.state, status.metered) == ("failed_previously", False)
    assert "body_not_found" in status.detail and status.job_id is not None
    assert engine.analysis_status(source, refresh=True).state == "would_spend"
    assert calls(fake) == before


def test_status_carries_no_secrets(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    engine = open_engine()
    report: Report = engine.analyze(source)
    shop = inputs(engine)
    engine.plan(report, shop)
    statuses: list[CacheStatus] = [
        engine.analysis_status(source),
        engine.plan_status(report, shop),
    ]
    for s in statuses:
        text = repr(s) + s.summary() + repr(s.__dict__ if hasattr(s, "__dict__") else s)
        assert API_KEY not in text and "http" not in text
        assert s.fingerprint is not None and len(s.fingerprint) == 12
    assert statuses[0].summary().startswith("analyze: cached (will not spend)")


def test_uploaded_library_reads_receipts_only(
    fake: FakeEngine, open_engine: Opener
) -> None:
    store = MemoryReceiptStore()
    engine = open_engine(store)
    engine.identity()
    assert engine.uploaded_library(LIBRARY, name="shop.json") is None
    ref = engine.upload_library(LIBRARY, name="shop.json")
    other = open_engine(store)
    assert other.uploaded_library(LIBRARY, name="shop.json") is None  # no identity
    other.identity()
    before = calls(fake)
    found = other.uploaded_library(LIBRARY, name="shop.json")
    assert found is not None and found.tool_library_id == ref.tool_library_id
    assert found.digest == ref.digest
    assert calls(fake) == before
