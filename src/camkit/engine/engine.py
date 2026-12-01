"""The synchronous Engine client: analysis, datasheets, tool libraries, plans.

``Engine`` owns one ``asyncio.Runner`` and one SDK ``AuthenticatedClient``,
both created on the first Engine call. Metered work goes through receipts
(``camkit.engine.receipts``): the idempotency key and exact request body are
committed before the request is sent, a lost wait reattaches to the recorded
job, and a definitely failed job stays failed until ``refresh=True``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import sys
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import Self
from urllib.parse import urlsplit

import httpx
from toolpath import (
    AuthenticatedClient,
    JobFailedError,
    WaitForJobReconnect,
    upload_to_presigned_url,
    wait_for_job,
)
from toolpath.generated.api.features import get_part_features
from toolpath.generated.api.keys import validate_key
from toolpath.generated.api.parts import create_part, get_part, update_part
from toolpath.generated.api.plans import create_plan, get_plan
from toolpath.generated.api.tool_libraries import (
    create_tool_library,
    get_tool_library,
)
from toolpath.generated.api.toolpaths import get_toolpaths, recalculate_toolpaths
from toolpath.generated.models import (
    CreatePartResponse,
    CreateToolLibraryResponse,
    JobDetail,
    KeyValidationResponse,
    PartFeaturesResponse,
    PartJobRequest,
    PartResponse,
    PlanResponse,
    PlanResponseLevel,
    ProblemDetails,
    QueuePartJobResponse,
    ToolLibraryResponse,
    ToolpathsResponse,
    UpdatePartFeatureDetails,
    UpdatePartRequest,
    UpdatePartResponse,
)
from toolpath.generated.types import UNSET, Response, Unset

from camkit import __version__
from camkit._json import canonical_json, fingerprint, loads, obj, sha256_hex
from camkit.cam_export import CamExport
from camkit.cam_export import read as read_cam_export
from camkit.errors import AuthError, CamKitError, EngineError, InvalidInput
from camkit.geometry import Vec3
from camkit.ids import FeatureId, ToolLibraryId

from . import _decode
from ._http import (
    call,
    problem_of,
    remember_response,
    sanitize,
    send,
    status_error,
)
from .inputs import PlanInputs
from .mesh import AnalysisMesh, MeshFormat
from .receipts import MemoryReceiptStore, Receipt, ReceiptConflict, ReceiptStore
from .records import (
    SERVED_DIRECTION_TOL,
    Datasheet,
    Datasheets,
    KeyIdentity,
    LibraryRef,
    MissingDatasheet,
    Plan,
    Report,
    ToolpathResult,
    fmt_vec,
)
from .status import FINGERPRINT_PREFIX, CacheStatus, StatusOperation

log = logging.getLogger("camkit.engine")

DEFAULT_BASE_URL = "https://api.toolpath.com"
BASE_URL_ENV = "TOOLPATH_API_URL"
KEYRING_SERVICE = "toolpath-camkit"
KEYRING_USERNAME = "api-key"
MAPPING_VERSION = 1
"""Bumped when the kit's request mapping changes, so old receipts don't match."""
DATASHEET_CHUNK = 25
MAX_ADDED_DIRECTIONS = 12
"""The most directions a part may have added, in one request or in all."""
UNIT_DIRECTION_TOL = 1e-4
"""How far an added direction's length may be from 1: the Engine refuses more."""
PEER_LEASE_S = 120.0
LIBRARY_EXPIRY_MARGIN = timedelta(minutes=10)
MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
PART_GONE_CODES = frozenset(
    {"part_source_changed", "part_expired", "part_not_found", "part_not_uploaded"}
)
"""Problem codes saying the recorded part can no longer serve its bytes."""

# The plan's reconnect policy. The SDK's WaitForJobReconnect field names are
# the same as the plan's: give_up_after=120, quiet_after=45, look_on_loss=True.
DEFAULT_RECONNECT = WaitForJobReconnect(
    give_up_after=120.0, quiet_after=45.0, look_on_loss=True
)

_LIVE_OWNERS: set[str] = set()


class JobFailed(EngineError):
    """The Engine job definitely failed (``code == "job_failed"``).

    ``reason`` is the leading code of the job error, e.g. ``stale_regions`` or
    ``refused_plan_spec``. It stays failed until the call is repeated with
    ``refresh=True``.
    """

    def __init__(self, job_id: str, error: str, *, route: str) -> None:
        super().__init__("job_failed", f"Job {job_id} failed: {error}", route=route)
        self.job_id = job_id
        self.error = error
        head = error.split(":", 1)[0].strip()
        self.reason = head if head and " " not in head else None


class JobWaitInterrupted(EngineError):
    """The wait for ``job_id`` was lost (not a job failure). Calling the same
    method again resumes waiting on the recorded job."""

    def __init__(self, job_id: str, *, route: str, cause: str) -> None:
        super().__init__(
            "job_wait_interrupted",
            f"Lost the wait for job {job_id} ({cause}); call again to resume.",
            route=route,
        )
        self.job_id = job_id


def _keyring_get() -> str | None:
    """Read the key from the OS keyring. Tests replace this function."""
    import keyring

    return keyring.get_password(KEYRING_SERVICE, KEYRING_USERNAME)


def resolve_api_key(explicit: str | None = None) -> str:
    """Explicit argument, then ``TOOLPATH_API_KEY``, then the OS keyring."""
    if explicit:
        return explicit.strip()
    env = os.environ.get("TOOLPATH_API_KEY", "").strip()
    if env:
        return env
    note = ""
    try:
        stored = _keyring_get()
    except Exception as e:  # any keyring backend failure means "no key there"
        stored = None
        note = f" (keyring unavailable: {type(e).__name__})"
    if stored:
        return stored.strip()
    raise AuthError(
        "missing_api_key",
        "No Toolpath API key: run `camkit auth set` or set TOOLPATH_API_KEY" + note,
    )


def resolve_base_url(explicit: str | None = None) -> str:
    """Explicit argument, then ``TOOLPATH_API_URL``, then the production API."""
    if explicit:
        return explicit
    return os.environ.get(BASE_URL_ENV, "").strip() or DEFAULT_BASE_URL


_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})


def _origin(base_url: str) -> str:
    parts = urlsplit(base_url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise InvalidInput("invalid_base_url", "base_url must be an http(s) URL")
    if parts.scheme == "http" and parts.hostname.lower() not in _LOOPBACK:
        # The API key would cross the network in clear.
        raise InvalidInput(
            "invalid_base_url",
            "base_url must use https unless it is localhost, 127.0.0.1 or ::1",
        )
    try:
        number = parts.port
    except ValueError as e:
        raise InvalidInput("invalid_base_url", "base_url has an invalid port") from e
    default = {"http": 80, "https": 443}[parts.scheme]
    # The origin scopes every receipt: an explicit default port must not make
    # a second tenant (and pay for cached work again).
    port = f":{number}" if number and number != default else ""
    return f"{parts.scheme}://{parts.hostname.lower()}{port}"


_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5


def _pid_alive(pid: int) -> bool:
    """Whether process ``pid`` exists, without signalling it.

    On Windows ``os.kill`` with any signal but CTRL_C/CTRL_BREAK terminates the
    process, so there the exit code is asked for instead.
    """
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = (
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.DWORD),
        )
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            # Another user's process exists but cannot be opened.
            return bool(ctypes.get_last_error() == _ERROR_ACCESS_DENIED)
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return bool(code.value == _STILL_ACTIVE)
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _owner_alive(owner: str) -> bool:
    host, _, rest = owner.partition(":")
    pid_text, _, _ = rest.partition(":")
    if owner in _LIVE_OWNERS:
        return True
    if host != socket.gethostname() or not pid_text.isdigit():
        return True  # another machine: trust its lease
    pid = int(pid_text)
    if pid == os.getpid():
        return False  # same process but not a live session
    return _pid_alive(pid)


def _vec_wire(v: Vec3) -> dict[str, float]:
    # ``+ 0.0`` folds -0.0 into 0.0: equal vectors make one request body, so one
    # fingerprint and one spend.
    return {"x": v.x + 0.0, "y": v.y + 0.0, "z": v.z + 0.0}


def _result(rec: Receipt) -> dict[str, str]:
    if rec.result is None:
        return {}
    return {k: str(v) for k, v in obj(loads(rec.result), "receipt.result").items()}


def _opt_count(v: object) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _same_uuid(a: object, b: str) -> bool:
    return str(a).lower() == b.lower()


