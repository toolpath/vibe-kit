"""Receipts: durable claims on Engine work, so a paid job is never sent twice.

A receipt is keyed by a fingerprint of (tenant, source, operation, canonical
request including HTTP method, path, relevant query and body). Claiming it
commits a fresh idempotency key *before* any request is sent. Other callers
that compute the same fingerprint attach to the same receipt: they reuse its
key, its recorded job or its result.

States:

- ``pending``: claimed; the request may or may not have reached the server.
  Keyed routes replay the stored request with the same key.
- ``queued``: the server accepted it; ``job_id`` is recorded. Reattach to it.
- ``succeeded``: finished; ``resource_id`` and ``result`` say what it made.
- ``failed``: the job definitely failed. It stays failed until an explicit
  refresh starts a new attempt.
- ``indeterminate``: an unkeyed request whose outcome cannot be established.

Stores keep no presigned URLs, keys, CAD or library contents: only ids,
digests, the submitted request body and short error codes.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, Protocol

from camkit.errors import CamKitError

type ReceiptState = Literal["pending", "queued", "succeeded", "failed", "indeterminate"]

RECEIPT_STATES: tuple[ReceiptState, ...] = (
    "pending",
    "queued",
    "succeeded",
    "failed",
    "indeterminate",
)


@dataclass(frozen=True, slots=True)
class Receipt:
    """One claimed unit of Engine work. ``request`` and ``result`` are JSON text."""

    fingerprint: str
    tenant: str
    operation: str
    idempotency_key: str
    request: str
    state: ReceiptState
    attempt: int
    owner: str
    created_at: float
    updated_at: float
    job_id: str | None = None
    resource_id: str | None = None
    result: str | None = None
    error: str | None = None

    def __repr__(self) -> str:
        return (
            f"Receipt({self.operation} {self.state} attempt={self.attempt} "
            f"fp={self.fingerprint[:12]} job={self.job_id})"
        )


class ReceiptConflict(Exception):
    """A compare-and-set update lost to another writer (the attempt moved on)."""


class ReceiptStore(Protocol):
    """Durable receipt storage. Every method is one short transaction."""

    def claim(
        self, fingerprint: str, *, tenant: str, operation: str, request: str, owner: str
    ) -> tuple[Receipt, bool]:
        """Insert a new ``pending`` receipt with a fresh key, or return the
        existing one. The bool is True when this call created it."""
        ...

    def get(self, fingerprint: str) -> Receipt | None:
        """The receipt for ``fingerprint``, if any."""
        ...

    def update(
        self,
        fingerprint: str,
        *,
        attempt: int,
        state: ReceiptState | None = None,
        job_id: str | None = None,
        resource_id: str | None = None,
        result: str | None = None,
        error: str | None = None,
        owner: str | None = None,
    ) -> Receipt:
        """Set the given fields if the receipt is still on ``attempt``.

        ``None`` leaves a field unchanged. Raises ``ReceiptConflict`` when the
        attempt moved on or the receipt is gone.
        """
        ...

    def restart(self, fingerprint: str, *, attempt: int, owner: str) -> Receipt:
        """Start a new attempt: fresh key, ``pending``, job/resource/result
        cleared. Only for an explicit refresh or an abandoned allocation.
        Raises ``ReceiptConflict`` if another caller already restarted it."""
        ...

    def latest(self, tenant: str, operation: str, path: str) -> tuple[Receipt, ...]:
        """The ``succeeded`` receipts of ``tenant`` and ``operation`` whose
        request path is ``path``, newest (``updated_at``) first. A read."""
        ...


def request_path(receipt: Receipt) -> str | None:
    """The HTTP path of a receipt's stored request, if it has one."""
    try:
        request = json.loads(receipt.request)
    except ValueError:
        return None
    path = request.get("path") if isinstance(request, dict) else None
    return path if isinstance(path, str) else None


