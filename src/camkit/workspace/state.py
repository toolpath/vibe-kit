"""Workspace state: one SQLite file and a content-addressed artifact directory.

``<ws>/.camkit/state.sqlite3`` (WAL) holds the workspace identity, captures,
shop provenance, bindings, mutations, claims, tool-library snapshots,
computed maps and the ``kit_python`` call ledger. Engine receipts live in the same file through :class:`camkit.engine.SqliteReceiptStore`. Every method opens
a connection, runs one short transaction and closes it, so no transaction is
ever held across a network or Fusion wait.

The schema version is kept in ``meta`` and migrated forward in one
transaction. A file written by a newer kit raises ``WorkspaceError`` with code
``schema_too_new`` before anything is written.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import sqlite3
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from camkit._json import JSONValue, canonical_json, loads, sha256_hex
from camkit.engine import SqliteReceiptStore
from camkit.errors import CamKitError, WorkspaceError
from camkit.geometry import RigidTransform
from camkit.ids import DataFileId, WorkspaceId

if TYPE_CHECKING:
    from camkit.fusion.pyexec import PythonCall, PythonResult

STATE_DIR = ".camkit"
STATE_FILE = "state.sqlite3"
ARTIFACTS_DIR = "artifacts"
WRITE_LOCK_FILE = "write.lock"
BUSY_TIMEOUT_S = 10.0

type MutationState = Literal[
    "pending", "applied", "blocked", "failed", "indeterminate", "released"
]
type ClaimState = Literal["claimed", "done", "abandoned"]

MUTATION_STATES: tuple[MutationState, ...] = (
    "pending",
    "applied",
    "blocked",
    "failed",
    "indeterminate",
    "released",
)
"""``released``: the native object is verifiably gone and the record was
explicitly released, so a new apply may create it again."""
CLAIM_STATES: tuple[ClaimState, ...] = ("claimed", "done", "abandoned")

# --------------------------------------------------------------------------
# Schema and migrations

_V1 = (
    """
    CREATE TABLE workspace (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        workspace_id TEXT NOT NULL UNIQUE,
        host TEXT NOT NULL,
        data_file_id TEXT NOT NULL,
        first_document_name TEXT NOT NULL,
        created_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE captures (
        capture_id INTEGER PRIMARY KEY,
        host TEXT NOT NULL,
        document_id TEXT NOT NULL,
        document_version TEXT NOT NULL,
        occurrence_path TEXT NOT NULL,
        body_name TEXT NOT NULL,
        body_revision TEXT NOT NULL,
        placement TEXT NOT NULL,
        export_settings TEXT NOT NULL,
        step_sha256 TEXT NOT NULL,
        artifact TEXT NOT NULL,
        document_modified INTEGER NOT NULL,
        created_at REAL NOT NULL,
        UNIQUE (host, document_id, document_version, occurrence_path, body_name,
                body_revision, placement, export_settings)
    )
    """,
    """
    CREATE TABLE shop_provenance (
        field TEXT PRIMARY KEY,
        capture_id INTEGER REFERENCES captures (capture_id),
        occurrence_path TEXT NOT NULL,
        body_revision TEXT NOT NULL,
        placement TEXT NOT NULL,
        coordinates TEXT NOT NULL,
        recorded_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE bindings (
        binding_id INTEGER PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        capture_id INTEGER NOT NULL REFERENCES captures (capture_id),
        report_id TEXT NOT NULL,
        plan_id TEXT NOT NULL,
        action_id TEXT NOT NULL,
        document_id TEXT NOT NULL,
        occurrence_path TEXT NOT NULL,
        library_sha256 TEXT NOT NULL,
        mapping_version INTEGER NOT NULL,
        evidence TEXT NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        UNIQUE (workspace_id, capture_id, report_id, plan_id, action_id,
                library_sha256, mapping_version)
    )
    """,
    """
    CREATE TABLE mutations (
        mutation_row INTEGER PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        capture_target TEXT NOT NULL,
        plan_id TEXT NOT NULL,
        setup_idx INTEGER NOT NULL,
        action_id TEXT NOT NULL,
        mutation_id TEXT NOT NULL UNIQUE,
        capture_id INTEGER REFERENCES captures (capture_id),
        proposal_sha256 TEXT NOT NULL,
        snapshot TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN
            ('pending', 'applied', 'blocked', 'failed', 'indeterminate')),
        native_ids TEXT NOT NULL,
        verified TEXT,
        owner TEXT NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        UNIQUE (workspace_id, capture_target, plan_id, setup_idx, action_id)
    )
    """,
    """
    CREATE TABLE claims (
        name TEXT PRIMARY KEY,
        owner TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('claimed', 'done', 'abandoned')),
        detail TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
)

_V2 = (
    # The exact tool-library bytes a plan's crib was uploaded from, by the
    # Engine's library id. Apply binds plan tools to entries of this snapshot.
    """
    CREATE TABLE library_snapshots (
        tool_library_id TEXT PRIMARY KEY,
        digest TEXT NOT NULL,
        artifact TEXT NOT NULL,
        recorded_at REAL NOT NULL
    )
    """,
    # The saved process settings of an exemplar operation, one per profile.
    """
    CREATE TABLE exemplar_profiles (
        profile TEXT PRIMARY KEY,
        document_id TEXT NOT NULL,
        operation_id INTEGER NOT NULL,
        strategy TEXT NOT NULL,
        settings TEXT NOT NULL,
        digest TEXT NOT NULL,
        captured_at REAL NOT NULL
    )
    """,
)

_MUTATION_COLUMNS_V1 = (
    "mutation_row, workspace_id, capture_target, plan_id, setup_idx, action_id, "
    "mutation_id, capture_id, proposal_sha256, snapshot, state, native_ids, "
    "verified, owner, created_at, updated_at"
)
_V3 = (
    # Provenance: the newest document version a reused capture was seen in.
    "ALTER TABLE captures ADD COLUMN seen_version TEXT",
    # Mutations gain a generation (bumped by an explicit release) and the
    # 'released' state; the logical identity stays unique.
    """
    CREATE TABLE mutations_v3 (
        mutation_row INTEGER PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        capture_target TEXT NOT NULL,
        plan_id TEXT NOT NULL,
        setup_idx INTEGER NOT NULL,
        action_id TEXT NOT NULL,
        mutation_id TEXT NOT NULL UNIQUE,
        capture_id INTEGER REFERENCES captures (capture_id),
        proposal_sha256 TEXT NOT NULL,
        snapshot TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('pending', 'applied', 'blocked',
            'failed', 'indeterminate', 'released')),
        native_ids TEXT NOT NULL,
        verified TEXT,
        owner TEXT NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        generation INTEGER NOT NULL DEFAULT 0,
        UNIQUE (workspace_id, capture_target, plan_id, setup_idx, action_id)
    )
    """,
    f"INSERT INTO mutations_v3 ({_MUTATION_COLUMNS_V1}) "
    f"SELECT {_MUTATION_COLUMNS_V1} FROM mutations",
    "DROP TABLE mutations",
    "ALTER TABLE mutations_v3 RENAME TO mutations",
    # Every released generation, kept as history.
    """
    CREATE TABLE mutation_history (
        history_row INTEGER PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        capture_target TEXT NOT NULL,
        plan_id TEXT NOT NULL,
        setup_idx INTEGER NOT NULL,
        action_id TEXT NOT NULL,
        generation INTEGER NOT NULL,
        mutation_id TEXT NOT NULL,
        state TEXT NOT NULL,
        native_ids TEXT NOT NULL,
        verified TEXT,
        reason TEXT NOT NULL,
        released_at REAL NOT NULL
    )
    """,
)

