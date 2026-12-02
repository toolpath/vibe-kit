"""Analysis flow, part reuse, receipts across a crash, and job waits."""

from __future__ import annotations

import math
import sqlite3
import time
import uuid
from pathlib import Path

import httpx
import pytest

from camkit.engine import (
    JobFailed,
    JobWaitInterrupted,
    MemoryReceiptStore,
    SqliteReceiptStore,
)
from camkit.errors import EngineError, InvalidInput
from camkit.geometry import Vec3

from .conftest import Opener
from .fake import API_KEY, KERNEL, PREPARATION, Crash, FakeEngine, feature_id, problem


def test_analyze_flow_checks_ids_and_keeps_auth_off_uploads(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    engine = open_engine()
    report = engine.analyze(source)

    assert [s.route for s in fake.seen] == [
        "validate",
        "create_part",
        "upload",
        "update_part",
        "events",
        "get_part",
    ]
    (create,) = fake.of("create_part")
    assert create.query == {"filename": "plate.step"}
    (upload,) = fake.of("upload")
    assert "authorization" not in upload.headers
    assert upload.body == source.read_bytes()
    (update,) = fake.of("update_part")
    assert update.query == {"featureDetails": "true"}
    key = update.headers["idempotency-key"]
    assert str(uuid.UUID(key)) == key  # the Engine's replay guarantees need a UUID
    assert update.headers["authorization"] == f"Bearer {API_KEY}"
    (get,) = fake.of("get_part")
    assert get.query["jobId"] == str(report.job_id)

    assert report.kernel_version == KERNEL
    assert report.preparation_id == PREPARATION
    assert len(report.features) == 3
    assert report.feature(feature_id(0)).tag == "0001"
    assert "sig" not in repr(report)


def test_report_for_another_job_is_refused(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    def wrong_job(request: httpx.Request) -> httpx.Response:
        job_id = request.url.params["jobId"]
        body = fake.part_json(request.url.path.split("/")[-1], job_id)
        body["jobId"] = "00000000-0000-4000-8000-00000000dead"
        return httpx.Response(200, json=body)

    fake.on("get_part", wrong_job)
    with pytest.raises(EngineError) as e:
        open_engine().analyze(source)
    assert e.value.code == "id_mismatch"


def test_identical_digest_reuses_part_and_analysis(
    fake: FakeEngine, open_engine: Opener, source: Path, tmp_path: Path
) -> None:
    store = SqliteReceiptStore(tmp_path / "state.sqlite3")
    first = open_engine(store).analyze(source)
    renamed = tmp_path / "renamed.step"
    renamed.write_bytes(source.read_bytes())
    again = open_engine(store).analyze(renamed)  # new session, same tenant

    assert fake.count("create_part") == 1
    assert fake.count("update_part") == 1
    assert fake.count("get_part") == 2  # the new session re-reads (reauthorizes)
    assert again.report_id == first.report_id

    open_engine(store).analyze(source, directions=[Vec3(0.6, 0.8, 0.0)])
    assert fake.count("create_part") == 1  # same part
    assert fake.count("update_part") == 2  # different analysis request
    assert fake.of("update_part")[1].json() == {
        "directions": [{"x": 0.6, "y": 0.8, "z": 0.0}]
    }


def test_the_default_is_the_parts_current_analysis_after_an_add(
    fake: FakeEngine, open_engine: Opener, source: Path, tmp_path: Path
) -> None:
    store = SqliteReceiptStore(tmp_path / "state.sqlite3")
    engine = open_engine(store)
    front = Vec3(0, -1, 0)
    plain = engine.analyze(source)
    assert front in plain.directions().can_add
    added = engine.analyze(source, directions=[front])
    assert added.direction_along(front) == front
    assert added.directions().added == (front,)
    assert front not in added.directions().can_add
    # Without directions: the analysis that has the added one, unpaid.
    assert engine.analyze(source).report_id == added.report_id
    assert engine.analysis_status(source).state == "cached"
    # The plain request's own analysis is still there when asked for.
    assert engine.analyze(source, directions=()).report_id == plain.report_id
    assert engine.analyze(source, directions=[front]).report_id == added.report_id
    # A new session finds it from the receipts with unmetered reads.
    again = open_engine(store)
    again.identity()
    assert again.analysis_status(source).state == "cached"
    assert again.analyze(source).report_id == added.report_id
    assert fake.count("update_part") == 2


def test_an_add_before_any_plain_analysis_is_the_default(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    engine = open_engine()
    added = engine.analyze(source, directions=[Vec3(0, -1, 0)])
    engine.identity()
    status = engine.analysis_status(source)
    assert status.state == "cached" and not status.metered
    assert engine.analyze(source).report_id == added.report_id
    assert fake.count("update_part") == 1


def test_direction_order_and_repeats_make_one_request(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    engine = open_engine()
    a, b = Vec3(0, -1, 0), Vec3(-1, 0, 0)
    first = engine.analyze(source, directions=[a, b])
    assert engine.analysis_status(source, directions=[b, a, a]).state == "cached"
    assert engine.analyze(source, directions=[b, a, b]).report_id == first.report_id
    assert fake.count("update_part") == 1
    assert fake.of("update_part")[0].json() == {
        "directions": [{"x": -1.0, "y": 0.0, "z": 0.0}, {"x": 0.0, "y": -1.0, "z": 0.0}]
    }


def test_adds_closer_than_the_engines_merge_angle_are_one_direction(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    engine = open_engine()
    plain = engine.analyze(source)
    a = Vec3(0, -1, 0)
    turn = math.radians(0.05)
    b = Vec3(math.sin(turn), -math.cos(turn), 0)
    added = engine.analyze(source, directions=[a, b])
    assert fake.count("update_part") == 2
    assert fake.of("update_part")[1].json() == {
        "directions": [{"x": 0.0, "y": -1.0, "z": 0.0}]
    }
    assert engine.analyze(source).report_id == added.report_id != plain.report_id
    assert fake.count("update_part") == 2


def test_refresh_without_directions_makes_a_plain_analysis_the_current_one(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    engine = open_engine()
    front = Vec3(0, -1, 0)
    engine.analyze(source)
    engine.analyze(source, directions=[front])
    fresh = engine.analyze(source, refresh=True)
    assert fake.count("update_part") == 3
    assert fake.of("update_part")[2].body == b""  # plain: no body
    assert fresh.directions().added == (front,)  # the part keeps it
    assert engine.analyze(source).report_id == fresh.report_id
    assert fake.count("update_part") == 3


def test_an_add_that_finished_out_of_order_is_not_the_current_one(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    store = MemoryReceiptStore()
    engine = open_engine(store)
    a, b = Vec3(0, -1, 0), Vec3(-1, 0, 0)
    with_a = engine.analyze(source, directions=[a])
    with_b = engine.analyze(source, directions=[b])
    assert with_b.directions().added == (a, b)
    # Make the receipt of the first add the newest: its analysis lacks b.
    recs = {r.fingerprint: r for r in store.receipts("analyze")}
    first = next(r for r in recs.values() if r.job_id == str(with_a.job_id))
    store.update(first.fingerprint, attempt=first.attempt, owner=first.owner)
    fresh = open_engine(store)
    assert fresh.analyze(source).report_id == with_b.report_id
    assert fake.count("update_part") == 2


@pytest.mark.parametrize(
    ("directions", "code"),
    [
        ([Vec3(0, 2, 0)], "non_unit_direction"),
        ([Vec3(0, 0, 0)], "non_unit_direction"),
        ([Vec3(0, 0, 1)] * 13, "too_many_directions"),
    ],
)
def test_bad_directions_are_refused_before_any_request(
    fake: FakeEngine,
    open_engine: Opener,
    source: Path,
    directions: list[Vec3],
    code: str,
) -> None:
    engine = open_engine()
    with pytest.raises(InvalidInput) as e:
        engine.analyze(source, directions=directions)
    assert e.value.code == code
    with pytest.raises(InvalidInput):
        engine.analysis_status(source, directions=directions)
    assert fake.seen == []


def test_presigned_urls_and_keys_never_reach_the_store(
    open_engine: Opener, source: Path, tmp_path: Path
) -> None:
    db = tmp_path / "state.sqlite3"
    open_engine(SqliteReceiptStore(db)).analyze(source)
    with sqlite3.connect(db) as conn:
        dump = "\n".join(conn.iterdump())
    assert "Signature" not in dump
    assert API_KEY not in dump


def test_key_is_committed_before_dispatch_and_replayed_after_crash(
    fake: FakeEngine, open_engine: Opener, source: Path, tmp_path: Path
) -> None:
    db = tmp_path / "state.sqlite3"
    committed: list[tuple[str, str]] = []

    def crash(request: httpx.Request) -> httpx.Response:
        with sqlite3.connect(db) as conn:
            committed.extend(
                conn.execute(
                    "SELECT idempotency_key, state FROM engine_receipts_v1 "
                    "WHERE operation = 'analyze'"
                ).fetchall()
            )
        raise Crash

    fake.on("update_part", crash)
    with pytest.raises(Crash):
        open_engine(SqliteReceiptStore(db)).analyze(source)
    first = fake.of("update_part")[0]
    assert committed == [(first.headers["idempotency-key"], "pending")]

    report = open_engine(SqliteReceiptStore(db)).analyze(source)  # fresh process
    replay = fake.of("update_part")[1]
    assert replay.headers["idempotency-key"] == first.headers["idempotency-key"]
    assert replay.body == first.body
    assert fake.count("create_part") == 1
    assert report.part_id in fake.parts


def test_lost_wait_reattaches_to_recorded_job(
    fake: FakeEngine, open_engine: Opener, source: Path, tmp_path: Path
) -> None:
    db = tmp_path / "state.sqlite3"
    fake.on("events", Crash())
    with pytest.raises(Crash):
        open_engine(SqliteReceiptStore(db)).analyze(source)
    job_path = fake.of("events")[0].path

    report = open_engine(SqliteReceiptStore(db)).analyze(source)
    assert fake.count("update_part") == 1
    assert fake.of("events")[1].path == job_path
    assert job_path == f"/v1/jobs/{report.job_id}/events"


def test_interrupted_wait_is_distinct_and_resumes(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    engine = open_engine()
    fake.on("events", httpx.ConnectError("down"))
    with pytest.raises(JobWaitInterrupted) as e:
        engine.analyze(source)
    assert e.value.code == "job_wait_interrupted"
    report = engine.analyze(source)
    assert str(report.job_id) == e.value.job_id
    assert fake.count("update_part") == 1


def test_stream_drop_settles_with_look_on_loss(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    fake.on("events", httpx.Response(200, content=b": keep-alive\n\n"))
    open_engine().analyze(source)
    assert fake.count("job") == 1


def test_a_failure_found_after_a_lost_stream_ends_the_wait(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    # From vibe-kit 7c2b680: a job that failed while its stream was lost must
    # end the wait at once, not reopen streams until the give-up time.
    fake.job_error = "refused_plan_spec: setup 5"
    fake.on("events", httpx.Response(200, content=b": keep-alive\n\n"))
    with pytest.raises(JobFailed) as e:
        open_engine().analyze(source)
    assert e.value.reason == "refused_plan_spec"
    assert (fake.count("events"), fake.count("job")) == (1, 1)


def test_failed_job_stays_failed_until_refresh(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    engine = open_engine()
    fake.job_error = "body_not_found: no solid"
    with pytest.raises(JobFailed) as e:
        engine.analyze(source)
    assert e.value.code == "job_failed"
    assert e.value.reason == "body_not_found"
    with pytest.raises(JobFailed):
        engine.analyze(source)
    assert fake.count("update_part") == 1  # not re-sent

    fake.job_error = None
    engine.analyze(source, refresh=True)
    keys = [s.headers["idempotency-key"] for s in fake.of("update_part")]
    assert len(keys) == 2 and keys[0] != keys[1]


def test_part_source_changed_allocates_a_fresh_part_next_time(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    engine = open_engine()
    fake.on("update_part", problem(409, "part_source_changed"))
    with pytest.raises(EngineError) as e:
        engine.analyze(source)
    assert e.value.code == "part_source_changed"
    engine.analyze(source)
    assert fake.count("create_part") == 2


@pytest.mark.parametrize(
    ("status", "code"),
    [(410, "part_expired"), (404, "part_not_found"), (409, "part_not_uploaded")],
)
def test_gone_part_is_reallocated_not_refused_forever(
    fake: FakeEngine, open_engine: Opener, source: Path, status: int, code: str
) -> None:
    """Parts expire 15 days after upload; a receipt must not pin a dead part."""
    engine = open_engine()
    fake.on("update_part", problem(status, code))
    with pytest.raises(EngineError) as e:
        engine.analyze(source)
    assert e.value.code == code
    engine.analyze(source)
    assert fake.count("create_part") == 2


def test_cached_analysis_of_an_expired_part_reallocates_next_time(
    fake: FakeEngine, open_engine: Opener, source: Path, tmp_path: Path
) -> None:
    store = SqliteReceiptStore(tmp_path / "state.sqlite3")
    open_engine(store).analyze(source)
    fake.on("get_part", problem(410, "part_expired"))
    with pytest.raises(EngineError, match="part_expired"):
        open_engine(store).analyze(source)  # a new session re-reads: 410
    started = time.monotonic()
    open_engine(store).analyze(source)  # the 410 session is still open
    assert time.monotonic() - started < 10, "must not wait out a peer lease"
    assert fake.count("create_part") == 2 and fake.count("update_part") == 2
