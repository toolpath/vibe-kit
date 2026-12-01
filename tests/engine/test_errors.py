"""Status mapping, retries, decoder failures, keys and the event-loop guard."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import httpx
import pytest

from camkit.engine import Engine, JobWaitInterrupted
from camkit.engine import engine as engine_module
from camkit.engine._http import sanitize
from camkit.errors import AccessError, AuthError, CamKitError, EngineError, PaymentError

from .conftest import Opener
from .fake import API_KEY, KEY_ID, ORG_ID, FakeEngine, problem


def test_identity(open_engine: Opener) -> None:
    ident = open_engine().identity()
    assert (ident.org_id, ident.key_id, ident.key_prefix) == (ORG_ID, KEY_ID, "tp_test")
    assert ident.api_origin == "https://api.example.test"


def test_revoked_key_is_auth_error(fake: FakeEngine, open_engine: Opener) -> None:
    fake.on("validate", httpx.Response(401, json={"valid": False, "status": "revoked"}))
    with pytest.raises(AuthError) as e:
        open_engine().identity()
    assert (e.value.code, e.value.status) == ("revoked_api_key", 401)
    assert e.value.route == "POST /v1/keys/validate"


@pytest.mark.parametrize(
    ("route", "status", "code", "kind"),
    [
        ("create_part", 401, "invalid_api_key", AuthError),
        ("update_part", 402, "credits_exhausted", PaymentError),
        ("update_part", 403, "product_mismatch", AccessError),
        ("create_part", 403, "read_only_key", AccessError),
        ("update_part", 409, "part_source_changed", EngineError),
    ],
)
def test_status_errors_carry_route_and_code(
    fake: FakeEngine,
    open_engine: Opener,
    source: Path,
    route: str,
    status: int,
    code: str,
    kind: type[EngineError],
) -> None:
    fake.on(route, problem(status, code))
    with pytest.raises(kind) as e:
        open_engine().analyze(source)
    assert type(e.value) is kind
    assert (e.value.status, e.value.code) == (status, code)
    expected = "POST /v1/parts" if route == "create_part" else "PATCH /v1/parts/{id}"
    assert e.value.route == expected


def test_refused_dispatch_rotates_key_for_next_attempt(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    engine = open_engine()
    fake.on("update_part", problem(402, "credits_exhausted"))
    with pytest.raises(PaymentError):
        engine.analyze(source)
    engine.analyze(source)
    keys = [s.headers["idempotency-key"] for s in fake.of("update_part")]
    assert keys[0] != keys[1]


def test_429_honors_retry_after(fake: FakeEngine, open_engine: Opener) -> None:
    fake.on("validate", httpx.Response(429, headers={"Retry-After": "0"}))
    open_engine().identity()
    assert fake.count("validate") == 2


def test_429_with_long_retry_after_surfaces(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    fake.on("create_part", httpx.Response(429, headers={"Retry-After": "3600"}))
    with pytest.raises(EngineError) as e:
        open_engine().analyze(source)
    assert (e.value.code, e.value.status, e.value.retry_after_s) == (
        "http_429",
        429,
        3600.0,
    )
    assert fake.count("create_part") == 1


def test_503_dispatch_failure_retries_with_same_key(
    fake: FakeEngine,
    open_engine: Opener,
    source: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake.on("update_part", problem(503, "job_dispatch_failed"))
    fake.on("update_part", problem(503, "job_dispatch_failed"))
    slept: list[float] = []

    async def no_sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", no_sleep)  # skip the 1 s + 2 s backoff
    open_engine().analyze(source)
    keys = {s.headers["idempotency-key"] for s in fake.of("update_part")}
    assert fake.count("update_part") == 3 and len(keys) == 1
    assert slept[:2] == [1.0, 2.0]


def test_non_json_body_is_decode_failed(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    fake.on("get_part", httpx.Response(200, content=b"<html>gateway</html>"))
    with pytest.raises(EngineError) as e:
        open_engine().analyze(source)
    assert (e.value.code, e.value.route) == ("decode_failed", "GET /v1/parts/{id}")


def test_unknown_enum_is_incompatible_payload(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    def inches(request: httpx.Request) -> httpx.Response:
        body = fake.part_json(
            request.url.path.split("/")[-1], request.url.params["jobId"]
        )
        body["units"] = {"length": "in", "angle": "deg"}
        return httpx.Response(200, json=body)

    fake.on("get_part", inches)
    with pytest.raises(EngineError) as e:
        open_engine().analyze(source)
    assert e.value.code == "incompatible_payload"
    assert e.value.route == "GET /v1/parts/{id}"


def test_missing_key(monkeypatch: pytest.MonkeyPatch) -> None:
    with Engine.open() as engine, pytest.raises(AuthError) as e:
        engine.identity()
    assert e.value.code == "missing_api_key"

    def broken() -> str | None:
        raise RuntimeError("no backend")

    monkeypatch.setattr(engine_module, "_keyring_get", broken)
    with Engine.open() as engine, pytest.raises(AuthError) as e:
        engine.identity()
    assert "keyring unavailable" in e.value.message


def test_key_resolution_order(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine_module, "_keyring_get", lambda: "from-keyring")
    assert engine_module.resolve_api_key() == "from-keyring"
    monkeypatch.setenv("TOOLPATH_API_KEY", "from-env")
    assert engine_module.resolve_api_key() == "from-env"
    assert engine_module.resolve_api_key("explicit") == "explicit"


def test_running_event_loop_is_refused(open_engine: Opener) -> None:
    engine = open_engine()

    async def inside() -> None:
        engine.identity()

    with pytest.raises(CamKitError) as e:
        asyncio.run(inside())
    assert e.value.code == "event_loop_running"
    assert "to_thread" in e.value.message

    async def threaded() -> None:
        await asyncio.to_thread(engine.identity)

    asyncio.run(threaded())


def test_sanitize_drops_signatures_and_keys() -> None:
    text = sanitize(
        f"PUT https://up.example/p/1?X-Amz-Signature=abc failed, key {API_KEY}",
        [API_KEY],
    )
    assert "Signature" not in text and API_KEY not in text
    assert "https://up.example/p/1" in text


def test_calls_from_two_threads_run_one_at_a_time(
    fake: FakeEngine, open_engine: Opener, tmp_path: Path
) -> None:
    """A second thread used to get RuntimeError while its metered call was
    still sent on the first thread's loop."""
    engine = open_engine()
    engine.identity()
    a, b = tmp_path / "a.step", tmp_path / "b.step"
    a.write_bytes(b"A")
    b.write_bytes(b"B")
    waiting = threading.Event()

    def slow_events(request: httpx.Request) -> httpx.Response:
        waiting.set()
        time.sleep(0.2)
        return fake.r_events(request, [request.url.path.split("/")[3]], {})

    fake.on("events", slow_events, slow_events)
    results: dict[str, object] = {}

    def run(name: str, path: Path) -> None:
        try:
            results[name] = engine.analyze(path)
        except Exception as e:
            results[name] = e

    first = threading.Thread(target=run, args=("a", a))
    first.start()
    assert waiting.wait(5)
    second = threading.Thread(target=run, args=("b", b))
    second.start()
    first.join(10)
    second.join(10)
    assert [type(results[k]).__name__ for k in "ab"] == ["Report", "Report"]
    assert fake.count("update_part") == 2