def _latest(
    rows: Iterable[Receipt], tenant: str, operation: str, path: str
) -> tuple[Receipt, ...]:
    found = [
        r
        for r in rows
        if r.tenant == tenant
        and r.operation == operation
        and r.state == "succeeded"
        and request_path(r) == path
    ]
    return tuple(sorted(found, key=lambda r: r.updated_at, reverse=True))


def _new_key() -> str:
    """A bare lowercase UUID. The Engine only extends its replay guarantees to
    UUID keys: it reuses one as the job id, answers a replay of a job that ran
    with 202 even once quota is spent (other keys get 402 at the door, which
    would make the kit rotate the key and pay again), and gives a replayed
    plan a deterministic id."""
    return str(uuid.uuid4())


class MemoryReceiptStore:
    """In-process receipts. The default for a standalone ``Engine``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rows: dict[str, Receipt] = {}

    def __repr__(self) -> str:
        return f"MemoryReceiptStore({len(self._rows)} receipts)"

    def claim(
        self, fingerprint: str, *, tenant: str, operation: str, request: str, owner: str
    ) -> tuple[Receipt, bool]:
        with self._lock:
            existing = self._rows.get(fingerprint)
            if existing is not None:
                return existing, False
            now = time.time()
            r = Receipt(
                fingerprint=fingerprint,
                tenant=tenant,
                operation=operation,
                idempotency_key=_new_key(),
                request=request,
                state="pending",
                attempt=1,
                owner=owner,
                created_at=now,
                updated_at=now,
            )
            self._rows[fingerprint] = r
            return r, True

    def get(self, fingerprint: str) -> Receipt | None:
        with self._lock:
            return self._rows.get(fingerprint)

    def receipts(self, operation: str | None = None) -> tuple[Receipt, ...]:
        """Every receipt (optionally of one operation), oldest first."""
        with self._lock:
            rows = sorted(self._rows.values(), key=lambda r: r.created_at)
        return tuple(r for r in rows if operation is None or r.operation == operation)

    def update(
        self,
        fingerprint: str,
        *,
        attempt: int,
        state: ReceiptState | None = None,
        job_id: str | None = None,
        resource_id: str | None = None,
        result: str | None = None,
        error: str | None = None,
        owner: str | None = None,
    ) -> Receipt:
        with self._lock:
            r = self._rows.get(fingerprint)
            if r is None or r.attempt != attempt:
                raise ReceiptConflict(fingerprint)
            r = replace(
                r,
                state=r.state if state is None else state,
                job_id=r.job_id if job_id is None else job_id,
                resource_id=r.resource_id if resource_id is None else resource_id,
                result=r.result if result is None else result,
                error=r.error if error is None else error,
                owner=r.owner if owner is None else owner,
                updated_at=time.time(),
            )
            self._rows[fingerprint] = r
            return r

    def restart(self, fingerprint: str, *, attempt: int, owner: str) -> Receipt:
        with self._lock:
            r = self._rows.get(fingerprint)
            if r is None or r.attempt != attempt:
                raise ReceiptConflict(fingerprint)
            r = replace(
                r,
                idempotency_key=_new_key(),
                state="pending",
                attempt=attempt + 1,
                owner=owner,
                job_id=None,
                resource_id=None,
                result=None,
                error=None,
                updated_at=time.time(),
            )
            self._rows[fingerprint] = r
            return r

    def latest(self, tenant: str, operation: str, path: str) -> tuple[Receipt, ...]:
        with self._lock:
            rows = list(self._rows.values())
        return _latest(rows, tenant, operation, path)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS engine_receipts_v1 (
    fingerprint TEXT PRIMARY KEY,
    tenant TEXT NOT NULL,
    operation TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    request TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN
        ('pending', 'queued', 'succeeded', 'failed', 'indeterminate')),
    attempt INTEGER NOT NULL,
    owner TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    job_id TEXT,
    resource_id TEXT,
    result TEXT,
    error TEXT
)
"""

_COLUMNS = (
    "fingerprint, tenant, operation, idempotency_key, request, state, attempt, "
    "owner, created_at, updated_at, job_id, resource_id, result, error"
)