def _keep(path: Path, data: bytes, digest: str) -> None:
    """Cache ``data`` at the content-addressed ``path`` unless an intact copy is
    there; a damaged copy is replaced rather than kept forever."""
    with contextlib.suppress(OSError):
        if sha256_hex(path.read_bytes()) == digest:
            return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".incoming-{uuid.uuid4().hex}{path.suffix}")
    tmp.write_bytes(data)
    os.replace(tmp, path)


# Fingerprints: one construction shared by the real calls and the status checks.


def _alloc_fingerprint(tenant: str, operation: str, key: dict[str, object]) -> str:
    return fingerprint({"v": MAPPING_VERSION, "tenant": tenant, "op": operation, **key})


def _part_key(digest: str, suffix: str) -> dict[str, object]:
    return {"digest": digest, "suffix": suffix}


def _canonical_directions(directions: Sequence[Vec3]) -> tuple[Vec3, ...]:
    """``directions`` without repeats (within ``SERVED_DIRECTION_TOL``), sorted.

    The part keeps added directions as a set, so the order and repetition of a
    request change nothing the Engine does; one canonical list makes one
    fingerprint, and so one spend.
    """
    kept: list[Vec3] = []
    for d in sorted(directions, key=lambda v: (v.x, v.y, v.z)):
        if not any((d - k).length() < SERVED_DIRECTION_TOL for k in kept):
            kept.append(d)
    return tuple(kept)


def _body_directions(rec: Receipt) -> tuple[Vec3, ...]:
    """The directions an analyze receipt's request added (none for a plain one)."""
    try:
        body = obj(loads(rec.request), "receipt.request").get("body")
    except CamKitError:
        return ()
    raw = body.get("directions") if isinstance(body, dict) else None
    out: list[Vec3] = []
    for d in raw if isinstance(raw, list) else []:
        if not isinstance(d, dict):
            continue
        x, y, z = d.get("x"), d.get("y"), d.get("z")
        if (
            isinstance(x, int | float)
            and isinstance(y, int | float)
            and isinstance(z, int | float)
        ):
            out.append(Vec3(float(x), float(y), float(z)))
    return tuple(out)


def _covers(served: Sequence[Vec3], asked: Sequence[Vec3]) -> bool:
    """Every ``asked`` direction is among the ``served`` added ones."""
    have = [v.normalized() for v in served if v.length() > 0]
    return all(
        any((a.normalized() - h).length() < SERVED_DIRECTION_TOL for h in have)
        for a in asked
    )


def _asked(recs: Sequence[Receipt]) -> tuple[Vec3, ...]:
    """Every direction added to the part by these analyze receipts."""
    return _canonical_directions([d for r in recs for d in _body_directions(r)])


def _analyze_request(part_id: str, directions: tuple[Vec3, ...]) -> dict[str, object]:
    body: dict[str, object] | None = (
        {"directions": [_vec_wire(d) for d in directions]} if directions else None
    )
    return {
        "method": "PATCH",
        "path": f"/v1/parts/{part_id}",
        "query": {"featureDetails": "true"},
        "body": body,
    }


def _analyze_fingerprint(tenant: str, digest: str, request: dict[str, object]) -> str:
    return fingerprint(
        {
            "v": MAPPING_VERSION,
            "tenant": tenant,
            "op": "analyze",
            "digest": digest,
            "request": request,
        }
    )


def _plan_request(report: Report, body: dict[str, object]) -> dict[str, object]:
    return {
        "method": "POST",
        "path": f"/v1/parts/{report.part_id}/plans",
        "query": {},
        "body": body,
    }


def _plan_fingerprint(tenant: str, report: Report, request: dict[str, object]) -> str:
    return fingerprint(
        {
            "v": MAPPING_VERSION,
            "tenant": tenant,
            "op": "plan",
            "digest": report.source_digest,
            "report": report.report_id,
            "kernel": report.kernel_version,
            "preparation": report.preparation_id,
            "request": request,
        }
    )


def _toolpaths_request(plan: Plan) -> dict[str, object]:
    return {
        "method": "POST",
        "path": f"/v1/plans/{plan.plan_id}/toolpaths",
        "query": {},
        "body": None,
    }


def _toolpaths_fingerprint(tenant: str, plan: Plan, request: dict[str, object]) -> str:
    return fingerprint(
        {
            "v": MAPPING_VERSION,
            "tenant": tenant,
            "op": "toolpaths",
            "plan": str(plan.plan_id),
            "request": request,
        }
    )


