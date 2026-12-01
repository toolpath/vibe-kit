"""``Fusion.python``: run Python in Fusion through the add-in's ``kit_python``.

The code gets the full ``adsk`` API on Fusion's main thread, in a fresh
namespace per call. Around it the client adds: the static preflight
(:mod:`camkit.fusion.preflight`), an optional ledger entry recorded *before*
sending, and crash classification when the connection drops mid-call.

Outcomes:

- returned :class:`PythonResult` (``ok`` or not): the code ran, at least in
  part. ``error`` says why it stopped (``python_error``, ``python_timeout``,
  ``python_syntax_error``, ``result_not_jsonable``, ``read_mode_violation``);
  ``receipt`` says what changed.
- raised before sending: ``preflight_blocked``, ``document_required``,
  ``invalid_input``.
- raised by the host, nothing ran: ``stale_document``,
  ``command_dialog_open``.
- raised on a lost call: ``fusion_crashed`` (the Fusion process is gone),
  ``fusion_unresponsive`` (alive but its add-in stopped answering),
  ``fusion_blocked`` (two calls in a row timed out while the add-in answers:
  a dialog may be open), ``python_reply_lost`` (the reply was lost; the code
  may have run). The call's effect is unknown in all four.
"""

from __future__ import annotations

import contextlib
import hashlib
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from camkit import paths
from camkit._json import JSONValue, obj, to_json_value
from camkit.errors import CamKitError, FusionError, InvalidInput

from . import apidefs
from . import preflight as checks
from ._discovery import probe

if TYPE_CHECKING:
    from .client import Fusion

type Mode = Literal["read", "write"]
type Setting = Literal["on", "warn", "off"]

DEFAULT_TIMEOUT_S = 30.0
MAX_TIMEOUT_S = 300.0
REPLY_GRACE_S = 30.0
"""Added to ``timeout_s`` for the HTTP wait: the host snapshots and replies."""
PROBE_WINDOW_S = 10.0
"""How long a lost call's instance is watched before it is called unresponsive."""
BLOCKED_AFTER = 2
"""Consecutive timed-out calls (add-in still answering) that mean "blocked"."""
RAN_CODES = frozenset(
    {
        "python_error",
        "python_timeout",
        "python_syntax_error",
        "result_not_jsonable",
        "read_mode_violation",
    }
)
"""Host refusals after which the code ran, in part or whole (or would not
compile): returned as a result, not raised."""
CRASH_DIRS = {
    "darwin": "~/Library/Application Support/Autodesk/CER",
    "win32": "%LOCALAPPDATA%\\Autodesk\\CER",
}


@dataclass(frozen=True, slots=True)
class PythonError:
    """Why the code stopped: ``code`` (see the module doc), the exception
    ``type`` and ``message``, and a ``traceback`` through the code's own lines."""

    code: str
    type: str
    message: str
    traceback: str
    line: int | None
    kit_code: str | None = None

    @classmethod
    def decode(cls, code: str, message: str, value: object) -> PythonError:
        d = value if isinstance(value, dict) else {}
        frames = d.get("frames")
        last = frames[-1] if isinstance(frames, list) and frames else None
        line = last.get("line") if isinstance(last, dict) else None
        kit_code = d.get("kit_code")
        return cls(
            code=code,
            type=str(d.get("type") or code),
            message=str(d.get("message") or message),
            traceback=str(d.get("traceback") or message),
            line=line if isinstance(line, int) and not isinstance(line, bool) else None,
            kit_code=kit_code if isinstance(kit_code, str) else None,
        )