def _as_state(value: object) -> ReceiptState:
    for s in RECEIPT_STATES:
        if value == s:
            return s
    raise ValueError(f"unknown receipt state {value!r}")


def _opt_str(value: object) -> str | None:
    return None if value is None else str(value)


def _row(row: tuple[object, ...]) -> Receipt:
    (fp, tenant, op, key, request, state, attempt, owner, c, u, job, res, out, err) = (
        row
    )
    if not isinstance(attempt, int) or not isinstance(c, float | int):
        raise ValueError("corrupt receipt row")
    if not isinstance(u, float | int):
        raise ValueError("corrupt receipt row")
    return Receipt(
        fingerprint=str(fp),
        tenant=str(tenant),
        operation=str(op),
        idempotency_key=str(key),
        request=str(request),
        state=_as_state(state),
        attempt=attempt,
        owner=str(owner),
        created_at=float(c),
        updated_at=float(u),
        job_id=_opt_str(job),
        resource_id=_opt_str(res),
        result=_opt_str(out),
        error=_opt_str(err),
    )


class SqliteReceiptStore:
    """Receipts in a SQLite file (WAL). Each call opens a connection, runs one
    short transaction and closes it, so no transaction spans a network wait."""

    def __init__(self, path: Path | str, *, busy_timeout_s: float = 10.0) -> None:
        self.path = Path(path)
        self._timeout = busy_timeout_s
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(_SCHEMA)

    def __repr__(self) -> str:
        return f"SqliteReceiptStore({self.path.name})"

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=self._timeout, isolation_level=None)
        conn.execute(f"PRAGMA busy_timeout={int(self._timeout * 1000)}")
        return conn

    def _select(self, conn: sqlite3.Connection, fingerprint: str) -> Receipt | None:
        cur = conn.execute(
            f"SELECT {_COLUMNS} FROM engine_receipts_v1 WHERE fingerprint = ?",
            (fingerprint,),
        )
        row = cur.fetchone()
        return None if row is None else _row(tuple(row))

    def claim(
        self, fingerprint: str, *, tenant: str, operation: str, request: str, owner: str
    ) -> tuple[Receipt, bool]:
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self._select(conn, fingerprint)
                if existing is not None:
                    conn.execute("COMMIT")
                    return existing, False
                now = time.time()
                r = Receipt(
                    fingerprint=fingerprint,
                    tenant=tenant,
                    operation=operation,
                    idempotency_key=_new_key(),
                    request=request,
                    state="pending",
                    attempt=1,
                    owner=owner,
                    created_at=now,
                    updated_at=now,
                )
                conn.execute(
                    f"INSERT INTO engine_receipts_v1 ({_COLUMNS}) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL)",
                    (
                        r.fingerprint,
                        r.tenant,
                        r.operation,
                        r.idempotency_key,
                        r.request,
                        r.state,
                        r.attempt,
                        r.owner,
                        r.created_at,
                        r.updated_at,
                    ),
                )
                conn.execute("COMMIT")
                return r, True
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def get(self, fingerprint: str) -> Receipt | None:
        with closing(self._connect()) as conn:
            return self._select(conn, fingerprint)

    def receipts(self, operation: str | None = None) -> tuple[Receipt, ...]:
        """Every receipt (optionally of one operation), oldest first."""
        where, args = ("WHERE operation = ?", (operation,)) if operation else ("", ())
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM engine_receipts_v1 {where} "
                "ORDER BY created_at, fingerprint",
                args,
            ).fetchall()
        return tuple(_row(tuple(r)) for r in rows)

    def latest(self, tenant: str, operation: str, path: str) -> tuple[Receipt, ...]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM engine_receipts_v1 WHERE tenant = ? AND "
                "operation = ? AND state = 'succeeded'",
                (tenant, operation),
            ).fetchall()
        return _latest((_row(tuple(r)) for r in rows), tenant, operation, path)

    def update(
        self,
        fingerprint: str,
        *,
        attempt: int,
        state: ReceiptState | None = None,
        job_id: str | None = None,
        resource_id: str | None = None,
        result: str | None = None,
        error: str | None = None,
        owner: str | None = None,
    ) -> Receipt:
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    "UPDATE engine_receipts_v1 SET "
                    "state = COALESCE(?, state), job_id = COALESCE(?, job_id), "
                    "resource_id = COALESCE(?, resource_id), "
                    "result = COALESCE(?, result), error = COALESCE(?, error), "
                    "owner = COALESCE(?, owner), updated_at = ? "
                    "WHERE fingerprint = ? AND attempt = ?",
                    (
                        state,
                        job_id,
                        resource_id,
                        result,
                        error,
                        owner,
                        time.time(),
                        fingerprint,
                        attempt,
                    ),
                )
                if cur.rowcount != 1:
                    raise ReceiptConflict(fingerprint)
                r = self._select(conn, fingerprint)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        if r is None:  # pragma: no cover - the row was just updated
            raise ReceiptConflict(fingerprint)
        return r

    def restart(self, fingerprint: str, *, attempt: int, owner: str) -> Receipt:
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    "UPDATE engine_receipts_v1 SET idempotency_key = ?, "
                    "state = 'pending', attempt = attempt + 1, owner = ?, "
                    "job_id = NULL, resource_id = NULL, result = NULL, error = NULL, "
                    "updated_at = ? WHERE fingerprint = ? AND attempt = ?",
                    (_new_key(), owner, time.time(), fingerprint, attempt),
                )
                if cur.rowcount != 1:
                    raise ReceiptConflict(fingerprint)
                r = self._select(conn, fingerprint)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        if r is None:  # pragma: no cover - the row was just updated
            raise ReceiptConflict(fingerprint)
        return r