type Migration = Callable[[sqlite3.Connection], None]


def _script(statements: tuple[str, ...]) -> Migration:
    def run(conn: sqlite3.Connection) -> None:
        for sql in statements:
            conn.execute(sql)

    return run


_V4 = (
    # The shop.toml value a pinned source scope was recorded for (an automatic
    # pin); NULL for an explicit pin_shop_source.
    "ALTER TABLE shop_provenance ADD COLUMN value_sha256 TEXT",
)

_V5 = (
    # Computed Toolpath <-> Fusion maps (camkit.maps), by kind and the digest
    # of the keys they were computed from: ``region_faces`` (the expensive
    # mesh probe), ``part_maps`` (every map of one plan) and ``mesh`` (the
    # analysis mesh digest of a report, so it is reused without a request).
    """
    CREATE TABLE maps (
        kind TEXT NOT NULL,
        keys_sha256 TEXT NOT NULL,
        keys TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_at REAL NOT NULL,
        PRIMARY KEY (kind, keys_sha256)
    )
    """,
)

_MUTATION_COLUMNS_V3 = (
    "mutation_row, workspace_id, capture_target, plan_id, setup_idx, "
    "mutation_id, capture_id, proposal_sha256, snapshot, state, native_ids, "
    "verified, owner, created_at, updated_at, generation"
)
_V6 = (
    # A native operation's logical identity becomes its export pass key
    # (``pass_key``: kind, ordinal, tool, feature tags, operation number):
    # the Engine re-mints a plan's action ids when its toolpaths are
    # calculated, so an action id cannot key an owned operation. The plan's
    # current action id is kept as a mutable attribute (``action_id``).
    # Earlier rows were keyed by action id; they keep it as ``action:<id>``,
    # which no export pass key equals (the setup row's key stays '').
    """
    CREATE TABLE mutations_v6 (
        mutation_row INTEGER PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        capture_target TEXT NOT NULL,
        plan_id TEXT NOT NULL,
        setup_idx INTEGER NOT NULL,
        pass_key TEXT NOT NULL,
        action_id TEXT NOT NULL DEFAULT '',
        mutation_id TEXT NOT NULL UNIQUE,
        capture_id INTEGER REFERENCES captures (capture_id),
        proposal_sha256 TEXT NOT NULL,
        snapshot TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('pending', 'applied', 'blocked',
            'failed', 'indeterminate', 'released')),
        native_ids TEXT NOT NULL,
        verified TEXT,
        owner TEXT NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        generation INTEGER NOT NULL DEFAULT 0,
        UNIQUE (workspace_id, capture_target, plan_id, setup_idx, pass_key)
    )
    """,
    f"INSERT INTO mutations_v6 ({_MUTATION_COLUMNS_V3}, pass_key, action_id) "
    f"SELECT {_MUTATION_COLUMNS_V3}, CASE WHEN action_id = '' THEN '' "
    "ELSE 'action:' || action_id END, action_id FROM mutations",
    "DROP TABLE mutations",
    "ALTER TABLE mutations_v6 RENAME TO mutations",
    "ALTER TABLE mutation_history RENAME COLUMN action_id TO pass_key",
    "ALTER TABLE mutation_history ADD COLUMN action_id TEXT NOT NULL DEFAULT ''",
    "UPDATE mutation_history SET action_id = pass_key, "
    "pass_key = 'action:' || pass_key WHERE pass_key != ''",
)

_V7 = (
    # The kit_python ledger (``Workspace.fusion_python``): each call is written
    # as 'sent' before it goes to Fusion and finished with its outcome, so a
    # call lost to a crash stays visible as indeterminate.
    """
    CREATE TABLE python_calls (
        call_id INTEGER PRIMARY KEY,
        sha256 TEXT NOT NULL,
        code TEXT NOT NULL,
        mode TEXT NOT NULL CHECK (mode IN ('read', 'write')),
        args TEXT NOT NULL,
        document TEXT,
        document_name TEXT,
        data_file_id TEXT,
        instance TEXT NOT NULL,
        timeout_s REAL NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('sent', 'done', 'indeterminate')),
        outcome TEXT NOT NULL,
        error_code TEXT,
        error_message TEXT,
        receipt TEXT,
        duration_ms REAL,
        sent_at REAL NOT NULL,
        finished_at REAL
    )
    """,
    "CREATE INDEX python_calls_sha256 ON python_calls (sha256)",
)

MIGRATIONS: tuple[Migration, ...] = (
    _script(_V1),
    _script(_V2),
    _script(_V3),
    _script(_V4),
    _script(_V5),
    _script(_V6),
    _script(_V7),
)
"""``MIGRATIONS[n]`` takes schema version ``n`` to ``n + 1``."""


def schema_version() -> int:
    """The schema version this kit writes."""
    return len(MIGRATIONS)


def _read_version(conn: sqlite3.Connection) -> int:
    has_meta = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
    ).fetchone()
    if has_meta is None:
        return 0
    row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    if row is None:
        return 0
    try:
        return int(row[0])
    except (TypeError, ValueError) as e:
        raise WorkspaceError(
            "schema_unreadable", f"Unreadable schema version {row[0]!r}"
        ) from e


def _too_new(path: Path, found: int) -> WorkspaceError:
    return WorkspaceError(
        "schema_too_new",
        f"{path} was written by a newer CAM Kit (schema {found}; this kit reads "
        f"up to {schema_version()}). Upgrade the kit; nothing was changed.",
        details={"found": found, "supported": schema_version()},
    )


# --------------------------------------------------------------------------
# Records


@dataclass(frozen=True, slots=True)
class WorkspaceIdentity:
    workspace_id: WorkspaceId
    host: str
    data_file_id: DataFileId
    first_document_name: str
    created_at: float


@dataclass(frozen=True, slots=True)
class CaptureRow:
    """One archived capture. ``placement`` maps part space to world space (mm)."""

    capture_id: int
    host: str
    document_id: DataFileId
    document_version: str
    occurrence_path: str
    body_name: str
    body_revision: str
    placement: RigidTransform
    export_settings: str
    step_sha256: str
    artifact: Path
    document_modified: bool
    created_at: float
    seen_version: str | None = None
    """The newest document version this capture was reused in (provenance)."""