@dataclass(frozen=True, slots=True)
class PythonReceipt:
    """What the call changed: document snapshots before and after, and their
    diff (``changed`` is False when only toolpath states moved)."""

    mode: str
    before: Mapping[str, JSONValue]
    after: Mapping[str, JSONValue]
    diff: Mapping[str, JSONValue]

    @property
    def changed(self) -> bool:
        return self.diff.get("changed") is True

    @classmethod
    def decode(cls, value: object) -> PythonReceipt | None:
        if not isinstance(value, dict):
            return None
        parts: list[Mapping[str, JSONValue]] = []
        for key in ("before", "after", "diff"):
            part = to_json_value(value.get(key), f"receipt.{key}")
            parts.append(part if isinstance(part, dict) else {})
        return cls(str(value.get("mode") or ""), *parts)

    def summary(self) -> str:
        if not self.diff or not self.changed:
            moved = [k for k in self.diff if k.endswith("_toolpaths")]
            return "no changes" + (
                f" (toolpath states: {', '.join(moved)})" if moved else ""
            )
        lines: list[str] = []
        for key, value in self.diff.items():
            if key == "changed":
                continue
            if isinstance(value, dict) and {"added", "removed", "edited"} <= set(value):
                counts = {
                    k: len(v) if isinstance(v, list) else 0 for k, v in value.items()
                }
                lines.append(
                    f"{key}: +{counts['added']} -{counts['removed']} ~{counts['edited']}"
                )
            elif isinstance(value, list):
                lines.append(f"{key}: {len(value)} changed")
            else:
                lines.append(f"{key}: {value}")
        return "; ".join(lines)


@dataclass(frozen=True, slots=True)
class PythonResult:
    """One ``kit_python`` call. ``result`` is the code's ``result`` variable
    as JSON; ``warnings`` are preflight findings (and notes) that did not
    block it."""

    ok: bool
    result: JSONValue
    stdout: str
    stderr: str
    error: PythonError | None
    receipt: PythonReceipt | None
    warnings: tuple[checks.Finding, ...]
    duration_ms: float
    sha256: str
    mode: str

    def summary(self) -> str:
        head = "ok" if self.ok else f"failed [{self.error.code if self.error else '?'}]"
        lines = [
            f"kit_python {self.mode} {self.sha256[:12]}: {head} in {self.duration_ms:g} ms"
        ]
        if self.error is not None:
            lines.append(self.error.traceback)
        if self.receipt is not None:
            lines.append(f"receipt: {self.receipt.summary()}")
        lines += [f"warning: {w.text()}" for w in self.warnings]
        return "\n".join(lines)

    def raise_for_error(self) -> PythonResult:
        """This result, or a ``FusionError`` with the error's code."""
        if self.error is not None:
            raise FusionError(
                self.error.code,
                f"{self.error.type}: {self.error.message}",
                details={"line": self.error.line, "sha256": self.sha256},
            )
        return self


@dataclass(frozen=True, slots=True)
class PythonCall:
    """What a ledger records before the call is sent."""

    code: str
    sha256: str
    mode: str
    args: Mapping[str, JSONValue]
    document: str | None
    instance: str
    timeout_s: float


class PythonLedger(Protocol):
    """Where calls are recorded (a workspace's state; see
    ``Workspace.fusion_python``)."""

    def python_sent(self, call: PythonCall) -> int: ...

    def python_finished(
        self,
        row: int,
        *,
        outcome: str,
        result: PythonResult | None = None,
        error: CamKitError | None = None,
    ) -> None: ...


