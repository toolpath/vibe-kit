"""Toolpath calculation receipts, status and the CAM export download."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from camkit._json import sha256_hex
from camkit.engine import (
    Engine,
    Plan,
    Report,
    ReuseOnlyReceiptStore,
    SqliteReceiptStore,
)
from camkit.errors import CamKitError, EngineError

from .conftest import Opener
from .fake import FakeEngine, problem
from .test_plan import TOP, inputs

EXPORT = b"PK\x03\x04synthetic"


@pytest.fixture
def planned(open_engine: Opener, source: Path, tmp_path: Path) -> tuple[Engine, Plan]:
    engine = open_engine(SqliteReceiptStore(tmp_path / "r.sqlite3"))
    report: Report = engine.analyze(source)
    return engine, engine.plan(report, inputs(engine), only_directions=[TOP])


@pytest.fixture(autouse=True)
def _reader(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reader is tested on the real fixture; here the bytes are opaque."""
    from camkit.engine import engine as engine_module

    monkeypatch.setattr(engine_module, "read_cam_export", lambda data: data)


def test_toolpaths_spend_once_and_reattach(
    fake: FakeEngine, planned: tuple[Engine, Plan]
) -> None:
    engine, plan = planned
    status = engine.toolpaths_status(plan)
    assert (status.state, status.metered) == ("would_spend", True)
    result = engine.toolpaths(plan)
    assert result.plan_id == plan.plan_id
    assert result.cam_export_available
    assert len(result.actions) == 1
    [action] = result.actions
    assert (action.machining_time_s, action.refused_reason) == (12.5, None)
    assert fake.count("create_toolpaths") == 1
    sent = fake.of("create_toolpaths")[0]
    assert sent.headers.get("idempotency-key")
    assert engine.toolpaths_status(plan).state == "cached"
    engine.toolpaths(plan)
    assert fake.count("create_toolpaths") == 1


def test_existing_toolpaths_are_read_not_recalculated(
    fake: FakeEngine, planned: tuple[Engine, Plan]
) -> None:
    engine, plan = planned
    fake.toolpaths[str(plan.plan_id)] = next(iter(fake.jobs))
    engine.toolpaths(plan)
    assert fake.count("create_toolpaths") == 0
    engine.toolpaths(plan, refresh=True)
    assert fake.count("create_toolpaths") == 1


def test_a_refused_request_is_not_recorded_as_spent(
    fake: FakeEngine, planned: tuple[Engine, Plan]
) -> None:
    engine, plan = planned
    fake.on("create_toolpaths", problem(402, "insufficient_credits"))
    with pytest.raises(EngineError):
        engine.toolpaths(plan)
    engine.toolpaths(plan)
    keys = {s.headers["idempotency-key"] for s in fake.of("create_toolpaths")}
    assert len(keys) == 2


def test_reuse_only_refuses_a_new_calculation(
    fake: FakeEngine, planned: tuple[Engine, Plan], open_engine: Opener
) -> None:
    engine, plan = planned
    reuse = open_engine(ReuseOnlyReceiptStore(engine.store))
    with pytest.raises(CamKitError, match="would_spend"):
        reuse.toolpaths(plan)
    assert fake.count("create_toolpaths") == 0


def test_cam_export_downloads_once_and_caches_by_digest(
    fake: FakeEngine, planned: tuple[Engine, Plan], tmp_path: Path
) -> None:
    engine, plan = planned
    cache = tmp_path / "artifacts"
    with pytest.raises(EngineError, match="toolpaths_required"):
        engine.cam_export(plan, cache_dir=cache)
    engine.toolpaths(plan)
    fake.cam_export = EXPORT
    first: object = engine.cam_export(plan, cache_dir=cache)
    assert first == EXPORT
    assert (cache / f"{sha256_hex(EXPORT)}.zip").read_bytes() == EXPORT
    again: object = engine.cam_export(plan, cache_dir=cache)
    assert again == EXPORT
    assert fake.count("download") == 1
    [rec] = [r for r in engine.store.receipts("toolpaths")]  # type: ignore[attr-defined]
    assert rec.result is not None and '"cam_export":true' in rec.result
    # The download carries no API key, and errors never carry the URL.
    assert "authorization" not in fake.of("download")[0].headers


def test_cam_export_unavailable_and_download_errors_hide_the_url(
    fake: FakeEngine, planned: tuple[Engine, Plan]
) -> None:
    engine, plan = planned
    engine.toolpaths(plan)
    fake.on("download", problem(403, "expired"))
    with pytest.raises(EngineError, match="HTTP 403") as e:
        engine.cam_export(plan)
    assert "s3cr3t" not in str(e.value)
    fake.cam_export = None
    with pytest.raises(EngineError, match="cam_export_unavailable"):
        engine.cam_export(plan)


def test_a_download_shorter_than_its_length_is_refused(
    fake: FakeEngine, planned: tuple[Engine, Plan]
) -> None:
    # From vibe-kit's runner: a connection closed early can end a body without
    # an error, so the length is checked. The error names the file, not the URL.
    engine, plan = planned
    engine.toolpaths(plan)
    short = httpx.Response(200, content=b"PK-cut", headers={"Content-Length": "64"})
    fake.on("download", short)
    with pytest.raises(EngineError, match="CAM export download ended at 6 of 64") as e:
        engine.cam_export(plan)
    assert e.value.code == "download_failed" and "s3cr3t" not in str(e.value)
    whole: object = engine.cam_export(plan)  # the next read is whole
    assert whole == fake.cam_export


def test_damaged_cached_export_is_replaced(
    fake: FakeEngine, planned: tuple[Engine, Plan], tmp_path: Path
) -> None:
    engine, plan = planned
    cache = tmp_path / "artifacts"
    engine.toolpaths(plan)
    fake.cam_export = EXPORT
    engine.cam_export(plan, cache_dir=cache)
    cached = cache / f"{sha256_hex(EXPORT)}.zip"
    cached.write_bytes(b"truncated")
    again: object = engine.cam_export(plan, cache_dir=cache)
    assert again == EXPORT and fake.count("download") == 2
    assert cached.read_bytes() == EXPORT  # healed, so the next read is local
    engine.cam_export(plan, cache_dir=cache)
    assert fake.count("download") == 2


def test_download_cap_stops_reading(
    fake: FakeEngine,
    planned: tuple[Engine, Plan],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The size cap bounds memory: reading stops at the cap, not after it."""
    from camkit.engine import engine as engine_module

    engine, plan = planned
    engine.toolpaths(plan)
    monkeypatch.setattr(engine_module, "MAX_DOWNLOAD_BYTES", 4096)
    sent: list[int] = []

    async def body() -> AsyncIterator[bytes]:
        for _ in range(100):
            sent.append(1)
            yield b"x" * 1024

    fake.on("download", httpx.Response(200, content=body()))
    with pytest.raises(EngineError, match="over 4096 bytes"):
        engine.cam_export(plan)
    assert len(sent) < 10