@dataclass(frozen=True, slots=True)
class ShopProvenance:
    """What a measured shop input refers to.

    ``coordinates`` names the space the stored values are in (``part`` or
    ``world``).
    """

    field: str
    capture_id: int | None
    occurrence_path: str
    body_revision: str
    placement: RigidTransform
    coordinates: str
    recorded_at: float
    value_sha256: str | None = None
    """The ``shop.toml`` value an automatic pin was recorded for."""


@dataclass(frozen=True, slots=True)
class BindingRow:
    binding_id: int
    workspace_id: WorkspaceId
    capture_id: int
    report_id: str
    plan_id: str
    action_id: str
    document_id: DataFileId
    occurrence_path: str
    library_sha256: str
    mapping_version: int
    evidence: JSONValue
    created_at: float
    updated_at: float


@dataclass(frozen=True, slots=True)
class MutationKey:
    """The durable logical identity of one native edit.

    ``pass_key`` names the export pass operation (``camkit.workspace.passes``:
    kind, ordinal among passes of that kind, tool, feature tags, operation
    number); it is empty for the setup record itself. It never holds a plan
    action id, which the Engine re-mints (the row keeps that as
    :attr:`MutationRow.action_id`).
    """

    workspace_id: WorkspaceId
    capture_target: str
    plan_id: str
    setup_idx: int
    pass_key: str = ""

    @property
    def is_setup(self) -> bool:
        return not self.pass_key

    def digest(self) -> str:
        return sha256_hex(
            canonical_json(
                [
                    self.workspace_id,
                    self.capture_target,
                    self.plan_id,
                    self.setup_idx,
                    self.pass_key,
                ]
            )
        )


@dataclass(frozen=True, slots=True)
class MutationRow:
    key: MutationKey
    mutation_id: str
    capture_id: int | None
    proposal_sha256: str
    snapshot: JSONValue
    state: MutationState
    native_ids: tuple[int, ...]
    verified: JSONValue
    owner: str
    created_at: float
    updated_at: float
    generation: int = 0
    action_id: str = ""
    """The plan action the edit realizes, as last matched (mutable: the Engine
    re-mints action ids; see :meth:`WorkspaceState.set_mutation_action`)."""


@dataclass(frozen=True, slots=True)
class LibrarySnapshotRow:
    """Where the uploaded bytes of an Engine tool library are archived."""

    tool_library_id: str
    digest: str
    artifact: Path
    recorded_at: float


@dataclass(frozen=True, slots=True)
class Claim:
    name: str
    owner: str
    state: ClaimState
    detail: str | None
    created_at: float
    updated_at: float


type PythonCallState = Literal["sent", "done", "indeterminate"]
PYTHON_LOST_AFTER_S = 60.0
"""A call still 'sent' this long past its timeout_s lost its reply: listed
as indeterminate."""


@dataclass(frozen=True, slots=True)
class PythonCallRow:
    """One ``kit_python`` call in the workspace ledger."""

    call_id: int
    sha256: str
    code: str
    mode: str
    args: JSONValue
    document: str | None
    document_name: str | None
    data_file_id: str | None
    instance: str
    timeout_s: float
    state: PythonCallState
    outcome: str
    error_code: str | None
    error_message: str | None
    receipt: JSONValue
    duration_ms: float | None
    sent_at: float
    finished_at: float | None

    def status(self, now: float | None = None) -> PythonCallState:
        """``indeterminate`` also for a call whose reply never came back."""
        moment = time.time() if now is None else now
        lost = moment > self.sent_at + self.timeout_s + PYTHON_LOST_AFTER_S
        return "indeterminate" if self.state == "sent" and lost else self.state

    @property
    def changed(self) -> bool | None:
        """Whether its receipt shows a change (None without a receipt)."""
        if not isinstance(self.receipt, dict):
            return None
        diff = self.receipt.get("diff")
        return isinstance(diff, dict) and diff.get("changed") is True

    def line(self) -> str:
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.sent_at))
        change = {True: " changed", False: "", None: ""}[self.changed]
        error = f" {self.error_code}" if self.error_code else ""
        return (
            f"#{self.call_id} {when} {self.mode} {self.sha256[:12]} "
            f"{self.status()} {self.outcome}{error}{change}"
        )


class WorkspacePythonLedger:
    """``camkit.fusion.PythonLedger`` over a workspace's ``python_calls``."""

    def __init__(
        self,
        state: WorkspaceState,
        *,
        document_name: str | None,
        data_file_id: str | None,
    ) -> None:
        self._state = state
        self._name = document_name
        self._data_file = data_file_id

    def python_sent(self, call: PythonCall) -> int:
        return self._state.add_python_call(
            call, document_name=self._name, data_file_id=self._data_file
        )

    def python_finished(
        self,
        row: int,
        *,
        outcome: str,
        result: PythonResult | None = None,
        error: CamKitError | None = None,
    ) -> None:
        self._state.finish_python_call(row, outcome=outcome, result=result, error=error)


class MutationConflict(WorkspaceError):
    """A compare-and-set update on a mutation lost to another writer."""

    def __init__(self, mutation_id: str) -> None:
        super().__init__(
            "mutation_conflict",
            f"Mutation {mutation_id} was changed by another process",
        )


# --------------------------------------------------------------------------
# Helpers


def placement_text(t: RigidTransform) -> str:
    """Canonical text of a placement (row-major 4x4, mm), rounded to 1e-9."""
    return canonical_json([round(v, 9) + 0.0 for v in t.to_matrix4()]).decode()


def _placement(text: object) -> RigidTransform:
    values = loads(str(text))
    if not isinstance(values, list):
        raise WorkspaceError("state_corrupt", "A stored placement is not an array")
    return RigidTransform.from_matrix4(
        [float(v) for v in values if isinstance(v, int | float)]
    )


def _key_args(key: MutationKey) -> tuple[str, str, str, int, str]:
    return (
        key.workspace_id,
        key.capture_target,
        key.plan_id,
        key.setup_idx,
        key.pass_key,
    )


def _json_text(value: object) -> str:
    return canonical_json(value).decode()


def _json(value: object) -> JSONValue:
    return None if value is None else loads(str(value))


def _float(value: object) -> float:
    if not isinstance(value, int | float):
        raise WorkspaceError("state_corrupt", "A stored timestamp is not a number")
    return float(value)


def _int(value: object) -> int:
    if not isinstance(value, int):
        raise WorkspaceError("state_corrupt", "A stored integer is not an integer")
    return value


def _opt_int(value: object) -> int | None:
    return None if value is None else _int(value)


def _mutation_state(value: object) -> MutationState:
    for s in MUTATION_STATES:
        if value == s:
            return s
    raise WorkspaceError("state_corrupt", f"Unknown mutation state {value!r}")


def _claim_state(value: object) -> ClaimState:
    for s in CLAIM_STATES:
        if value == s:
            return s
    raise WorkspaceError("state_corrupt", f"Unknown claim state {value!r}")