def digest(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def _crash_dir() -> str:
    import sys

    return CRASH_DIRS.get(sys.platform, "Fusion's CER crash-report folder")


def _timeouts_file(instance: str) -> Path:
    return paths.kit_root() / "runtime" / "python-timeouts" / f"{instance}.count"


def _timeouts(instance: str, *, add: bool) -> int:
    """Bump (``add``) or reset the instance's consecutive-timeout count."""
    path = _timeouts_file(instance)
    try:
        if not add:
            path.unlink(missing_ok=True)
            return 0
        current = int(path.read_text("ascii")) if path.is_file() else 0
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_text(str(current + 1), "ascii")
        return current + 1
    except (OSError, ValueError):
        return 1 if add else 0


def _pid_alive(pid: int) -> bool:
    from camkit.engine.engine import _pid_alive as alive

    return alive(pid)


def classify_loss(
    fusion: Fusion,
    call: PythonCall,
    lost: FusionError,
    *,
    window_s: float = PROBE_WINDOW_S,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> FusionError:
    """What a dropped or timed-out call means, from the instance's state:
    process gone (``fusion_crashed``), alive but silent
    (``fusion_unresponsive``), answering after a second timeout in a row
    (``fusion_blocked``), else ``python_reply_lost``."""
    record = fusion.record
    what = (
        f"kit_python call {call.sha256[:12]} (mode={call.mode}"
        + (f", document {call.document}" if call.document else "")
        + ")"
    )
    facts: dict[str, str | int | float | bool | None] = {
        "sha256": call.sha256,
        "mode": call.mode,
        "document": call.document,
        "instance": call.instance,
        "lost": lost.code,
    }
    until = clock() + window_s
    while True:
        if not _pid_alive(record.pid):
            _timeouts(call.instance, add=False)
            return FusionError(
                "fusion_crashed",
                f"Fusion quit while running {what}; its effect is unknown. Run "
                "`camkit fusion start`, reopen the document (Fusion may offer a "
                f"recovered copy; crash reports are in {_crash_dir()}), check it, "
                "and look at job.python_ledger() before running the call again.",
                details=facts,
            )
        if probe(record) is not None:
            break
        if clock() >= until:
            return FusionError(
                "fusion_unresponsive",
                f"Fusion is running but its add-in stopped answering during {what}; "
                "the effect is unknown. Look at Fusion (a dialog, a hang). If it "
                "is frozen, quit it, run `camkit fusion start` and check the "
                "document before retrying.",
                details=facts,
            )
        sleep(0.5)
    if lost.code == "host_timeout":
        count = _timeouts(call.instance, add=True)
        if count >= BLOCKED_AFTER:
            return FusionError(
                "fusion_blocked",
                f"{count} calls in a row timed out while the add-in answers: a "
                "dialog may be open in Fusion (document recovery, sign-in, an "
                "update, a command dialog). Ask the user to look at Fusion and "
                f"close it; {what} may still run when it is dismissed. Stop "
                "sending calls until they have.",
                details={**facts, "consecutive_timeouts": count},
            )
    return FusionError(
        "python_reply_lost",
        f"No reply for {what}; the code may have run or may still be running "
        "on Fusion's main thread. Read the document state (a mode='read' call) "
        "before running it again.",
        details=facts,
    )


def _index(fusion: Fusion) -> apidefs.ApiIndex | None:
    source = apidefs.locate(hello_defs=fusion.hello.api_defs, pid=fusion.record.pid)
    return None if source is None else apidefs.load(source)


def run_preflight(
    fusion: Fusion, code: str, mode: Mode, timeout_s: float, setting: Setting
) -> tuple[checks.Finding, ...]:
    """The findings to return as warnings; raises ``preflight_blocked``."""
    if setting == "off":
        return ()
    index = _index(fusion)
    report = checks.check(
        code,
        mode=mode,
        timeout_s=timeout_s,
        index=index,
        helpers=frozenset(index.helpers)
        if index is not None and index.helpers
        else None,
    )
    notes: list[checks.Finding] = []
    if index is None:
        notes.append(
            checks.Finding(
                "api_defs_missing",
                "warn",
                0,
                0,
                "Fusion's API definition files were not found; API names were not checked.",
            )
        )
    if report.blocked and setting == "on":
        raise checks.blocked_error(report)
    demoted = tuple(
        checks.Finding(f.id, "warn", f.line, f.col, f.message, f.suggestion, f.row)
        for f in report.findings
    )
    return (*demoted, *notes)


def _decode(
    payload: Mapping[str, object],
    *,
    ok: bool,
    error: PythonError | None,
    warnings: tuple[checks.Finding, ...],
    call: PythonCall,
    started: float,
) -> PythonResult:
    duration = payload.get("duration_ms")
    result = payload.get("result")
    return PythonResult(
        ok=ok,
        result=to_json_value(result, "result"),
        stdout=str(payload.get("stdout") or ""),
        stderr=str(payload.get("stderr") or ""),
        error=error,
        receipt=PythonReceipt.decode(payload.get("receipt")),
        warnings=warnings,
        duration_ms=float(duration)
        if isinstance(duration, int | float) and not isinstance(duration, bool)
        else round((time.monotonic() - started) * 1000.0, 1),
        sha256=call.sha256,
        mode=call.mode,
    )


def run(
    fusion: Fusion,
    code: str,
    *,
    mode: Mode = "read",
    args: Mapping[str, JSONValue] | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    document: str | None = None,
    preflight: Setting = "on",
    ledger: PythonLedger | None = None,
) -> PythonResult:
    """Run ``code`` through ``kit_python``; see :meth:`Fusion.python`."""
    if mode not in ("read", "write"):
        raise InvalidInput("invalid_input", "mode must be 'read' or 'write'")
    if preflight not in ("on", "warn", "off"):
        raise InvalidInput("invalid_input", "preflight must be 'on', 'warn' or 'off'")
    if not 0 < timeout_s <= MAX_TIMEOUT_S:
        raise InvalidInput(
            "invalid_input",
            f"timeout_s must be over 0 and at most {MAX_TIMEOUT_S:g}; past 30 s the "
            "call blocks Fusion's UI for its whole run",
        )
    if mode == "write" and document is None:
        raise InvalidInput(
            "document_required",
            "mode='write' needs document= (the handle from `camkit context`), so "
            "the code cannot land on another document.",
        )
    call = PythonCall(
        code=code,
        sha256=digest(code),
        mode=mode,
        args=dict(args or {}),
        document=None if document is None else str(document),
        instance=str(fusion.instance_id),
        timeout_s=float(timeout_s),
    )
    try:
        warnings = run_preflight(fusion, code, mode, timeout_s, preflight)
    except InvalidInput as e:
        if ledger is not None and e.code == "preflight_blocked":
            ledger.python_finished(
                ledger.python_sent(call), outcome="preflight_blocked", error=e
            )
        raise
    if mode == "write" and ledger is None:
        warnings = (
            *warnings,
            checks.Finding(
                "unrecorded_write",
                "warn",
                0,
                0,
                "This write is in no ledger; job.fusion_python(...) records it.",
            ),
        )
    arguments: dict[str, JSONValue] = {
        "code": code,
        "mode": mode,
        "timeout_s": float(timeout_s),
        "args": dict(call.args),
    }
    row = ledger.python_sent(call) if ledger is not None else None
    started = time.monotonic()
    try:
        payload = fusion.call(
            "kit_python",
            arguments,
            document=document,
            timeout_s=float(timeout_s) + REPLY_GRACE_S,
        )
    except FusionError as e:
        if e.code in ("fusion_unavailable", "host_timeout"):
            classified = classify_loss(fusion, call, e)
            if row is not None and ledger is not None:
                ledger.python_finished(row, outcome="indeterminate", error=classified)
            raise classified from e
        _timeouts(call.instance, add=False)
        if e.code in RAN_CODES and e.payload is not None:
            body = e.payload
            error = PythonError.decode(e.code, e.message, body.get("python_error"))
            result = _decode(
                body,
                ok=False,
                error=error,
                warnings=warnings,
                call=call,
                started=started,
            )
            if row is not None and ledger is not None:
                ledger.python_finished(row, outcome=e.code, result=result)
            return result
        if row is not None and ledger is not None:
            ledger.python_finished(row, outcome="refused", error=e)
        raise
    except CamKitError as e:
        if row is not None and ledger is not None:
            ledger.python_finished(row, outcome="refused", error=e)
        raise
    _timeouts(call.instance, add=False)
    body = obj(payload, "kit_python")
    result = _decode(
        body, ok=True, error=None, warnings=warnings, call=call, started=started
    )
    if row is not None and ledger is not None:
        with contextlib.suppress(CamKitError):
            ledger.python_finished(row, outcome="ok", result=result)
    return result


__all__ = [
    "PythonCall",
    "PythonError",
    "PythonLedger",
    "PythonReceipt",
    "PythonResult",
    "classify_loss",
    "digest",
    "run",
]