class Engine:
    """Synchronous Toolpath Engine client. Use ``with Engine.open() as engine:``.

    Methods must not be called from a thread with a running asyncio loop; use
    ``await asyncio.to_thread(...)`` there. Calls from several threads run one
    at a time.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        store: ReceiptStore | None = None,
        timeout_s: float = 60.0,
        _transport: httpx.AsyncBaseTransport | None = None,
        _reconnect: WaitForJobReconnect | None = None,
    ) -> None:
        self._api_key_arg = api_key
        self._base_url = base_url.rstrip("/")
        self._origin = _origin(base_url)
        self.store: ReceiptStore = store if store is not None else MemoryReceiptStore()
        self._timeout_s = timeout_s
        self._transport = _transport
        self._reconnect = _reconnect or DEFAULT_RECONNECT
        self._runner: asyncio.Runner | None = None
        # One call at a time: a second thread's Runner.run would schedule its
        # coroutine on the loop the first thread is running, so the call would
        # still be sent while its caller got a RuntimeError.
        self._run_lock = threading.Lock()
        self._client: AuthenticatedClient | None = None
        self._key: str | None = None
        self._identity: KeyIdentity | None = None
        self._closed = False
        self.owner = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:12]}"
        _LIVE_OWNERS.add(self.owner)
        self._upload_urls: dict[str, tuple[str, str]] = {}  # resource -> (url, digest)
        self._reports: dict[str, Report] = {}
        self._plans: dict[str, Plan] = {}
        self._libraries: dict[str, LibraryRef] = {}

    @classmethod
    def open(
        cls,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        store: ReceiptStore | None = None,
        timeout_s: float = 60.0,
        _transport: httpx.AsyncBaseTransport | None = None,
        _reconnect: WaitForJobReconnect | None = None,
    ) -> Engine:
        """Open an Engine session. Nothing connects until the first call.

        ``base_url`` defaults to ``TOOLPATH_API_URL``, then the production API.

        ``store`` defaults to in-memory receipts. ``_transport`` and
        ``_reconnect`` are private test hooks: an httpx transport used for both
        the API client and presigned uploads, and the job wait policy.
        """
        for name in ("httpx", "httpcore"):  # their INFO logs carry presigned URLs
            logging.getLogger(name).setLevel(logging.WARNING)
        return cls(
            api_key=api_key,
            base_url=resolve_base_url(base_url),
            store=store,
            timeout_s=timeout_s,
            _transport=_transport,
            _reconnect=_reconnect,
        )

    @property
    def api_origin(self) -> str:
        """Scheme, host and port of the API this session talks to."""
        return self._origin

    def __repr__(self) -> str:
        who = "unvalidated" if self._identity is None else self._identity.key_id
        return f"Engine({self._origin} key={who} store={self.store!r})"

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Close the HTTP client, then the event loop runner."""
        with self._run_lock:
            if self._closed:
                return
            self._closed = True
            _LIVE_OWNERS.discard(self.owner)
            runner, client = self._runner, self._client
            self._runner = self._client = None
            try:
                if runner is not None and client is not None:
                    with contextlib.suppress(Exception):
                        runner.run(client.get_async_httpx_client().aclose())
            finally:
                if runner is not None:
                    runner.close()

    # ------------------------------------------------------------------ plumbing

    def _run[T](self, make: Callable[[], Coroutine[object, object, T]]) -> T:
        try:
            loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            raise CamKitError(
                "event_loop_running",
                "Engine methods are synchronous and cannot run on a thread with a "
                "running asyncio loop. Call them via `await asyncio.to_thread(...)`.",
            )
        with self._run_lock:
            if self._closed:
                raise CamKitError("engine_closed", "This Engine session is closed")
            if self._runner is None:
                self._runner = asyncio.Runner()
            return self._runner.run(make())

    def _secrets(self) -> tuple[str, ...]:
        return (self._key,) if self._key else ()

    def _api(self) -> AuthenticatedClient:
        if self._client is None:
            key = resolve_api_key(self._api_key_arg)
            self._key = key
            httpx_args: dict[str, object] = {
                "event_hooks": {"response": [remember_response]}
            }
            if self._transport is not None:
                httpx_args["transport"] = self._transport
            self._client = AuthenticatedClient(
                base_url=self._base_url,
                token=key,
                timeout=httpx.Timeout(
                    self._timeout_s, connect=min(10.0, self._timeout_s)
                ),
                headers={"User-Agent": f"toolpath-cam-kit/{__version__}"},
                follow_redirects=False,
                httpx_args=httpx_args,
            )
        return self._client

    async def _upload(self, url: str, data: bytes, *, what: str) -> None:
        """PUT to a presigned URL with the SDK helper. No Authorization header."""
        args: dict[str, object] = {
            "timeout": httpx.Timeout(max(self._timeout_s, 120.0), connect=10.0),
            "follow_redirects": False,
        }
        if self._transport is not None:
            args["transport"] = self._transport
        last: Exception | None = None
        for _ in range(2):  # identical bytes to the same in-memory URL only
            try:
                await upload_to_presigned_url(url, data, httpx_args=args)
                return
            except RuntimeError as e:
                last = e
        cause = sanitize(str(last), self._secrets()) if last else "unknown"
        raise EngineError("upload_failed", f"Could not upload the {what}: {cause}")

    async def _call[R, T](
        self,
        route: str,
        fn: Callable[[], Awaitable[Response[R]]],
        *,
        ok: int,
        model: type[T],
    ) -> T:
        return await call(route, fn, ok=ok, model=model, secrets=self._secrets())

    async def _ident(self) -> KeyIdentity:
        if self._identity is not None:
            return self._identity
        client = self._api()
        route = "POST /v1/keys/validate"
        resp = await send(
            route,
            lambda: validate_key.asyncio_detailed(client=client),
            secrets=self._secrets(),
        )
        status = int(resp.status_code)
        parsed: object = resp.parsed
        if status == 401 and isinstance(parsed, KeyValidationResponse):
            state = parsed.status.value
            raise AuthError(
                f"{state}_api_key",
                f"{route}: the API key is {state}",
                status=401,
                route=route,
            )
        if status != 200 or not isinstance(parsed, KeyValidationResponse):
            code, text = problem_of(status, parsed, resp.content)
            if status == 200:
                raise EngineError(
                    "incompatible_payload", f"{route}: unreadable body", route=route
                )
            raise status_error(status, route, code, text, secrets=self._secrets())
        org, key_id, prefix = parsed.org_id, parsed.key_id, parsed.key_prefix
        if isinstance(org, Unset) or isinstance(key_id, Unset):
            raise EngineError(
                "identity_unavailable",
                f"{route} did not return orgId/keyId, so cached state cannot be "
                "scoped to this key",
                status=200,
                route=route,
            )
        self._identity = KeyIdentity(
            api_origin=self._origin,
            org_id=str(org),
            key_id=str(key_id),
            key_prefix=None if isinstance(prefix, Unset) else prefix,
        )
        log.info("engine identity", extra={"org_id": str(org), "key_id": str(key_id)})
        return self._identity

    # ---------------------------------------------------------------- receipts

    async def _await_peer(self, fp: str, rec: Receipt) -> Receipt:
        """For unkeyed allocations: wait while a live peer holds the claim."""
        deadline = time.monotonic() + PEER_LEASE_S
        while (
            rec.state == "pending"
            and rec.owner != self.owner
            and _owner_alive(rec.owner)
            and time.time() - rec.updated_at < PEER_LEASE_S
            and time.monotonic() < deadline
        ):
            await asyncio.sleep(0.25)
            latest = self.store.get(fp)
            if latest is None:
                break
            rec = latest
        return rec

    async def _drive(
        self,
        rec: Receipt,
        *,
        route: str,
        dispatch: Callable[[Receipt], Awaitable[tuple[str, str | None]]],
    ) -> tuple[Receipt, JobDetail | None]:
        """Take a keyed receipt to ``succeeded``: dispatch (or replay with the
        same key), record the job, wait. Returns the job when one was waited."""
        fp = rec.fingerprint
        if rec.state == "failed":
            raise JobFailed(rec.job_id or "?", rec.error or "failed", route=route)
        if rec.state == "indeterminate":
            raise EngineError(
                "indeterminate",
                f"{route}: the outcome of job {rec.job_id} could not be "
                f"established ({rec.error}); repeat with refresh=True to start anew",
                route=route,
            )
        if rec.state == "succeeded":
            return rec, None
        if rec.state == "pending":
            try:
                job_id, resource_id = await dispatch(rec)
            except EngineError as e:
                if e.status is not None and 400 <= e.status < 500 and e.status != 429:
                    # Refused outright: no job exists. A new key lets the next
                    # call send afresh instead of replaying the refusal.
                    self.store.restart(fp, attempt=rec.attempt, owner=self.owner)
                raise
            rec = self.store.update(
                fp,
                attempt=rec.attempt,
                state="queued",
                job_id=job_id,
                resource_id=resource_id,
                owner=self.owner,
            )
        recorded = rec.job_id
        if recorded is None:  # pragma: no cover - queued always records a job
            raise EngineError("receipt_corrupt", f"{route}: queued without a job id")
        job = await self._wait(rec, recorded, route=route)
        rec = self.store.update(
            fp,
            attempt=rec.attempt,
            state="succeeded",
            result=canonical_json(
                {"report_id": None if job.report_id is None else str(job.report_id)}
            ).decode(),
        )
        return rec, job

    async def _wait(self, rec: Receipt, job_id: str, *, route: str) -> JobDetail:
        client = self._api()
        started = time.monotonic()
        try:
            job = await wait_for_job(client, job_id, reconnect=self._reconnect)
        except JobFailedError as e:
            err = sanitize(e.job.error or "failed", self._secrets())
            self.store.update(
                rec.fingerprint, attempt=rec.attempt, state="failed", error=err
            )
            raise JobFailed(job_id, err, route=route) from e
        except httpx.HTTPStatusError as e:
            status = e.response.status_code
            if status == 429 or status >= 500:
                # The reconnect budget ran out on a busy or failing server: the
                # job may still finish, and the recorded one is resumed next call.
                raise JobWaitInterrupted(
                    job_id, route=route, cause=f"HTTP {status}"
                ) from None
            code, text = problem_of(status, None, e.response.content)
            if status in (404, 410):
                self.store.update(
                    rec.fingerprint,
                    attempt=rec.attempt,
                    state="indeterminate",
                    error=code or f"http_{status}",
                )
            raise status_error(
                status,
                f"GET /v1/jobs/{{id}}/events ({route})",
                code,
                text,
                secrets=self._secrets(),
            ) from e
        except (RuntimeError, httpx.TransportError) as e:
            raise JobWaitInterrupted(job_id, route=route, cause=type(e).__name__) from e
        except (KeyError, ValueError, TypeError) as e:
            raise EngineError(
                "decode_failed",
                f"job {job_id} events: this SDK could not decode an event "
                f"({type(e).__name__})",
                route=route,
            ) from e
        if not _same_uuid(job.job_uuid, job_id):
            raise EngineError(
                "id_mismatch", f"{route}: waited for {job_id}, got {job.job_uuid}"
            )
        log.info(
            "engine job done",
            extra={"job_id": job_id, "wait_s": round(time.monotonic() - started, 1)},
        )
        return job

    async def _allocate(
        self,
        *,
        tenant: str,
        operation: str,
        key: dict[str, object],
        request: dict[str, object],
        data: bytes,
        digest: str,
        create: Callable[[], Awaitable[tuple[str, str, str | None]]],
        what: str,
        force_new: bool = False,
    ) -> Receipt:
        """Allocate an unkeyed upload resource (part, library) for ``data``.

        The id is persisted right after creation; the receipt succeeds only
        once the upload completed. A lost URL means a fresh allocation.
        """
        fp = _alloc_fingerprint(tenant, operation, key)
        rec, created = self.store.claim(
            fp,
            tenant=tenant,
            operation=operation,
            request=canonical_json(request).decode(),
            owner=self.owner,
        )
        if rec.state == "succeeded" and not force_new:
            return rec
        if not created:
            rec = await self._await_peer(fp, rec)
            if rec.state == "succeeded" and not force_new:
                return rec
            held = self._upload_urls.get(rec.resource_id or "")
            if rec.state == "pending" and held is not None and held[1] == digest:
                rec = self.store.update(fp, attempt=rec.attempt, owner=self.owner)
            else:
                rec = self.store.restart(fp, attempt=rec.attempt, owner=self.owner)
        if rec.resource_id is None:
            new_id, url, expires = await create()
            rec = self.store.update(
                fp,
                attempt=rec.attempt,
                resource_id=new_id,
                result=canonical_json({"expires_at": expires}).decode()
                if expires
                else None,
            )
            self._upload_urls[new_id] = (url, digest)
        resource_id = rec.resource_id
        assert resource_id is not None
        url, held_digest = self._upload_urls[resource_id]
        if held_digest != digest:  # pragma: no cover - guarded above
            raise EngineError("upload_failed", "refusing to upload different bytes")
        await self._upload(url, data, what=what)
        del self._upload_urls[resource_id]
        return self.store.update(fp, attempt=rec.attempt, state="succeeded")

    # --------------------------------------------------------------- identity

    def identity(self) -> KeyIdentity:
        """Validate the key (unmetered). Does not prove DFM (analysis) access."""
        return self._run(self._ident)

    # ---------------------------------------------------------------- analyze

    def analyze(
        self,
        source: Path,
        *,
        directions: Sequence[Vec3] | None = None,
        refresh: bool = False,
    ) -> Report:
        """Analyze a STEP (or other CAD) file and return its report.

        Identical bytes reuse the same part. Without ``directions`` the result
        is the part's current analysis: the newest recorded analysis that has
        every direction this workspace's receipts added to the part (found by
        unmetered reads), else the plain analysis (metered when not recorded).
        ``refresh=True`` without ``directions`` runs (and pays for) a new plain
        analysis, which has every direction the part keeps.

        ``directions`` (unit vectors, part space; order and repeats do not
        matter) are added to the part for good: this analysis and every later
        analysis and plan of the part look from them too, and each becomes a
        candidate unless it is within 0.1 deg of a direction the part has or
        its analysis fails. Read the served vectors back with
        ``report.direction_along``. The same ``directions`` again return the
        analysis recorded for that request without paying; ``directions=()``
        asks for the plain request's own analysis.
        """
        path = Path(source)
        asked = None if directions is None else tuple(directions)
        return self._run(lambda: self._analyze(path, asked, refresh))

    @staticmethod
    def _read_source(
        path: Path, directions: tuple[Vec3, ...]
    ) -> tuple[bytes, str, str, tuple[Vec3, ...]]:
        """The source bytes, their digest and file suffix, after local checks,
        and ``directions`` in canonical order."""
        try:
            data = path.read_bytes()
        except OSError as e:
            raise InvalidInput(
                "source_unreadable", f"Cannot read {path.name}: {e.strerror}"
            ) from e
        if len(directions) > MAX_ADDED_DIRECTIONS:
            raise InvalidInput(
                "too_many_directions",
                f"A part takes at most {MAX_ADDED_DIRECTIONS} added directions",
            )
        for d in directions:
            if not d.is_unit(UNIT_DIRECTION_TOL):
                raise InvalidInput(
                    "non_unit_direction",
                    f"Direction {fmt_vec(d)} has length {d.length():.6g}; pass "
                    "a unit vector (Vec3.normalized())",
                )
        canonical = _canonical_directions(directions)
        return data, sha256_hex(data), path.suffix.lower() or ".step", canonical

    async def _part(
        self, tenant: str, data: bytes, digest: str, filename: str, suffix: str
    ) -> Receipt:
        client = self._api()
        route = "POST /v1/parts"

        async def create() -> tuple[str, str, str | None]:
            made = await self._call(
                route,
                lambda: create_part.asyncio_detailed(client=client, filename=filename),
                ok=201,
                model=CreatePartResponse,
            )
            return str(made.part_id), made.upload_url, None

        rec = await self._allocate(
            tenant=tenant,
            operation="part",
            key=_part_key(digest, suffix),
            request={
                "method": "POST",
                "path": "/v1/parts",
                "query": {"filename": filename},
            },
            data=data,
            digest=digest,
            create=create,
            what="part source",
        )
        assert rec.resource_id is not None
        return rec

    def _analyses(self, tenant: str, part_id: str) -> tuple[Receipt, ...]:
        """Succeeded analyses of the part, newest first (receipts only)."""
        return self.store.latest(tenant, "analyze", f"/v1/parts/{part_id}")

    async def _current(self, tenant: str, part_id: str, digest: str) -> Report | None:
        """The newest recorded analysis having every direction this store's
        receipts added to the part (unmetered reads), or None when nothing was
        added or no recorded analysis has them all."""
        recs = self._analyses(tenant, part_id)
        asked = _asked(recs)
        if not asked:
            return None
        for rec in recs:
            report = self._reports.get(rec.fingerprint)
            if report is None:
                report = await self._read_report(part_id, rec, digest)
            if _covers(report.added_directions, asked):
                self._reports[rec.fingerprint] = report
                return report
        return None

    async def _analyze(
        self, path: Path, asked: tuple[Vec3, ...] | None, refresh: bool
    ) -> Report:
        data, digest, suffix, directions = self._read_source(path, asked or ())
        filename = path.name[:255] or f"part{suffix}"
        ident = await self._ident()
        part_rec = await self._part(ident.tenant, data, digest, filename, suffix)
        assert part_rec.resource_id is not None
        part_id = part_rec.resource_id
        if asked is None and not refresh:
            try:
                current = await self._current(ident.tenant, part_id, digest)
            except EngineError as e:
                self._part_gone(part_rec, e)
                raise
            if current is not None:
                return current

        request = _analyze_request(part_id, directions)
        fp = _analyze_fingerprint(ident.tenant, digest, request)
        rec, created = self.store.claim(
            fp,
            tenant=ident.tenant,
            operation="analyze",
            request=canonical_json(request).decode(),
            owner=self.owner,
        )
        if refresh and not created:
            rec = self.store.restart(fp, attempt=rec.attempt, owner=self.owner)
            self._reports.pop(fp, None)
        elif fp in self._reports and rec.state == "succeeded":
            return self._reports[fp]
        route = "PATCH /v1/parts/{id}"
        client = self._api()

        async def dispatch(r: Receipt) -> tuple[str, str | None]:
            stored = obj(loads(r.request), "receipt.request")
            raw_body = stored.get("body")
            sdk_body: UpdatePartRequest | Unset = (
                UNSET
                if raw_body is None
                else UpdatePartRequest.from_dict(obj(raw_body, "receipt.request.body"))
            )
            log.info("engine analyze queue", extra={"part_id": part_id})
            queued = await self._call(
                route,
                lambda: update_part.asyncio_detailed(
                    part_id,
                    client=client,
                    body=sdk_body,
                    feature_details=UpdatePartFeatureDetails.TRUE,
                    idempotency_key=r.idempotency_key,
                ),
                ok=202,
                model=UpdatePartResponse,
            )
            if not _same_uuid(queued.part_id, part_id):
                raise EngineError(
                    "id_mismatch", f"{route}: queued for part {queued.part_id}"
                )
            return str(queued.job_id), None

        try:
            rec, job = await self._drive(rec, route=route, dispatch=dispatch)
            if (
                job is not None
                and job.part_uuid is not None
                and not _same_uuid(job.part_uuid, part_id)
            ):
                raise EngineError(
                    "id_mismatch", f"job {rec.job_id} is for another part"
                )
            report = await self._read_report(part_id, rec, digest)
        except EngineError as e:
            self._part_gone(part_rec, e)
            raise
        self._reports[fp] = report
        return report

    def _part_gone(self, part_rec: Receipt, e: EngineError) -> None:
        if e.code in PART_GONE_CODES:
            # The pinned part no longer holds these bytes (changed, expired
            # after 15 days, deleted): the next call allocates a fresh part
            # instead of repeating the refusal forever. Marked failed, not
            # restarted: a pending claim of a live session would make every
            # other session wait out the peer lease first.
            with contextlib.suppress(ReceiptConflict):
                self.store.update(
                    part_rec.fingerprint,
                    attempt=part_rec.attempt,
                    state="failed",
                    error=e.code,
                )

    async def _read_report(self, part_id: str, rec: Receipt, digest: str) -> Report:
        """GET the part for the recorded job (unmetered; reauthorizes cache)."""
        route = "GET /v1/parts/{id}"
        client = self._api()
        job_id = rec.job_id
        assert job_id is not None
        p = await self._call(
            route,
            lambda: get_part.asyncio_detailed(part_id, client=client, job_id=job_id),
            ok=200,
            model=PartResponse,
        )
        want_report = _result(rec).get("report_id")
        if not _same_uuid(p.part_id, part_id) or not _same_uuid(p.job_id, job_id):
            raise EngineError(
                "id_mismatch",
                f"{route}: asked for part {part_id} job {job_id}, got part "
                f"{p.part_id} job {p.job_id}",
                route=route,
            )
        if want_report not in (None, "None") and not _same_uuid(
            p.report_id, want_report
        ):
            raise EngineError(
                "id_mismatch",
                f"{route}: report {p.report_id} is not the job's {want_report}",
                route=route,
            )
        try:
            return _decode.report(p, source_digest=digest)
        except (KeyError, ValueError, TypeError, AttributeError) as e:
            raise EngineError(
                "incompatible_payload",
                f"{route}: {type(e).__name__}: {e}",
                route=route,
            ) from e

    # ------------------------------------------------------------- datasheets

    def datasheets(
        self,
        report: Report,
        feature_ids: Iterable[FeatureId],
        *,
        contours: bool = False,
    ) -> Datasheets:
        """Datasheets for report features, read in chunks of 25 (unmetered).

        Hole ``top_center`` is in part space; contours are in each entry's
        ``tool_frame``. Absent or undecodable datasheets are listed in
        ``.missing``.
        """
        ids = list(dict.fromkeys(feature_ids))
        return self._run(lambda: self._datasheets(report, ids, contours))

    async def _datasheets(
        self, report: Report, ids: list[FeatureId], contours: bool
    ) -> Datasheets:
        unknown = [i for i in ids if report.features.get(i) is None]
        if unknown:
            raise InvalidInput(
                "unknown_feature",
                f"{len(unknown)} id(s) are not features of report {report.report_id}",
                choices=[{"feature_id": str(i)} for i in unknown[:20]],
            )
        await self._ident()
        client = self._api()
        route = "GET /v1/parts/{id}/features"
        found: list[Datasheet] = []
        missing: list[MissingDatasheet] = []
        for start in range(0, len(ids), DATASHEET_CHUNK):
            chunk = ids[start : start + DATASHEET_CHUNK]
            wanted = set(chunk)
            joined = ",".join(chunk)

            async def read(
                joined: str = joined,
            ) -> Response[PartFeaturesResponse | ProblemDetails]:
                return await get_part_features.asyncio_detailed(
                    report.part_id,
                    client=client,
                    ids=joined,
                    include="contours" if contours else UNSET,
                )

            resp = await self._call(route, read, ok=200, model=PartFeaturesResponse)
            seen: set[str] = set()
            for entry in resp.datasheets:
                fid = FeatureId(str(entry.feature_id))
                feature = report.features.get(fid)
                if fid not in wanted or fid in seen or feature is None:
                    raise EngineError(
                        "stale_result",
                        f"{route}: returned feature {fid} that was not requested",
                        route=route,
                    )
                if entry.feature_tag != feature.tag:
                    raise EngineError(
                        "stale_result",
                        f"{route}: feature {fid} has tag {entry.feature_tag}, report "
                        f"{report.report_id} says {feature.tag}",
                        route=route,
                    )
                seen.add(fid)
                try:
                    ds = _decode.datasheet(entry)
                except (KeyError, ValueError, TypeError, AttributeError, CamKitError):
                    ds = None
                raw: object = entry.datasheet
                if ds is not None:
                    found.append(ds)
                else:
                    missing.append(
                        MissingDatasheet(
                            fid, "absent" if raw is None else "undecodable"
                        )
                    )
            for nf in resp.not_found:
                if nf not in wanted or nf in seen:
                    raise EngineError(
                        "stale_result", f"{route}: notFound lists {nf}", route=route
                    )
                seen.add(nf)
                missing.append(MissingDatasheet(FeatureId(nf), "not_found"))
            missing += [MissingDatasheet(f, "absent") for f in chunk if f not in seen]
        return Datasheets(found, missing=missing, report_id=report.report_id)

    # ---------------------------------------------------------- tool libraries

    def upload_library(self, data: bytes, *, name: str) -> LibraryRef:
        """Upload a Fusion tool library JSON once per content digest.

        A cached upload is reused after an unmetered read confirms it has not
        expired; an expired one is uploaded again.
        """
        if not 1 <= len(name) <= 100:
            raise InvalidInput("invalid_name", "name must be 1..100 characters")
        return self._run(lambda: self._upload_library(bytes(data), name))

    async def _upload_library(self, data: bytes, name: str) -> LibraryRef:
        digest = sha256_hex(data)
        ident = await self._ident()
        if digest in self._libraries:
            return self._libraries[digest]
        client = self._api()
        create_route = "POST /v1/tool-libraries"

        async def create() -> tuple[str, str, str | None]:
            made = await self._call(
                create_route,
                lambda: create_tool_library.asyncio_detailed(
                    client=client, filename=name
                ),
                ok=201,
                model=CreateToolLibraryResponse,
            )
            return (
                str(made.tool_library_id),
                made.upload_url,
                made.expires_at.isoformat(),
            )

        async def alloc(force_new: bool) -> str:
            rec = await self._allocate(
                tenant=ident.tenant,
                operation="tool_library",
                key={"digest": digest},
                request={
                    "method": "POST",
                    "path": "/v1/tool-libraries",
                    "query": {"filename": name},
                },
                data=data,
                digest=digest,
                create=create,
                what="tool library",
                force_new=force_new,
            )
            assert rec.resource_id is not None
            return rec.resource_id

        library_id = await alloc(False)
        expires = await self._library_expiry(library_id)
        if expires is None:  # expired or gone: upload again
            library_id = await alloc(True)
            expires = await self._library_expiry(library_id)
        ref = LibraryRef(
            tool_library_id=ToolLibraryId(library_id),
            digest=digest,
            name=name,
            expires_at=None if expires is None else expires.isoformat(),
        )
        self._libraries[digest] = ref
        return ref

    async def _library_expiry(self, library_id: str) -> datetime | None:
        """Expiry from an unmetered GET, or None if gone, expired or close to it."""
        route = "GET /v1/tool-libraries/{id}"
        client = self._api()
        try:
            got = await self._call(
                route,
                lambda: get_tool_library.asyncio_detailed(
                    uuid.UUID(library_id), client=client
                ),
                ok=200,
                model=ToolLibraryResponse,
            )
        except EngineError as e:
            if e.status in (404, 410):
                return None
            raise
        expires = got.expires_at
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        if expires <= datetime.now(UTC) + LIBRARY_EXPIRY_MARGIN:
            return None
        return expires

    # -------------------------------------------------------------------- plan

    def plan(
        self,
        report: Report,
        inputs: PlanInputs,
        *,
        only_directions: Sequence[Vec3] | None = None,
        start_directions: Sequence[Vec3] | None = None,
        refresh: bool = False,
    ) -> Plan:
        """Queue a plan for the report's part and return it once planned.

        ``only_directions`` restricts setups to exactly those served candidate
        directions; ``start_directions`` seeds them and lets the planner append
        more. Neither lets it choose freely. They are mutually exclusive.
        """
        only, seed = self._directions(only_directions, start_directions)
        return self._run(lambda: self._plan(report, inputs, only, seed, refresh))

    @staticmethod
    def _directions(
        only_directions: Sequence[Vec3] | None, start_directions: Sequence[Vec3] | None
    ) -> tuple[tuple[Vec3, ...] | None, tuple[Vec3, ...] | None]:
        if only_directions is not None and start_directions is not None:
            raise InvalidInput(
                "conflicting_directions",
                "Pass only_directions or start_directions, not both",
            )
        only = None if only_directions is None else tuple(only_directions)
        seed = None if start_directions is None else tuple(start_directions)
        return only, seed

    def _plan_spec(
        self, report: Report, dirs: tuple[Vec3, ...], *, only: bool
    ) -> dict[str, object]:
        if not dirs:
            raise InvalidInput("empty_directions", "Name at least one direction")
        if report.preparation_id is None:
            raise EngineError(
                "preparation_unavailable",
                f"Report {report.report_id} has no preparationId; a direction-"
                "constrained plan cannot be stated against it",
            )
        choices = [{"direction": fmt_vec(c)} for c in report.candidate_directions]
        for d in dirs:
            if d in report.candidate_directions:
                continue
            near = [c for c in report.candidate_directions if c.angle_deg_to(d) <= 0.1]
            hint = (
                "Use report.direction_along(v) to get the exact served vector."
                if near
                else "Analyze again with directions=[...] including it, then plan."
            )
            raise InvalidInput(
                "direction_not_candidate",
                f"{fmt_vec(d)} is not a candidate direction of report "
                f"{report.report_id}. {hint}",
                choices=choices,
            )
        spec: dict[str, object] = {
            "preparationId": report.preparation_id,
            "setups": [{"direction": _vec_wire(d)} for d in dirs],
        }
        if only:
            spec["additionalDirections"] = []
        return spec

    def _plan_body(
        self,
        report: Report,
        inputs: PlanInputs,
        only: tuple[Vec3, ...] | None,
        seed: tuple[Vec3, ...] | None,
    ) -> dict[str, object]:
        """The validated ``PartJobRequest`` body for these inputs."""
        body = inputs.to_wire()
        if only is not None:
            body["planSpec"] = self._plan_spec(report, only, only=True)
        elif seed is not None:
            body["planSpec"] = self._plan_spec(report, seed, only=False)
        try:
            sdk_body = PartJobRequest.from_dict(body)
        except (KeyError, ValueError, TypeError) as e:
            raise InvalidInput(
                "invalid_plan_request", f"{type(e).__name__}: {e}"
            ) from e
        if canonical_json(sdk_body.to_dict()) != canonical_json(body):
            raise EngineError(
                "request_mapping_failed",
                "The SDK request model does not round-trip the plan inputs",
            )
        return body

    async def _plan(
        self,
        report: Report,
        inputs: PlanInputs,
        only: tuple[Vec3, ...] | None,
        seed: tuple[Vec3, ...] | None,
        refresh: bool,
    ) -> Plan:
        body = self._plan_body(report, inputs, only, seed)
        ident = await self._ident()
        request = _plan_request(report, body)
        fp = _plan_fingerprint(ident.tenant, report, request)
        rec, created = self.store.claim(
            fp,
            tenant=ident.tenant,
            operation="plan",
            request=canonical_json(request).decode(),
            owner=self.owner,
        )
        if refresh and not created:
            rec = self.store.restart(fp, attempt=rec.attempt, owner=self.owner)
            self._plans.pop(fp, None)
        elif fp in self._plans and rec.state == "succeeded":
            return self._plans[fp]
        route = "POST /v1/parts/{id}/plans"
        client = self._api()

        async def dispatch(r: Receipt) -> tuple[str, str | None]:
            stored = obj(loads(r.request), "receipt.request")
            replay = PartJobRequest.from_dict(
                obj(stored.get("body"), "receipt.request.body")
            )
            log.info("engine plan queue", extra={"part_id": report.part_id})
            queued = await self._call(
                route,
                lambda: create_plan.asyncio_detailed(
                    report.part_id,
                    client=client,
                    body=replay,
                    idempotency_key=r.idempotency_key,
                ),
                ok=202,
                model=QueuePartJobResponse,
            )
            if not _same_uuid(queued.part_id, report.part_id):
                raise EngineError("id_mismatch", f"{route}: queued for another part")
            return str(queued.job_id), str(queued.plan_id)

        try:
            rec, _job = await self._drive(rec, route=route, dispatch=dispatch)
        except EngineError as e:
            if e.code.startswith("tool_library_"):
                # Re-check every library on the next upload_library call.
                self._libraries.clear()
            raise
        plan = await self._read_plan(report, rec)
        # Local facts for ``Workspace.plans()``; the request does not carry them.
        with contextlib.suppress(ReceiptConflict):
            self.store.update(
                fp,
                attempt=rec.attempt,
                result=canonical_json(
                    {
                        "plan_id": str(plan.plan_id),
                        "report_id": str(report.report_id),
                        "preparation_id": report.preparation_id,
                        "kernel_version": plan.kernel_version,
                        "setups": len(plan.setups),
                    }
                ).decode(),
            )
        if only is not None:
            allowed = set(only)
            extra = [s for s in plan.setups if s.direction not in allowed]
            if extra:
                raise EngineError(
                    "plan_widened",
                    f"Plan {plan.plan_id} has {len(extra)} setup(s) outside "
                    "only_directions",
                    route=route,
                )
        self._plans[fp] = plan
        return plan

    async def _read_plan(self, report: Report, rec: Receipt) -> Plan:
        route = "GET /v1/plans/{planId}"
        plan_id, job_id = rec.resource_id, rec.job_id
        assert plan_id is not None and job_id is not None
        client = self._api()
        p = await self._call(
            route,
            lambda: get_plan.asyncio_detailed(plan_id, client=client),
            ok=200,
            model=PlanResponse,
        )
        problems = []
        if not _same_uuid(p.plan_id, plan_id):
            problems.append(f"plan {p.plan_id} != {plan_id}")
        if not _same_uuid(p.part_id, report.part_id):
            problems.append(f"part {p.part_id} != {report.part_id}")
        if (
            not _same_uuid(p.job_id, job_id)
            and p.level is not PlanResponseLevel.TOOLPATHED
        ):
            problems.append(f"job {p.job_id} != {job_id}")
        if problems:
            raise EngineError(
                "id_mismatch", f"{route}: " + "; ".join(problems), route=route
            )
        try:
            plan = _decode.plan(p, report=report)
        except (KeyError, ValueError, TypeError, AttributeError) as e:
            raise EngineError(
                "incompatible_payload", f"{route}: {type(e).__name__}: {e}", route=route
            ) from e
        if not plan.region_space_verified:
            log.warning(
                "plan region space unverified",
                extra={
                    "plan_id": plan_id,
                    "kernel": plan.kernel_version,
                    "report_kernel": report.kernel_version,
                },
            )
        return plan

    def recorded_plan(self, report: Report, plan_id: str) -> Plan:
        """The plan ``plan_id`` this store recorded for ``report`` (unmetered).

        ``plan_id`` may be a unique prefix of at least 8 characters. Raises
        ``InvalidInput``: ``unknown_plan`` when no succeeded plan of the part
        has that id, ``plan_report_changed`` when the plan was made from
        another analysis of the part (directions were added since: plan again).
        """
        return self._run(lambda: self._recorded_plan(report, plan_id))

    async def _recorded_plan(self, report: Report, plan_id: str) -> Plan:
        ident = await self._ident()
        want = plan_id.strip().lower()
        recs = self.store.latest(
            ident.tenant, "plan", f"/v1/parts/{report.part_id}/plans"
        )
        hits = [
            r
            for r in recs
            if r.resource_id is not None
            and len(want) >= 8
            and r.resource_id.lower().startswith(want)
        ]
        if len({r.resource_id for r in hits}) != 1:
            raise InvalidInput(
                "unknown_plan",
                f"No single recorded plan of part {report.part_id} has id {plan_id!r}",
                choices=[{"plan_id": str(r.resource_id)} for r in recs[:20]],
            )
        rec = hits[0]
        made_from = _result(rec).get("report_id")
        if made_from not in (None, "None") and made_from != str(report.report_id):
            raise InvalidInput(
                "plan_report_changed",
                f"Plan {rec.resource_id} was made from analysis {made_from}, not "
                f"the part's current analysis {report.report_id} (directions were "
                "added since, so features and preparationId may differ): plan again.",
            )
        fp = rec.fingerprint
        if fp not in self._plans:
            self._plans[fp] = await self._read_plan(report, rec)
        return self._plans[fp]

    # --------------------------------------------------------------- toolpaths

    def toolpaths(self, plan: Plan, *, refresh: bool = False) -> ToolpathResult:
        """Calculate ``plan``'s toolpaths (metered) and return them once done.

        Sends ``POST /v1/plans/{planId}/toolpaths`` under a receipt, so a repeat
        reattaches to the recorded job instead of paying again. Toolpaths that
        already exist for the plan (an unmetered read finds them) are returned
        without a new calculation unless ``refresh=True``.
        """
        return self._run(lambda: self._toolpaths(plan, refresh))

    async def _toolpaths(self, plan: Plan, refresh: bool) -> ToolpathResult:
        ident = await self._ident()
        request = _toolpaths_request(plan)
        fp = _toolpaths_fingerprint(ident.tenant, plan, request)
        known = self.store.get(fp)
        if not refresh and known is None:
            existing = await self._read_toolpaths(plan, None, missing_ok=True)
            if existing is not None:
                return existing
        rec, created = self.store.claim(
            fp,
            tenant=ident.tenant,
            operation="toolpaths",
            request=canonical_json(request).decode(),
            owner=self.owner,
        )
        if refresh and not created:
            rec = self.store.restart(fp, attempt=rec.attempt, owner=self.owner)
        route = "POST /v1/plans/{planId}/toolpaths"
        client = self._api()

        async def dispatch(r: Receipt) -> tuple[str, str | None]:
            log.info("engine toolpaths queue", extra={"plan_id": str(plan.plan_id)})
            queued = await self._call(
                route,
                lambda: recalculate_toolpaths.asyncio_detailed(
                    str(plan.plan_id), client=client, idempotency_key=r.idempotency_key
                ),
                ok=202,
                model=QueuePartJobResponse,
            )
            if not _same_uuid(queued.plan_id, plan.plan_id):
                raise EngineError("id_mismatch", f"{route}: queued for another plan")
            return str(queued.job_id), str(queued.plan_id)

        rec, _job = await self._drive(rec, route=route, dispatch=dispatch)
        result = await self._read_toolpaths(plan, rec.job_id, missing_ok=False)
        assert result is not None
        with contextlib.suppress(ReceiptConflict):
            self.store.update(
                fp,
                attempt=rec.attempt,
                result=canonical_json(
                    {
                        "plan_id": str(plan.plan_id),
                        "job_id": str(result.job_id),
                        "kernel_version": result.kernel_version,
                        "cam_export": result.cam_export_available,
                    }
                ).decode(),
            )
        return result

    async def _get_toolpaths(
        self, plan: Plan, *, missing_ok: bool
    ) -> ToolpathsResponse | None:
        route = "GET /v1/plans/{planId}/toolpaths"
        client = self._api()
        try:
            got = await self._call(
                route,
                lambda: get_toolpaths.asyncio_detailed(
                    str(plan.plan_id), client=client
                ),
                ok=200,
                model=ToolpathsResponse,
            )
        except EngineError as e:
            if missing_ok and e.status == 409:
                return None
            if e.status == 409:
                raise EngineError(
                    "toolpaths_required",
                    f"Plan {plan.plan_id} has no calculated toolpaths: call "
                    "engine.toolpaths(plan) (metered) first",
                    status=409,
                    route=route,
                ) from e
            raise
        if not _same_uuid(got.plan_id, plan.plan_id) or not _same_uuid(
            got.part_id, plan.part_id
        ):
            raise EngineError(
                "id_mismatch",
                f"{route}: asked for plan {plan.plan_id}, got {got.plan_id}",
                route=route,
            )
        return got

    async def _read_toolpaths(
        self, plan: Plan, job_id: str | None, *, missing_ok: bool
    ) -> ToolpathResult | None:
        """GET the plan's toolpaths (unmetered). None if none and ``missing_ok``."""
        route = "GET /v1/plans/{planId}/toolpaths"
        got = await self._get_toolpaths(plan, missing_ok=missing_ok)
        if got is None:
            return None
        if job_id is not None and not _same_uuid(got.job_id, job_id):
            log.warning(
                "toolpaths served by another job",
                extra={"plan_id": str(plan.plan_id), "job_id": str(got.job_id)},
            )
        try:
            return _decode.toolpaths(got)
        except (KeyError, ValueError, TypeError, AttributeError) as e:
            raise EngineError(
                "incompatible_payload", f"{route}: {type(e).__name__}: {e}", route=route
            ) from e

    def cam_export(self, plan: Plan, *, cache_dir: Path | None = None) -> CamExport:
        """Download and read ``plan``'s CAM export (unmetered; experimental).

        The plan's toolpaths must have been calculated (``toolpaths``). The zip
        is kept as ``<cache_dir>/<sha256>.zip`` (pass a workspace's
        ``artifacts.root``) and reused while the Engine serves the same
        toolpath job. The presigned URL is never logged or stored.
        """
        data = self._run(lambda: self._cam_export_bytes(plan, cache_dir))
        return read_cam_export(data)

    async def _cam_export_bytes(self, plan: Plan, cache_dir: Path | None) -> bytes:
        route = "GET camExportUrl"
        ident = await self._ident()
        got = await self._get_toolpaths(plan, missing_ok=False)
        assert got is not None
        job_id = str(got.job_id)
        # The digest is kept on the plan's toolpaths receipt, when this kit
        # calculated them; the bytes are content-addressed in ``cache_dir``.
        fp = _toolpaths_fingerprint(ident.tenant, plan, _toolpaths_request(plan))
        rec = self.store.get(fp)
        recorded = _result(rec) if rec is not None and rec.state == "succeeded" else {}
        if cache_dir is not None and recorded.get("job_id") == job_id:
            digest = recorded.get("cam_export_sha256", "")
            path = cache_dir / f"{digest}.zip"
            if digest:
                with contextlib.suppress(OSError):
                    data = path.read_bytes()
                    if sha256_hex(data) == digest:
                        return data
        url: object = got.cam_export_url
        if not isinstance(url, str) or not url:
            raise EngineError(
                "cam_export_unavailable",
                f"Plan {plan.plan_id} has no CAM export (calculated before API "
                "1.37, or a toolpath tilts the tool)",
                route=route,
            )
        data = await self._download(url, what="CAM export", route=route)
        digest = sha256_hex(data)
        if cache_dir is not None:
            _keep(cache_dir / f"{digest}.zip", data, digest)
            if rec is not None and rec.result and recorded.get("job_id") == job_id:
                raw = obj(loads(rec.result), "receipt.result")
                with contextlib.suppress(ReceiptConflict):
                    self.store.update(
                        fp,
                        attempt=rec.attempt,
                        result=canonical_json(
                            {**raw, "cam_export_sha256": digest}
                        ).decode(),
                    )
        return data

    def analysis_mesh(
        self,
        report: Report,
        *,
        cache_dir: Path | None = None,
        known_sha256: str | None = None,
    ) -> AnalysisMesh:
        """Download and decode ``report``'s analysis mesh (unmetered).

        Region triangle ranges (``Region.triangle_start``/``triangle_end``)
        index this mesh. It is read from ``GET /v1/parts/{id}`` for the
        report's job (STL preferred, else GLB) and downloaded from the
        presigned URL without the API key; the URL is never logged or stored.
        With ``cache_dir`` the bytes are kept as ``<sha256>.<stl|glb>``; pass
        the recorded ``known_sha256`` to reuse them without any request.
        """
        return self._run(lambda: self._analysis_mesh(report, cache_dir, known_sha256))

    async def _analysis_mesh(
        self, report: Report, cache_dir: Path | None, known_sha256: str | None
    ) -> AnalysisMesh:
        fmt: MeshFormat
        if cache_dir is not None and known_sha256:
            for fmt in ("stl", "glb"):
                with contextlib.suppress(OSError):
                    data = (cache_dir / f"{known_sha256}.{fmt}").read_bytes()
                    if sha256_hex(data) == known_sha256:
                        cached = AnalysisMesh.decode(
                            data,
                            fmt=fmt,
                            report_id=report.report_id,
                            sha256=known_sha256,
                        )
                        cached.check(report)
                        return cached
        route = "GET /v1/parts/{id}"
        client = self._api()
        part_id, job_id = str(report.part_id), str(report.job_id)
        p = await self._call(
            route,
            lambda: get_part.asyncio_detailed(part_id, client=client, job_id=job_id),
            ok=200,
            model=PartResponse,
        )
        if not _same_uuid(p.report_id, str(report.report_id)):
            raise EngineError(
                "id_mismatch",
                f"{route}: report {p.report_id} is not {report.report_id}",
                route=route,
            )
        stl: object = p.mesh_stl_url
        glb: object = p.mesh_glb_url
        if isinstance(stl, str) and stl:
            url, fmt = stl, "stl"
        elif isinstance(glb, str) and glb:
            url, fmt = glb, "glb"
        else:
            raise EngineError(
                "mesh_unavailable",
                f"Report {report.report_id} serves no analysis mesh",
                route=route,
            )
        data = await self._download(url, what="analysis mesh", route=f"GET mesh {fmt}")
        digest = sha256_hex(data)
        mesh = AnalysisMesh.decode(
            data, fmt=fmt, report_id=report.report_id, sha256=digest
        )
        mesh.check(report)
        served = _opt_count(p.mesh_triangle_count)
        if served is not None and served != mesh.triangle_count:
            raise EngineError(
                "mesh_mismatch",
                f"The {fmt} mesh has {mesh.triangle_count} triangles; the part "
                f"says {served}",
                route=route,
            )
        if cache_dir is not None:
            _keep(cache_dir / f"{digest}.{fmt}", data, digest)
        return mesh

    async def _download(self, url: str, *, what: str, route: str) -> bytes:
        """GET a presigned URL without the API key. Errors never carry the URL.

        A connection closed early can end a body without an error, so a body
        shorter or longer than its ``Content-Length`` is refused (unless it is
        content-encoded, where the header counts the encoded bytes).
        """
        args: dict[str, object] = {}
        if self._transport is not None:
            args["transport"] = self._transport
        chunks: list[bytes] = []
        size = status = 0
        expected: str | None = None
        try:
            async with (
                httpx.AsyncClient(
                    timeout=httpx.Timeout(max(self._timeout_s, 120.0), connect=10.0),
                    follow_redirects=False,
                    **args,  # type: ignore[arg-type]
                ) as http,
                http.stream("GET", url) as resp,
            ):
                status = resp.status_code
                if status == 200:
                    # Streamed, so the cap bounds memory, not just the result.
                    async for chunk in resp.aiter_bytes():
                        size += len(chunk)
                        if size > MAX_DOWNLOAD_BYTES:
                            break
                        chunks.append(chunk)
                    if resp.headers.get("content-encoding", "identity") == "identity":
                        expected = resp.headers.get("content-length")
        except httpx.HTTPError as e:
            raise EngineError(
                "download_failed",
                f"Could not download the {what}: {type(e).__name__}",
                route=route,
            ) from None
        if status != 200:
            raise EngineError(
                "download_failed",
                f"Could not download the {what}: HTTP {status}",
                status=status,
                route=route,
            )
        if size > MAX_DOWNLOAD_BYTES:
            raise EngineError(
                "download_failed", f"The {what} is over {MAX_DOWNLOAD_BYTES} bytes"
            )
        if expected is not None and expected.isdigit() and int(expected) != size:
            raise EngineError(
                "download_failed",
                f"The {what} download ended at {size} of {expected} bytes",
                route=route,
            )
        return b"".join(chunks)

    # ----------------------------------------------------------------- status

    def identity_known(self) -> bool:
        """True once this session validated its key (``identity()`` or a call)."""
        return self._identity is not None

    def analysis_status(
        self,
        source: Path,
        *,
        directions: Sequence[Vec3] | None = None,
        refresh: bool = False,
    ) -> CacheStatus:
        """Would ``analyze(source, ...)`` spend? Reads receipts only: no request.

        The key must have been validated in this session (``identity()``), else
        the state is ``identity_unknown``. A cached receipt in a new session is
        still re-read with an unmetered GET (it reauthorizes product access)
        before it is returned. Without ``directions`` it answers for the part's
        current analysis, like ``analyze``: the newest recorded one (its added
        directions are confirmed by the unmetered read; when they fall short,
        ``analyze`` asks for the plain analysis instead). See ``CacheStatus``.
        """
        asked = () if directions is None else tuple(directions)
        _data, digest, suffix, canonical = self._read_source(Path(source), asked)
        ident = self._identity
        if ident is None:
            return _unknown_identity("analyze")
        part = self.store.get(
            _alloc_fingerprint(ident.tenant, "part", _part_key(digest, suffix))
        )
        part_id = part.resource_id if part is not None else None
        if part is None or part.state != "succeeded" or part_id is None:
            return CacheStatus(
                "analyze",
                "would_spend",
                True,
                "No uploaded part is on record: it would be uploaded (unmetered), "
                "then a metered analysis queued.",
            )
        if directions is None and not refresh:
            recs = self._analyses(ident.tenant, part_id)
            added = _asked(recs)
            for current in recs if added else ():
                known = self._reports.get(current.fingerprint)
                if known is None or _covers(known.added_directions, added):
                    return self._status_of(
                        "analyze",
                        current,
                        current.fingerprint,
                        part_id=part_id,
                        session=known is not None,
                    )
        request = _analyze_request(part_id, canonical)
        fp = _analyze_fingerprint(ident.tenant, digest, request)
        rec = self.store.get(fp)
        if rec is None or refresh:
            why = (
                "refresh=True starts a new analysis"
                if refresh
                else "No analysis is on record for these directions"
            )
            return CacheStatus(
                "analyze",
                "would_spend" if refresh else "would_reuse_part_only",
                True,
                f"{why}: the uploaded part would be reused and a metered analysis "
                "queued.",
                fingerprint=fp[:FINGERPRINT_PREFIX],
                job_id=None if rec is None else rec.job_id,
                part_id=part_id,
            )
        return self._status_of(
            "analyze", rec, fp, part_id=part_id, session=fp in self._reports
        )

    def plan_status(
        self,
        report: Report,
        inputs: PlanInputs,
        *,
        only_directions: Sequence[Vec3] | None = None,
        start_directions: Sequence[Vec3] | None = None,
        refresh: bool = False,
    ) -> CacheStatus:
        """Would ``plan(report, inputs, ...)`` spend? Reads receipts only.

        Same identity rule and cached-result note as ``analysis_status``.
        Invalid directions raise the same errors as ``plan``.
        """
        only, seed = self._directions(only_directions, start_directions)
        body = self._plan_body(report, inputs, only, seed)
        ident = self._identity
        if ident is None:
            return _unknown_identity("plan")
        fp = _plan_fingerprint(ident.tenant, report, _plan_request(report, body))
        rec = self.store.get(fp)
        part_id = str(report.part_id)
        if rec is None or refresh:
            return CacheStatus(
                "plan",
                "would_spend",
                True,
                "refresh=True starts a new plan: a metered plan would be queued."
                if refresh
                else "No plan is on record for these inputs: a metered plan would "
                "be queued.",
                fingerprint=fp[:FINGERPRINT_PREFIX],
                part_id=part_id,
                plan_id=None if rec is None else rec.resource_id,
                job_id=None if rec is None else rec.job_id,
            )
        return self._status_of(
            "plan", rec, fp, part_id=part_id, session=fp in self._plans
        )

    def toolpaths_status(self, plan: Plan, *, refresh: bool = False) -> CacheStatus:
        """Would ``toolpaths(plan)`` spend? Reads receipts only: no request.

        Same identity rule as ``analysis_status``. With no receipt the state is
        ``would_spend``, although ``toolpaths`` first makes an unmetered read
        and returns toolpaths another client already calculated.
        """
        ident = self._identity
        if ident is None:
            return _unknown_identity("toolpaths")
        fp = _toolpaths_fingerprint(ident.tenant, plan, _toolpaths_request(plan))
        rec = self.store.get(fp)
        part_id = str(plan.part_id)
        if rec is None or refresh:
            return CacheStatus(
                "toolpaths",
                "would_spend",
                True,
                "refresh=True starts a new metered toolpath calculation."
                if refresh
                else "No toolpath calculation is on record for this plan: one would "
                "be queued (metered) unless an unmetered read finds toolpaths "
                "already calculated.",
                fingerprint=fp[:FINGERPRINT_PREFIX],
                part_id=part_id,
                plan_id=str(plan.plan_id),
                job_id=None if rec is None else rec.job_id,
            )
        return self._status_of("toolpaths", rec, fp, part_id=part_id, session=False)

    @staticmethod
    def _status_of(
        operation: StatusOperation,
        rec: Receipt,
        fp: str,
        *,
        part_id: str,
        session: bool,
    ) -> CacheStatus:
        ids = {
            "fingerprint": fp[:FINGERPRINT_PREFIX],
            "job_id": rec.job_id,
            "part_id": part_id,
            "plan_id": rec.resource_id if operation != "analyze" else None,
        }
        what = {
            "analyze": "analysis",
            "plan": "plan",
            "toolpaths": "toolpath calculation",
        }[operation]
        if rec.state == "succeeded":
            reread = (
                "Already served in this session: returned from memory."
                if session
                else "A new session re-reads it with an unmetered GET (it "
                "reauthorizes product access) before returning it."
            )
            return CacheStatus(
                operation, "cached", False, f"The {what} is cached. {reread}", **ids
            )
        if rec.state == "queued":
            return CacheStatus(
                operation,
                "in_flight",
                False,
                f"The {what} job is queued: the call would reattach to it.",
                **ids,
            )
        if rec.state == "pending":
            return CacheStatus(
                operation,
                "in_flight",
                True,
                f"The {what} request was claimed but may not have reached the "
                "server: it would be sent with its stored idempotency key (at "
                "most one spend).",
                **ids,
            )
        if rec.state == "failed":
            return CacheStatus(
                operation,
                "failed_previously",
                False,
                f"The {what} job failed ({rec.error}): the call raises JobFailed "
                "until repeated with refresh=True.",
                **ids,
            )
        return CacheStatus(
            operation,
            "indeterminate",
            False,
            f"The {what} outcome could not be established ({rec.error}): the call "
            "raises until repeated with refresh=True.",
            **ids,
        )

    def uploaded_library(self, data: bytes, *, name: str) -> LibraryRef | None:
        """The ref a past ``upload_library`` recorded for these exact bytes.

        Reads receipts only (expiry is not checked; ``upload_library`` does
        that). None if never uploaded or the key is not yet validated.
        """
        digest = sha256_hex(bytes(data))
        known = self._libraries.get(digest)
        if known is not None or self._identity is None:
            return known
        rec = self.store.get(
            _alloc_fingerprint(
                self._identity.tenant, "tool_library", {"digest": digest}
            )
        )
        if rec is None or rec.state != "succeeded" or rec.resource_id is None:
            return None
        expires: str | None = None
        if rec.result is not None:
            raw = obj(loads(rec.result), "receipt.result").get("expires_at")
            expires = None if raw is None else str(raw)
        return LibraryRef(
            tool_library_id=ToolLibraryId(rec.resource_id),
            digest=digest,
            name=name,
            expires_at=expires,
        )


def _unknown_identity(operation: StatusOperation) -> CacheStatus:
    return CacheStatus(
        operation,
        "identity_unknown",
        True,
        "The API key has not been validated in this session, so cached work cannot "
        "be looked up. Call engine.identity() (unmetered) and ask again.",
    )