def write_atomic(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` through a fsynced temporary file and rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


if sys.platform == "win32":
    import msvcrt

    def _try_lock(fd: int) -> bool:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class Artifacts:
    """Content-addressed files: ``<ws>/artifacts/<sha256><suffix>``.

    A file is written once, atomically, and never changed afterwards.
    """

    def __init__(self, root: Path) -> None:
        self.root = root

    def __repr__(self) -> str:
        return f"Artifacts({self.root})"

    def path_for(self, digest: str, suffix: str = "") -> Path:
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise WorkspaceError("invalid_digest", f"Not a SHA-256 digest: {digest!r}")
        return self.root / f"{digest}{suffix}"

    def put(self, data: bytes, suffix: str = "") -> Path:
        """Store ``data`` and return its path (existing identical content is kept)."""
        path = self.path_for(sha256_hex(data), suffix)
        if not path.exists():
            write_atomic(path, data)
        return path

    def adopt(self, source: Path, suffix: str = "") -> tuple[Path, str]:
        """Move a file written in this directory into its content address."""
        digest = file_sha256(source)
        path = self.path_for(digest, suffix)
        if path.exists():
            source.unlink()
        else:
            os.replace(source, path)
        return path, digest

    def scratch(self, suffix: str) -> Path:
        """A fresh, absent path in the artifacts directory for a host export."""
        self.root.mkdir(parents=True, exist_ok=True)
        return self.root / f".incoming-{uuid.uuid4().hex}{suffix}"


# --------------------------------------------------------------------------
# The store


class WorkspaceState:
    """The workspace database. Construct with :meth:`open`."""

    def __init__(self, path: Path, *, busy_timeout_s: float = BUSY_TIMEOUT_S) -> None:
        self.path = path
        self._timeout = busy_timeout_s

    def __repr__(self) -> str:
        return f"WorkspaceState({self.path})"

    @classmethod
    def open(
        cls, workspace_dir: Path, *, busy_timeout_s: float = BUSY_TIMEOUT_S
    ) -> WorkspaceState:
        """Open (creating or migrating) ``<workspace_dir>/.camkit/state.sqlite3``."""
        path = workspace_dir / STATE_DIR / STATE_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        state = cls(path, busy_timeout_s=busy_timeout_s)
        state.migrate()
        return state

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=self._timeout, isolation_level=None)
        conn.execute(f"PRAGMA busy_timeout={int(self._timeout * 1000)}")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextlib.contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """One short ``BEGIN IMMEDIATE`` transaction on a fresh connection."""
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

    def _wal(self, conn: sqlite3.Connection) -> None:
        """Switch to WAL. SQLite reports a busy peer here without waiting for
        the busy timeout, so retry until it."""
        deadline = time.monotonic() + self._timeout
        while conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError as e:
                if "locked" not in str(e) or time.monotonic() > deadline:
                    raise WorkspaceError(
                        "workspace_locked",
                        f"{self.path} stayed locked by another process",
                    ) from e
                time.sleep(0.02)

    def migrate(self) -> int:
        """Bring the schema to :func:`schema_version`; returns the version found.

        The version is read before anything is written, so a newer file is
        left untouched.
        """
        with closing(self._connect()) as conn:
            found = _read_version(conn)
            if found > schema_version():
                raise _too_new(self.path, found)
            self._wal(conn)
        if found == schema_version():
            return found
        with self._write() as conn:
            current = _read_version(conn)
            if current > schema_version():
                raise _too_new(self.path, current)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)"
            )
            for step in MIGRATIONS[current:]:
                step(conn)
            conn.execute(
                "INSERT INTO meta (key, value) VALUES ('schema_version', ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (str(schema_version()),),
            )
        return found

    def version(self) -> int:
        with closing(self._connect()) as conn:
            return _read_version(conn)

    @contextlib.contextmanager
    def write_lock(self, *, timeout_s: float | None = None) -> Iterator[None]:
        """Serialize native writes (apply, reconcile) of this workspace across
        processes with an OS file lock on ``.camkit/write.lock``.

        A ``pending`` mutation found while holding it was left by a run that
        no longer runs (the OS drops the lock of a dead process), so it can be
        resolved from native evidence without racing a live writer. Waits up
        to ``timeout_s`` (default: the busy timeout), then raises
        ``workspace_locked``. It is a file lock, not a SQLite transaction, so
        holding it across Fusion calls blocks no database reader or writer.
        """
        wait = self._timeout if timeout_s is None else timeout_s
        path = self.path.parent / WRITE_LOCK_FILE
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            deadline = time.monotonic() + wait
            while not _try_lock(fd):
                if time.monotonic() >= deadline:
                    raise WorkspaceError(
                        "workspace_locked",
                        "Another process is writing to Fusion from this workspace; "
                        "nothing was written. Retry when it finishes.",
                    )
                time.sleep(0.02)
            try:
                yield
            finally:
                _unlock(fd)
        finally:
            os.close(fd)

    def receipts(self) -> SqliteReceiptStore:
        """Engine receipts in this same file."""
        return SqliteReceiptStore(self.path, busy_timeout_s=self._timeout)

    # ------------------------------------------------------------- identity

    def initialize(
        self, *, data_file_id: DataFileId, document_name: str, host: str = "fusion"
    ) -> tuple[WorkspaceIdentity, bool]:
        """Record the workspace identity once. Returns it and whether this call
        created it. Raises ``identity_mismatch`` for another document."""
        with self._write() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO workspace (singleton, workspace_id, host, "
                "data_file_id, first_document_name, created_at) "
                "VALUES (1, ?, ?, ?, ?, ?)",
                (str(uuid.uuid4()), host, data_file_id, document_name, time.time()),
            )
            created = cur.rowcount == 1
            identity = self._identity(conn)
        if identity is None:  # pragma: no cover - the row was just inserted
            raise WorkspaceError("state_corrupt", "The workspace identity is missing")
        if identity.data_file_id != data_file_id or identity.host != host:
            raise WorkspaceError(
                "identity_mismatch",
                f"Workspace {self.path.parent.parent} belongs to another document "
                f"({identity.host} {identity.data_file_id}), not {host} "
                f"{data_file_id}.",
                details={"workspace_id": identity.workspace_id},
            )
        return identity, created

    def identity(self) -> WorkspaceIdentity | None:
        with closing(self._connect()) as conn:
            return self._identity(conn)

    @staticmethod
    def _identity(conn: sqlite3.Connection) -> WorkspaceIdentity | None:
        row = conn.execute(
            "SELECT workspace_id, host, data_file_id, first_document_name, created_at "
            "FROM workspace WHERE singleton = 1"
        ).fetchone()
        if row is None:
            return None
        return WorkspaceIdentity(
            WorkspaceId(str(row[0])),
            str(row[1]),
            DataFileId(str(row[2])),
            str(row[3]),
            _float(row[4]),
        )

    # ------------------------------------------------------------- captures

    _CAPTURE_COLUMNS = (
        "capture_id, host, document_id, document_version, occurrence_path, "
        "body_name, body_revision, placement, export_settings, step_sha256, "
        "artifact, document_modified, created_at, seen_version"
    )

    def _capture(self, row: tuple[object, ...]) -> CaptureRow:
        return CaptureRow(
            capture_id=_int(row[0]),
            host=str(row[1]),
            document_id=DataFileId(str(row[2])),
            document_version=str(row[3]),
            occurrence_path=str(row[4]),
            body_name=str(row[5]),
            body_revision=str(row[6]),
            placement=_placement(row[7]),
            export_settings=str(row[8]),
            step_sha256=str(row[9]),
            artifact=self.path.parent.parent / str(row[10]),
            document_modified=bool(row[11]),
            created_at=_float(row[12]),
            seen_version=None if row[13] is None else str(row[13]),
        )

    def find_captures(
        self,
        *,
        host: str,
        document_id: DataFileId,
        occurrence_path: str,
        body_name: str,
        body_revision: str,
        placement: RigidTransform | None,
        export_settings: str,
    ) -> tuple[CaptureRow, ...]:
        """Captures of the same body state, newest first.

        The document version is provenance, not part of the reuse key: a Save
        that leaves the body revision and placement unchanged keeps them.
        Placements compare as rounded to 1e-9 mm (:func:`placement_text`);
        ``placement=None`` matches any placement.
        """
        where = (
            "host = ? AND document_id = ? AND occurrence_path = ? AND body_name = ? "
            "AND body_revision = ? AND export_settings = ?"
        )
        args = [
            host,
            document_id,
            occurrence_path,
            body_name,
            body_revision,
            export_settings,
        ]
        if placement is not None:
            where += " AND placement = ?"
            args.append(placement_text(placement))
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT {self._CAPTURE_COLUMNS} FROM captures WHERE {where} "
                "ORDER BY capture_id DESC",
                args,
            ).fetchall()
        return tuple(self._capture(tuple(r)) for r in rows)

    def note_capture_version(self, capture_id: int, version: str) -> CaptureRow:
        """Record that a capture was reused in document ``version``."""
        with self._write() as conn:
            conn.execute(
                "UPDATE captures SET seen_version = ? WHERE capture_id = ?",
                (version, capture_id),
            )
            row = conn.execute(
                f"SELECT {self._CAPTURE_COLUMNS} FROM captures WHERE capture_id = ?",
                (capture_id,),
            ).fetchone()
        if row is None:
            raise KeyError(capture_id)
        return self._capture(tuple(row))

    def add_capture(
        self,
        *,
        host: str,
        document_id: DataFileId,
        document_version: str,
        occurrence_path: str,
        body_name: str,
        body_revision: str,
        placement: RigidTransform,
        export_settings: str,
        step_sha256: str,
        artifact: Path,
        document_modified: bool,
    ) -> tuple[CaptureRow, bool]:
        """Insert a capture, or return the existing one with the same identity."""
        relative = artifact.relative_to(self.path.parent.parent).as_posix()
        key = (
            host,
            document_id,
            document_version,
            occurrence_path,
            body_name,
            body_revision,
            placement_text(placement),
            export_settings,
        )
        with self._write() as conn:
            cur = conn.execute(
                f"INSERT OR IGNORE INTO captures ({self._CAPTURE_COLUMNS}) "
                "VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                (*key, step_sha256, relative, int(document_modified), time.time()),
            )
            created = cur.rowcount == 1
            row = conn.execute(
                f"SELECT {self._CAPTURE_COLUMNS} FROM captures WHERE host = ? AND "
                "document_id = ? AND document_version = ? AND occurrence_path = ? "
                "AND body_name = ? AND body_revision = ? AND placement = ? "
                "AND export_settings = ?",
                key,
            ).fetchone()
        return self._capture(tuple(row)), created

    def repair_capture(
        self, capture_id: int, *, step_sha256: str, artifact: Path
    ) -> CaptureRow:
        """Point a capture whose archived file is gone or damaged at a new export."""
        relative = artifact.relative_to(self.path.parent.parent).as_posix()
        with self._write() as conn:
            conn.execute(
                "UPDATE captures SET step_sha256 = ?, artifact = ? WHERE capture_id = ?",
                (step_sha256, relative, capture_id),
            )
            row = conn.execute(
                f"SELECT {self._CAPTURE_COLUMNS} FROM captures WHERE capture_id = ?",
                (capture_id,),
            ).fetchone()
        if row is None:
            raise KeyError(capture_id)
        return self._capture(tuple(row))

    def capture(self, capture_id: int) -> CaptureRow:
        with closing(self._connect()) as conn:
            row = conn.execute(
                f"SELECT {self._CAPTURE_COLUMNS} FROM captures WHERE capture_id = ?",
                (capture_id,),
            ).fetchone()
        if row is None:
            raise KeyError(capture_id)
        return self._capture(tuple(row))

    # ------------------------------------------------------ shop provenance

    def record_shop_provenance(
        self,
        field: str,
        *,
        occurrence_path: str,
        body_revision: str,
        placement: RigidTransform,
        coordinates: str,
        capture_id: int | None = None,
        value_sha256: str | None = None,
    ) -> ShopProvenance:
        """Record (replacing) what the measured shop input ``field`` refers to."""
        now = time.time()
        with self._write() as conn:
            conn.execute(
                "INSERT INTO shop_provenance (field, capture_id, occurrence_path, "
                "body_revision, placement, coordinates, recorded_at, value_sha256) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (field) DO UPDATE SET "
                "capture_id = excluded.capture_id, "
                "occurrence_path = excluded.occurrence_path, "
                "body_revision = excluded.body_revision, "
                "placement = excluded.placement, coordinates = excluded.coordinates, "
                "recorded_at = excluded.recorded_at, "
                "value_sha256 = excluded.value_sha256",
                (
                    field,
                    capture_id,
                    occurrence_path,
                    body_revision,
                    placement_text(placement),
                    coordinates,
                    now,
                    value_sha256,
                ),
            )
        return ShopProvenance(
            field,
            capture_id,
            occurrence_path,
            body_revision,
            placement,
            coordinates,
            now,
            value_sha256,
        )

    def shop_provenance(self) -> Mapping[str, ShopProvenance]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT field, capture_id, occurrence_path, body_revision, placement, "
                "coordinates, recorded_at, value_sha256 FROM shop_provenance "
                "ORDER BY field"
            ).fetchall()
        return {
            str(r[0]): ShopProvenance(
                str(r[0]),
                _opt_int(r[1]),
                str(r[2]),
                str(r[3]),
                _placement(r[4]),
                str(r[5]),
                _float(r[6]),
                None if r[7] is None else str(r[7]),
            )
            for r in rows
        }

    # ------------------------------------------------------------- bindings

    _BINDING_COLUMNS = (
        "binding_id, workspace_id, capture_id, report_id, plan_id, action_id, "
        "document_id, occurrence_path, library_sha256, mapping_version, evidence, "
        "created_at, updated_at"
    )

    @staticmethod
    def _binding(row: tuple[object, ...]) -> BindingRow:
        return BindingRow(
            binding_id=_int(row[0]),
            workspace_id=WorkspaceId(str(row[1])),
            capture_id=_int(row[2]),
            report_id=str(row[3]),
            plan_id=str(row[4]),
            action_id=str(row[5]),
            document_id=DataFileId(str(row[6])),
            occurrence_path=str(row[7]),
            library_sha256=str(row[8]),
            mapping_version=_int(row[9]),
            evidence=_json(row[10]),
            created_at=_float(row[11]),
            updated_at=_float(row[12]),
        )

    def put_binding(
        self,
        *,
        workspace_id: WorkspaceId,
        capture_id: int,
        report_id: str,
        plan_id: str,
        action_id: str,
        document_id: DataFileId,
        occurrence_path: str,
        library_sha256: str,
        mapping_version: int,
        evidence: object,
    ) -> BindingRow:
        """Insert a binding or replace the evidence of the same binding."""
        now = time.time()
        key = (
            workspace_id,
            capture_id,
            report_id,
            plan_id,
            action_id,
            library_sha256,
            mapping_version,
        )
        with self._write() as conn:
            conn.execute(
                "INSERT INTO bindings (workspace_id, capture_id, report_id, plan_id, "
                "action_id, library_sha256, mapping_version, document_id, "
                "occurrence_path, evidence, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (workspace_id, capture_id, report_id, plan_id, action_id, "
                "library_sha256, mapping_version) DO UPDATE SET "
                "evidence = excluded.evidence, updated_at = excluded.updated_at",
                (*key, document_id, occurrence_path, _json_text(evidence), now, now),
            )
            row = conn.execute(
                f"SELECT {self._BINDING_COLUMNS} FROM bindings WHERE workspace_id = ? "
                "AND capture_id = ? AND report_id = ? AND plan_id = ? AND "
                "action_id = ? AND library_sha256 = ? AND mapping_version = ?",
                key,
            ).fetchone()
        return self._binding(tuple(row))

    def bindings(self, *, plan_id: str | None = None) -> tuple[BindingRow, ...]:
        where, args = ("WHERE plan_id = ?", (plan_id,)) if plan_id else ("", ())
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT {self._BINDING_COLUMNS} FROM bindings {where} "
                "ORDER BY binding_id",
                args,
            ).fetchall()
        return tuple(self._binding(tuple(r)) for r in rows)

    # ------------------------------------------------------------ mutations

    _MUTATION_COLUMNS = (
        "workspace_id, capture_target, plan_id, setup_idx, pass_key, mutation_id, "
        "capture_id, proposal_sha256, snapshot, state, native_ids, verified, owner, "
        "created_at, updated_at, generation, action_id"
    )
    _MUTATION_KEY = (
        "workspace_id = ? AND capture_target = ? AND plan_id = ? AND setup_idx = ? "
        "AND pass_key = ?"
    )

    @staticmethod
    def _mutation(row: tuple[object, ...]) -> MutationRow:
        ids = _json(row[10])
        return MutationRow(
            key=MutationKey(
                WorkspaceId(str(row[0])),
                str(row[1]),
                str(row[2]),
                _int(row[3]),
                str(row[4]),
            ),
            mutation_id=str(row[5]),
            capture_id=_opt_int(row[6]),
            proposal_sha256=str(row[7]),
            snapshot=_json(row[8]),
            state=_mutation_state(row[9]),
            native_ids=tuple(i for i in ids if isinstance(i, int))
            if isinstance(ids, list)
            else (),
            verified=_json(row[11]),
            owner=str(row[12]),
            created_at=_float(row[13]),
            updated_at=_float(row[14]),
            generation=_int(row[15]),
            action_id=str(row[16]),
        )

    def _select_mutation(
        self, conn: sqlite3.Connection, key: MutationKey
    ) -> MutationRow | None:
        row = conn.execute(
            f"SELECT {self._MUTATION_COLUMNS} FROM mutations WHERE "
            f"{self._MUTATION_KEY}",
            _key_args(key),
        ).fetchone()
        return None if row is None else self._mutation(tuple(row))

    def claim_mutation(
        self,
        key: MutationKey,
        *,
        proposal_sha256: str,
        snapshot: object,
        owner: str,
        capture_id: int | None = None,
        action_id: str = "",
    ) -> tuple[MutationRow, bool]:
        """Persist a ``pending`` mutation with a fresh mutation id before sending
        it, or join the existing record for the same logical identity (its
        ``action_id`` is left as recorded; see :meth:`set_mutation_action`)."""
        now = time.time()
        with self._write() as conn:
            cur = conn.execute(
                f"INSERT OR IGNORE INTO mutations ({self._MUTATION_COLUMNS}) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '[]', NULL, ?, ?, ?, 0, "
                "?)",
                (
                    *_key_args(key),
                    str(uuid.uuid4()),
                    capture_id,
                    proposal_sha256,
                    _json_text(snapshot),
                    owner,
                    now,
                    now,
                    action_id,
                ),
            )
            created = cur.rowcount == 1
            row = self._select_mutation(conn, key)
        if row is None:  # pragma: no cover - the row was just inserted
            raise WorkspaceError("state_corrupt", "The mutation row is missing")
        return row, created

    def mutation(self, key: MutationKey) -> MutationRow | None:
        with closing(self._connect()) as conn:
            return self._select_mutation(conn, key)

    def update_mutation(
        self,
        key: MutationKey,
        *,
        mutation_id: str,
        state: MutationState,
        native_ids: tuple[int, ...] | None = None,
        verified: object = None,
        owner: str | None = None,
    ) -> MutationRow:
        """Compare-and-set on ``mutation_id``; ``None`` leaves a field unchanged."""
        with self._write() as conn:
            cur = conn.execute(
                "UPDATE mutations SET state = ?, "
                "native_ids = COALESCE(?, native_ids), verified = COALESCE(?, verified), "
                "owner = COALESCE(?, owner), updated_at = ? "
                f"WHERE mutation_id = ? AND {self._MUTATION_KEY}",
                (
                    state,
                    None if native_ids is None else _json_text(list(native_ids)),
                    None if verified is None else _json_text(verified),
                    owner,
                    time.time(),
                    mutation_id,
                    *_key_args(key),
                ),
            )
            if cur.rowcount != 1:
                raise MutationConflict(mutation_id)
            row = self._select_mutation(conn, key)
        if row is None:  # pragma: no cover - the row was just updated
            raise MutationConflict(mutation_id)
        return row

    def restart_mutation(
        self,
        key: MutationKey,
        *,
        mutation_id: str,
        proposal_sha256: str,
        snapshot: object,
        owner: str,
    ) -> MutationRow:
        """Start a new attempt of a mutation whose earlier attempt is known not
        to have landed: fresh mutation id, ``pending``, no native ids.

        Compare-and-set on the previous ``mutation_id``.
        """
        with self._write() as conn:
            cur = conn.execute(
                "UPDATE mutations SET mutation_id = ?, state = 'pending', "
                "native_ids = '[]', verified = NULL, proposal_sha256 = ?, "
                "snapshot = ?, owner = ?, updated_at = ? "
                f"WHERE mutation_id = ? AND {self._MUTATION_KEY}",
                (
                    str(uuid.uuid4()),
                    proposal_sha256,
                    _json_text(snapshot),
                    owner,
                    time.time(),
                    mutation_id,
                    *_key_args(key),
                ),
            )
            if cur.rowcount != 1:
                raise MutationConflict(mutation_id)
            row = self._select_mutation(conn, key)
        if row is None:  # pragma: no cover - the row was just updated
            raise MutationConflict(mutation_id)
        return row

    def set_mutation_proposal(
        self, key: MutationKey, *, mutation_id: str, proposal_sha256: str
    ) -> MutationRow:
        """Record that an applied mutation now carries another approved proposal."""
        with self._write() as conn:
            cur = conn.execute(
                "UPDATE mutations SET proposal_sha256 = ?, updated_at = ? "
                f"WHERE mutation_id = ? AND {self._MUTATION_KEY}",
                (
                    proposal_sha256,
                    time.time(),
                    mutation_id,
                    *_key_args(key),
                ),
            )
            if cur.rowcount != 1:
                raise MutationConflict(mutation_id)
            row = self._select_mutation(conn, key)
        if row is None:  # pragma: no cover - the row was just updated
            raise MutationConflict(mutation_id)
        return row

    def set_mutation_action(
        self, key: MutationKey, *, mutation_id: str, action_id: str
    ) -> MutationRow:
        """Record the plan action id the edit is now matched to (the Engine
        re-mints action ids; the logical identity does not change)."""
        with self._write() as conn:
            cur = conn.execute(
                "UPDATE mutations SET action_id = ?, updated_at = ? "
                f"WHERE mutation_id = ? AND {self._MUTATION_KEY}",
                (action_id, time.time(), mutation_id, *_key_args(key)),
            )
            if cur.rowcount != 1:
                raise MutationConflict(mutation_id)
            row = self._select_mutation(conn, key)
        if row is None:  # pragma: no cover - the row was just updated
            raise MutationConflict(mutation_id)
        return row

    def release_mutation(
        self, key: MutationKey, *, mutation_id: str, reason: str
    ) -> MutationRow:
        """Archive the current generation to history and mark the record
        ``released`` with no native ids and the next generation.

        Only for a record whose native object is verifiably gone (the caller
        checks). The logical identity stays unique, so the next apply joins
        this record and creates exactly one new object.
        """
        with self._write() as conn:
            row = self._select_mutation(conn, key)
            if row is None or row.mutation_id != mutation_id:
                raise MutationConflict(mutation_id)
            conn.execute(
                "INSERT INTO mutation_history (workspace_id, capture_target, plan_id, "
                "setup_idx, pass_key, generation, mutation_id, state, native_ids, "
                "verified, reason, released_at, action_id) VALUES (?, ?, ?, ?, ?, ?, "
                "?, ?, ?, ?, ?, ?, ?)",
                (
                    *_key_args(key),
                    row.generation,
                    row.mutation_id,
                    row.state,
                    _json_text(list(row.native_ids)),
                    None if row.verified is None else _json_text(row.verified),
                    reason,
                    time.time(),
                    row.action_id,
                ),
            )
            conn.execute(
                "UPDATE mutations SET state = 'released', native_ids = '[]', "
                "generation = generation + 1, updated_at = ? WHERE mutation_id = ?",
                (time.time(), mutation_id),
            )
            out = self._select_mutation(conn, key)
        if out is None:  # pragma: no cover - the row was just updated
            raise MutationConflict(mutation_id)
        return out

    def mutation_history(self, key: MutationKey) -> tuple[dict[str, JSONValue], ...]:
        """Released generations of one logical identity, oldest first."""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT generation, mutation_id, state, native_ids, reason, "
                f"released_at, action_id FROM mutation_history WHERE "
                f"{self._MUTATION_KEY} ORDER BY history_row",
                _key_args(key),
            ).fetchall()
        return tuple(
            {
                "generation": _int(r[0]),
                "mutation_id": str(r[1]),
                "state": str(r[2]),
                "native_ids": _json(r[3]),
                "reason": str(r[4]),
                "released_at": _float(r[5]),
                "action_id": str(r[6]),
            }
            for r in rows
        )

    def mutations(
        self, *, workspace_id: WorkspaceId | None = None, plan_id: str | None = None
    ) -> tuple[MutationRow, ...]:
        """Mutation records, oldest first, optionally for one workspace or plan."""
        where: list[str] = []
        args: list[str] = []
        if workspace_id is not None:
            where.append("workspace_id = ?")
            args.append(workspace_id)
        if plan_id is not None:
            where.append("plan_id = ?")
            args.append(plan_id)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT {self._MUTATION_COLUMNS} FROM mutations {clause} "
                "ORDER BY mutation_row",
                args,
            ).fetchall()
        return tuple(self._mutation(tuple(r)) for r in rows)

    # ---------------------------------------------------- library snapshots

    def record_library_snapshot(
        self, tool_library_id: str, *, digest: str, artifact: Path
    ) -> LibrarySnapshotRow:
        """Record (replacing) the archived bytes of an uploaded tool library."""
        relative = artifact.relative_to(self.path.parent.parent).as_posix()
        now = time.time()
        with self._write() as conn:
            conn.execute(
                "INSERT INTO library_snapshots (tool_library_id, digest, artifact, "
                "recorded_at) VALUES (?, ?, ?, ?) ON CONFLICT (tool_library_id) DO "
                "UPDATE SET digest = excluded.digest, artifact = excluded.artifact, "
                "recorded_at = excluded.recorded_at",
                (tool_library_id, digest, relative, now),
            )
        return LibrarySnapshotRow(tool_library_id, digest, artifact, now)

    def library_snapshots(self) -> tuple[LibrarySnapshotRow, ...]:
        """Every recorded library snapshot, oldest first."""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT tool_library_id, digest, artifact, recorded_at "
                "FROM library_snapshots ORDER BY recorded_at, tool_library_id"
            ).fetchall()
        return tuple(
            LibrarySnapshotRow(
                str(r[0]), str(r[1]), self.path.parent.parent / str(r[2]), _float(r[3])
            )
            for r in rows
        )

    def library_snapshot(self, tool_library_id: str) -> LibrarySnapshotRow | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT tool_library_id, digest, artifact, recorded_at "
                "FROM library_snapshots WHERE tool_library_id = ?",
                (tool_library_id,),
            ).fetchone()
        if row is None:
            return None
        return LibrarySnapshotRow(
            str(row[0]),
            str(row[1]),
            self.path.parent.parent / str(row[2]),
            _float(row[3]),
        )

    # --------------------------------------------------------------- claims

    @staticmethod
    def _claim(row: tuple[object, ...]) -> Claim:
        return Claim(
            str(row[0]),
            str(row[1]),
            _claim_state(row[2]),
            None if row[3] is None else str(row[3]),
            _float(row[4]),
            _float(row[5]),
        )

    def claim(
        self, name: str, *, owner: str, detail: str | None = None
    ) -> tuple[Claim, bool]:
        """Claim ``name`` for ``owner``. An ``abandoned`` claim is taken over.

        Returns the claim and whether ``owner`` holds it now.
        """
        now = time.time()
        with self._write() as conn:
            conn.execute(
                "INSERT INTO claims (name, owner, state, detail, created_at, updated_at) "
                "VALUES (?, ?, 'claimed', ?, ?, ?) ON CONFLICT (name) DO UPDATE SET "
                "owner = excluded.owner, state = 'claimed', detail = excluded.detail, "
                "updated_at = excluded.updated_at WHERE claims.state = 'abandoned'",
                (name, owner, detail, now, now),
            )
            row = conn.execute(
                "SELECT name, owner, state, detail, created_at, updated_at FROM claims "
                "WHERE name = ?",
                (name,),
            ).fetchone()
        claim = self._claim(tuple(row))
        return claim, claim.owner == owner and claim.state == "claimed"

    def finish_claim(self, name: str, *, owner: str, state: ClaimState) -> Claim:
        """Move ``owner``'s claim to ``done`` or ``abandoned``."""
        with self._write() as conn:
            cur = conn.execute(
                "UPDATE claims SET state = ?, updated_at = ? WHERE name = ? AND owner = ?",
                (state, time.time(), name, owner),
            )
            if cur.rowcount != 1:
                raise WorkspaceError(
                    "claim_not_held", f"Claim {name!r} is not held by {owner}"
                )
            row = conn.execute(
                "SELECT name, owner, state, detail, created_at, updated_at FROM claims "
                "WHERE name = ?",
                (name,),
            ).fetchone()
        return self._claim(tuple(row))

    # ----------------------------------------------------------------- maps

    def put_map(
        self, kind: str, keys_sha256: str, keys: object, payload: object
    ) -> None:
        """Store (replacing) computed maps of ``kind`` under their key digest."""
        with self._write() as conn:
            conn.execute(
                "INSERT INTO maps (kind, keys_sha256, keys, payload, created_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT (kind, keys_sha256) DO UPDATE "
                "SET keys = excluded.keys, payload = excluded.payload, "
                "created_at = excluded.created_at",
                (kind, keys_sha256, _json_text(keys), _json_text(payload), time.time()),
            )

    def get_map(self, kind: str, keys_sha256: str) -> JSONValue | None:
        """The stored payload of ``kind`` under exactly these keys, or None."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT payload FROM maps WHERE kind = ? AND keys_sha256 = ?",
                (kind, keys_sha256),
            ).fetchone()
        return None if row is None else _json(row[0])

    # ------------------------------------------------------- python ledger

    def add_python_call(
        self,
        call: PythonCall,
        *,
        document_name: str | None = None,
        data_file_id: str | None = None,
    ) -> int:
        """Record ``call`` as sent (before it is sent); returns its id."""
        with self._write() as conn:
            cur = conn.execute(
                "INSERT INTO python_calls (sha256, code, mode, args, document, "
                "document_name, data_file_id, instance, timeout_s, state, outcome, "
                "sent_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'sent', 'sent', ?)",
                (
                    call.sha256,
                    call.code,
                    call.mode,
                    _json_text(dict(call.args)),
                    call.document,
                    document_name,
                    data_file_id,
                    call.instance,
                    call.timeout_s,
                    time.time(),
                ),
            )
            row = cur.lastrowid
        if row is None:  # pragma: no cover - sqlite always sets it on INSERT
            raise WorkspaceError("state_corrupt", "The ledger row has no id")
        return row

    def finish_python_call(
        self,
        call_id: int,
        *,
        outcome: str,
        result: PythonResult | None = None,
        error: CamKitError | None = None,
    ) -> None:
        """Record how call ``call_id`` ended: ``indeterminate`` when the
        outcome says so, else done, with the receipt and error."""
        state = "indeterminate" if outcome == "indeterminate" else "done"
        receipt = None
        if result is not None and result.receipt is not None:
            r = result.receipt
            receipt = _json_text(
                {"mode": r.mode, "before": r.before, "after": r.after, "diff": r.diff}
            )
        code = error.code if error is not None else None
        message = error.message if error is not None else None
        if result is not None and result.error is not None:
            code, message = result.error.code, result.error.message
        with self._write() as conn:
            conn.execute(
                "UPDATE python_calls SET state = ?, outcome = ?, error_code = ?, "
                "error_message = ?, receipt = ?, duration_ms = ?, finished_at = ? "
                "WHERE call_id = ?",
                (
                    state,
                    outcome,
                    code,
                    message,
                    receipt,
                    None if result is None else result.duration_ms,
                    time.time(),
                    call_id,
                ),
            )

    def python_calls(self, *, limit: int | None = None) -> tuple[PythonCallRow, ...]:
        """Ledger rows, newest first."""
        sql = (
            "SELECT call_id, sha256, code, mode, args, document, document_name, "
            "data_file_id, instance, timeout_s, state, outcome, error_code, "
            "error_message, receipt, duration_ms, sent_at, finished_at "
            "FROM python_calls ORDER BY call_id DESC"
        )
        with closing(self._connect()) as conn:
            rows = conn.execute(
                sql + (" LIMIT ?" if limit is not None else ""),
                (limit,) if limit is not None else (),
            ).fetchall()
        return tuple(_python_call(tuple(r)) for r in rows)

    def python_ledger(
        self, *, document_name: str | None = None, data_file_id: str | None = None
    ) -> WorkspacePythonLedger:
        """The ``PythonLedger`` ``Fusion.python`` records into."""
        return WorkspacePythonLedger(
            self, document_name=document_name, data_file_id=data_file_id
        )


def _opt_text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _opt_float(value: object) -> float | None:
    return float(value) if isinstance(value, int | float) else None


def _python_state(value: object) -> PythonCallState:
    if value == "sent":
        return "sent"
    if value == "indeterminate":
        return "indeterminate"
    return "done"


def _python_call(row: tuple[object, ...]) -> PythonCallRow:
    return PythonCallRow(
        call_id=_int(row[0]),
        sha256=str(row[1]),
        code=str(row[2]),
        mode=str(row[3]),
        args=_json(row[4]),
        document=_opt_text(row[5]),
        document_name=_opt_text(row[6]),
        data_file_id=_opt_text(row[7]),
        instance=str(row[8]),
        timeout_s=_float(row[9]),
        state=_python_state(row[10]),
        outcome=str(row[11]),
        error_code=_opt_text(row[12]),
        error_message=_opt_text(row[13]),
        receipt=_json(row[14]) if isinstance(row[14], str) else None,
        duration_ms=_opt_float(row[15]),
        sent_at=_float(row[16]),
        finished_at=_opt_float(row[17]),
    )


__all__ = [
    "CLAIM_STATES",
    "MIGRATIONS",
    "MUTATION_STATES",
    "Artifacts",
    "BindingRow",
    "CaptureRow",
    "Claim",
    "ClaimState",
    "LibrarySnapshotRow",
    "MutationConflict",
    "MutationKey",
    "MutationRow",
    "MutationState",
    "PythonCallRow",
    "PythonCallState",
    "ShopProvenance",
    "WorkspaceIdentity",
    "WorkspacePythonLedger",
    "WorkspaceState",
    "file_sha256",
    "placement_text",
    "schema_version",
    "write_atomic",
]