class ReuseOnlyReceiptStore:
    """Receipts that refuse new work: recorded jobs and uploads are reused, and
    anything that would send a new metered job or upload raises ``would_spend``
    BEFORE any request. A claimed-but-unsent (``pending``) receipt is refused
    too, since replaying it may spend."""

    def __init__(self, inner: ReceiptStore) -> None:
        self._inner = inner

    def __repr__(self) -> str:
        return f"ReuseOnlyReceiptStore({self._inner!r})"

    @staticmethod
    def _refuse(operation: str) -> CamKitError:
        cost = (
            "METERED" if operation in ("analyze", "plan", "toolpaths") else "an upload"
        )
        return CamKitError(
            "would_spend",
            f"No recorded {operation} matches the current inputs; running it is "
            f"{cost}. This session is reuse-only: plan first with an explicit, "
            "announced spend.",
        )

    def claim(
        self, fingerprint: str, *, tenant: str, operation: str, request: str, owner: str
    ) -> tuple[Receipt, bool]:
        found = self._inner.get(fingerprint)
        if found is None or found.state == "pending":
            raise self._refuse(operation)
        return self._inner.claim(
            fingerprint,
            tenant=tenant,
            operation=operation,
            request=request,
            owner=owner,
        )

    def get(self, fingerprint: str) -> Receipt | None:
        return self._inner.get(fingerprint)

    def update(
        self,
        fingerprint: str,
        *,
        attempt: int,
        state: ReceiptState | None = None,
        job_id: str | None = None,
        resource_id: str | None = None,
        result: str | None = None,
        error: str | None = None,
        owner: str | None = None,
    ) -> Receipt:
        return self._inner.update(
            fingerprint,
            attempt=attempt,
            state=state,
            job_id=job_id,
            resource_id=resource_id,
            result=result,
            error=error,
            owner=owner,
        )

    def restart(self, fingerprint: str, *, attempt: int, owner: str) -> Receipt:
        found = self._inner.get(fingerprint)
        raise self._refuse("work" if found is None else found.operation)

    def latest(self, tenant: str, operation: str, path: str) -> tuple[Receipt, ...]:
        return self._inner.latest(tenant, operation, path)  # a read spends nothing