def test_wait_refused_by_a_failing_server_is_an_interruption(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    engine = open_engine()
    fake.on("events", problem(503, "service_unavailable"))
    with pytest.raises(JobWaitInterrupted) as e:
        engine.analyze(source)
    assert e.value.code == "job_wait_interrupted"
    engine.analyze(source)
    assert fake.count("update_part") == 1


def test_gateway_error_body_keeps_its_status_and_retry(
    fake: FakeEngine,
    open_engine: Opener,
    source: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The SDK parses documented error bodies strictly; an HTML 503 used to
    surface as decode_failed with no status and no retry."""

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    html = httpx.Response(503, content=b"<html>503 Service Unavailable</html>")
    fake.on("update_part", html)
    open_engine().analyze(source)
    keys = {s.headers["idempotency-key"] for s in fake.of("update_part")}
    assert fake.count("update_part") == 2 and len(keys) == 1


@pytest.mark.parametrize(
    ("response", "kind", "status"),
    [
        (httpx.Response(402, json={"message": "quota"}), PaymentError, 402),
        (httpx.Response(401, content=b"Unauthorized"), AuthError, 401),
        (httpx.Response(520, content=b"origin error"), EngineError, 520),
    ],
)
def test_unparseable_error_bodies_map_by_status(
    fake: FakeEngine,
    open_engine: Opener,
    source: Path,
    response: httpx.Response,
    kind: type[EngineError],
    status: int,
) -> None:
    fake.on("update_part", response)
    with pytest.raises(kind) as e:
        open_engine().analyze(source)
    assert type(e.value) is kind
    assert (e.value.status, e.value.route) == (status, "PATCH /v1/parts/{id}")
