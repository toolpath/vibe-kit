"""Known fixes for what Fusion flags on generated operations: one round.

``Workspace.fix_flagged(report, preview)`` takes the operations a generation
left empty or warned about, writes the known parameter fix for each message
through the authorized edit path (``preview.edit`` then ``apply``), generates
them once more, and writes the values they had back where the message stays
(then generates those again, so the report says what Fusion holds). Every
change is reported with its old and new value; a message with no known fix is
reported, not fixed. A fix edits every operation of its pass that apply made
(an edit is per pass; it never creates one), and is kept when it cleared any
of them, the others reported ``not_fixed``. A pass still generating at the
deadline is not judged: its fix is kept and reported ``undecided``. It is never
written on an undercut, whose run-on takes the disc
clear of the groove (``quirks.LEAD_COLLISION``). Nothing a fix writes has been
simulated.

The table is vibe-kit's, measured on a ten-part fleet (373 operations): short
leads cleared the lead collision on 38 of 40 contours of one part; the
boundary overlap is 0 in the translation already (``quirks.SCALLOP_OVERLAP``),
kept here for an operation translated before.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from camkit.engine import Records
from camkit.errors import CamKitError, InvalidInput

from .apply import ApplyResult, Host, apply_proposals, expression
from .preview import Override, Preview, ProposedOperation
from .state import WorkspaceState
from .verify import GenerationReport, GenerationResult, generate_and_verify

type FixOutcome = Literal[
    "cleared",
    "reverted",
    "not_fixed",
    "skipped",
    "failed",
    "also_changed",
    "undecided",
]
"""``also_changed``: an unflagged operation of a fixed pass, which took the fix
too (an edit is per pass). ``undecided``: still generating at the deadline, so
the fix is kept and not judged."""


@dataclass(frozen=True, slots=True)
class KnownFix:
    """A parameter fix for a Fusion message on one strategy family."""

    name: str
    messages: tuple[str, ...]
    """Fusion's text, matched case-insensitively within its warning or error."""
    strategies: frozenset[str]
    writes: tuple[tuple[str, Override], ...]
    caveat: str
    on_empty: bool = False
    """Also for an operation that comes back empty with no message of its own:
    none, or Fusion's generic ``EMPTY_MESSAGE``."""

    def matches(self, strategy: str, message: str, empty: bool) -> bool:
        if strategy not in self.strategies:
            return False
        text = message.lower()
        if any(m.lower() in text for m in self.messages):
            return True
        generic = not text.strip() or EMPTY_MESSAGE.lower() in text
        return self.on_empty and empty and generic


EMPTY_MESSAGE = "Toolpath is empty"
"""How Fusion explains any empty path ("Toolpath is empty. Try checking the
rest machining, ..."), seen live on an adaptive."""


KNOWN_FIXES: tuple[KnownFix, ...] = (
    KnownFix(
        "short_leads",
        ("given lead parameters would cause a collision",),
        frozenset({"contour2d"}),
        (
            ("entry_distance", "0 mm"),
            ("entry_radius", "0.1 mm"),
            ("entry_verticalRadius", "0 mm"),
            ("exit_sameAsEntry", True),
        ),
        "short leads put the tool almost on the contour where it enters",
        on_empty=True,
    ),
    KnownFix(
        "no_lead_out",
        ("lead-out", "lead out"),
        frozenset({"contour2d"}),
        (("exit_sameAsEntry", False), ("doLeadOut", False)),
        "the tool leaves the contour without a lead-out",
    ),
    KnownFix(
        "no_boundary_overlap",
        ("boundary overlap is not allowed",),
        frozenset({"scallop"}),
        (("boundaryOverlap", "0 mm"),),
        "a scallop pass with no overlap can stop short at its boundary",
    ),
)
"""Fusion messages with a known parameter fix, first match wins."""

NO_KNOWN_FIX: tuple[str, ...] = ("Some contours were not machined",)
"""Messages measured to have no parameter fix (smaller and no leads both left
the contour empty): reported, never changed."""

NEVER_FIXED_KINDS = frozenset({"undercut"})


def known_fix(strategy: str, message: str, empty: bool) -> KnownFix | None:
    """The fix for ``message`` on ``strategy``; None where none is known."""
    if any(m.lower() in message.lower() for m in NO_KNOWN_FIX):
        return None
    return next((f for f in KNOWN_FIXES if f.matches(strategy, message, empty)), None)


@dataclass(frozen=True, slots=True)
class Change:
    name: str
    old: str | None
    """The expression Fusion held before, None where it had no such parameter."""
    new: str


@dataclass(frozen=True, slots=True)
class FixRow:
    """What became of one flagged operation."""

    pass_key: str
    name: str
    message: str
    outcome: FixOutcome
    fix: str | None = None
    changes: tuple[Change, ...] = ()
    detail: str = ""

    def line(self) -> str:
        what = f" {self.fix}" if self.fix else ""
        changed = "; ".join(f"{c.name} {c.old} -> {c.new}" for c in self.changes)
        tail = f" [{changed}]" if changed else ""
        detail = f" ({self.detail})" if self.detail else ""
        return f"{self.name!r} {self.outcome}{what}{tail}{detail}: {self.message}"


class FixReport:
    """One row per flagged operation; ``fixed`` the rows whose message cleared."""

    __slots__ = ("generation", "regenerated", "rows")

    def __init__(
        self,
        rows: Iterable[FixRow],
        generation: GenerationReport | None,
        regenerated: GenerationReport | None = None,
    ) -> None:
        self.rows: Records[str, FixRow] = Records(
            rows, key=lambda r: r.pass_key, label="fix"
        )
        self.generation = generation
        """The one generation after the fixes, None where nothing was fixed."""
        self.regenerated = regenerated
        """The generation of the operations whose old values were written back
        (what Fusion holds for them now), None where none were."""

    def __iter__(self) -> Iterator[FixRow]:
        return iter(self.rows)

    def __len__(self) -> int:
        return len(self.rows)

    @property
    def fixed(self) -> tuple[FixRow, ...]:
        return tuple(r for r in self.rows if r.outcome == "cleared")

    def summary(self, limit: int = 20) -> str:
        counts: dict[str, int] = {}
        for r in self.rows:
            counts[r.outcome] = counts.get(r.outcome, 0) + 1
        tally = ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "none"
        lines = [f"Known fixes on {len(self)} flagged operation(s): {tally}"]
        lines += ["  " + r.line() for r in list(self.rows)[:limit]]
        caveats = {
            f.caveat
            for r in self.rows
            if r.outcome == "cleared"
            for f in KNOWN_FIXES
            if f.name == r.fix
        }
        lines += [f"  not simulated: {c}" for c in sorted(caveats)]
        return "\n".join(lines)


def _message(r: GenerationResult) -> str:
    return " ".join(t.strip() for t in (r.warning, r.error) if t)


def _flagged(r: GenerationResult) -> bool:
    return r.state == "empty" or bool(_message(r))


def _generating(after: GenerationResult | None) -> bool:
    """Fusion has no verdict yet: still generating (at the deadline)."""
    return after is not None and after.state in ("timeout", "generating")


def _still_flagged(before: str, after: GenerationResult | None) -> bool:
    if after is None or after.state != "valid":
        return True
    text = _message(after).lower()
    return bool(before.strip()) and before.strip().lower()[:60] in text


def fix_flagged(
    host: Host,
    state: WorkspaceState,
    report: GenerationReport,
    preview: Preview,
    *,
    owner: str | None = None,
    timeout_s: float = 600.0,
    poll_s: float = 1.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> FixReport:
    """Write the known fix on each flagged operation of ``report`` (one round,
    see the module docstring). ``preview`` is the one the operations were
    applied from."""
    rows: dict[str, FixRow] = {}
    todo: dict[str, tuple[KnownFix, list[ProposedOperation], list[str]]] = {}
    for r in report:
        if not _flagged(r):
            continue
        message = _message(r) or "empty path"
        try:
            row = preview.pass_(r.pass_key)
        except InvalidInput:
            rows[r.pass_key] = FixRow(
                r.pass_key, r.name, message, "skipped", detail="not in this preview"
            )
            continue
        op = next((o for o in row.operations if o.pass_key == r.pass_key), None)
        if op is None:
            continue
        if r.stock_cleared:
            rows[r.pass_key] = FixRow(
                r.pass_key,
                r.name,
                message,
                "skipped",
                detail="empty on continued stock: most likely cleared by an earlier "
                "setup; check it with check_motion.py",
            )
            continue
        if row.kind in NEVER_FIXED_KINDS:
            rows[r.pass_key] = FixRow(
                r.pass_key,
                r.name,
                message,
                "skipped",
                detail="an undercut keeps its run-on: it takes the disc clear",
            )
            continue
        fix = known_fix(op.strategy, _message(r), r.state == "empty")
        if fix is None:
            rows[r.pass_key] = FixRow(
                r.pass_key, r.name, message, "not_fixed", detail="no known fix"
            )
            continue
        known = todo.setdefault(row.signature, (fix, list(row.operations), []))
        if known[0] is not fix:
            rows[r.pass_key] = FixRow(
                r.pass_key,
                r.name,
                message,
                "not_fixed",
                detail=f"its pass already takes the {known[0].name} fix this round",
            )
            continue
        known[2].append(r.pass_key)
        rows[r.pass_key] = FixRow(r.pass_key, r.name, message, "failed", fix.name)
    if not todo:
        return FixReport(rows.values(), None)
    before = _read_values(host, report, todo)
    edited = preview
    for sig, (fix, _ops, _keys) in todo.items():
        edited = edited.edit(sig, **dict(fix.writes))
    # Only operations that exist: a fix never makes one apply did not.
    fixed_ops = [o for o in edited.ready if o.signature in todo and _made(state, o)]
    # These operations exist already: their kind was allowed when applied.
    kinds = {o.kind for _f, ops, _k in todo.values() for o in ops}
    applied = apply_proposals(host, state, fixed_ops, owner=owner, allow_untested=kinds)
    landed = {o.pass_key: o for o in applied if o.status == "applied" and o.native_id}
    generation: GenerationReport | None = None
    if landed:
        generation = generate_and_verify(
            host,
            state,
            _only(applied, landed),
            timeout_s=timeout_s,
            poll_s=poll_s,
            owner=owner or "camkit",
            clock=clock,
            sleep=sleep,
        )
    after = {} if generation is None else {g.pass_key: g for g in generation}
    revert: dict[str, dict[str, Override]] = {}
    reverted: set[str] = set()
    for sig, (fix, ops, keys) in todo.items():

        def changes_of(key: str, fix: KnownFix = fix) -> tuple[Change, ...]:
            return tuple(
                Change(n, before.get(key, {}).get(n), expression(v))
                for n, v in fix.writes
            )

        # A pass with an operation still generating is never written back.
        generating = [
            landed[o.pass_key].name or o.name
            for o in ops
            if o.pass_key in landed and _generating(after.get(o.pass_key))
        ]
        undecided = {k for k in keys if k in landed and _generating(after.get(k))}
        stayed = {
            k
            for k in keys
            if k in landed
            and k not in undecided
            and _still_flagged(rows[k].message, after.get(k))
        }
        cleared = [
            rows[k].name
            for k in keys
            if k in landed and k not in stayed and k not in undecided
        ]
        for key in keys:
            old = rows[key]
            if key not in landed:
                out = next((o for o in applied if o.pass_key == key), None)
                why = "the edit did not apply" if out is None else out.line()
                # Nothing was written: no changes to list.
                rows[key] = FixRow(
                    key, old.name, old.message, "failed", fix.name, (), why
                )
                continue
            if key in undecided:
                rows[key] = FixRow(
                    key,
                    old.name,
                    old.message,
                    "undecided",
                    fix.name,
                    changes_of(key),
                    f"still generating after {timeout_s:g} s; the fix is kept and "
                    "not judged: check again with verify, and if the message is "
                    "still there, write the old values back (they are listed in "
                    "the row's changes)",
                )
            elif key in stayed and cleared:
                # Reverting the pass would undo the operations it cleared.
                rows[key] = FixRow(
                    key,
                    old.name,
                    old.message,
                    "not_fixed",
                    fix.name,
                    changes_of(key),
                    f"the message stayed; the fix is kept for {', '.join(cleared)} "
                    "of the same pass, which it cleared (an edit is per pass)",
                )
            elif key in stayed and generating:
                # Writing back now would edit an operation Fusion is generating.
                rows[key] = FixRow(
                    key,
                    old.name,
                    old.message,
                    "not_fixed",
                    fix.name,
                    changes_of(key),
                    f"the message stayed; the fix is kept while "
                    f"{', '.join(generating)} of the same pass is still generating",
                )
            elif key in stayed:
                values = before.get(key, {})
                restore = {
                    n: values[n] for n, _ in fix.writes if values.get(n) is not None
                }
                rows[key] = FixRow(
                    key,
                    old.name,
                    old.message,
                    "reverted",
                    fix.name,
                    changes_of(key),
                    "the message stayed; the values it had are written back"
                    if restore
                    else "the message stayed; it had no old values to write back",
                )
                if restore:
                    revert.setdefault(sig, {}).update(restore)
                    reverted.add(sig)
            else:
                rows[key] = FixRow(
                    key, old.name, old.message, "cleared", fix.name, changes_of(key)
                )
        for o in ops:
            if o.pass_key in rows or o.pass_key not in landed:
                continue
            rows[o.pass_key] = FixRow(
                o.pass_key,
                landed[o.pass_key].name or o.name,
                "",
                "also_changed",
                fix.name,
                changes_of(o.pass_key),
                "not flagged; an edit is per pass, so it took its pass's fix"
                + ("; written back with it" if sig in reverted else ""),
            )
    regenerated: GenerationReport | None = None
    if revert:
        back = preview
        for sig, old_values in revert.items():
            back = back.edit(sig, **old_values)
        undone = apply_proposals(
            host,
            state,
            [o for o in back.ready if o.signature in revert and _made(state, o)],
            owner=owner,
            allow_untested=kinds,
        )
        # already_applied: Fusion holds the old values already.
        failed = {
            o.pass_key for o in undone if o.status not in ("applied", "already_applied")
        }
        for key in failed & set(rows):
            kept = rows[key]
            rows[key] = FixRow(
                kept.pass_key,
                kept.name,
                kept.message,
                "failed",
                kept.fix,
                kept.changes,
                "the message stayed and writing the old values back did not apply",
            )
        # Written back, the paths are out of date: generate them once more so
        # the report says what Fusion holds.
        rewritten = {o.pass_key: o for o in undone if o.status == "applied"}
        note = "generated again"
        if rewritten:
            try:
                regenerated = generate_and_verify(
                    host,
                    state,
                    _only(undone, rewritten),
                    timeout_s=timeout_s,
                    poll_s=poll_s,
                    owner=owner or "camkit",
                    clock=clock,
                    sleep=sleep,
                )
            except CamKitError as e:
                note = f"out of date in Fusion until generated again ({e.code})"
        for key in set(rewritten) & set(rows):
            kept = rows[key]
            state_now = None if regenerated is None else regenerated.results.get(key)
            done = note if state_now is None else f"{note}: path {state_now.state}"
            rows[key] = FixRow(
                kept.pass_key,
                kept.name,
                kept.message,
                kept.outcome,
                kept.fix,
                kept.changes,
                f"{kept.detail}; {done}" if kept.detail else done,
            )
    return FixReport(rows.values(), generation, regenerated)


def _made(state: WorkspaceState, o: ProposedOperation) -> bool:
    """Apply made this operation (its record is applied)."""
    row = state.mutation(o.key)
    return row is not None and row.state == "applied"


def _read_values(
    host: Host,
    report: GenerationReport,
    todo: Mapping[str, tuple[KnownFix, Sequence[ProposedOperation], Sequence[str]]],
) -> dict[str, dict[str, str]]:
    """The expressions each operation of a fixed pass (in ``report``) holds
    now for its fix's names."""
    native = {r.pass_key: int(r.native_id) for r in report}
    names = sorted({n for fix, _o, _k in todo.values() for n, _ in fix.writes})
    keys = [o.pass_key for _f, ops, _k in todo.values() for o in ops]
    keys = [k for k in keys if k in native]
    found = {
        int(rec.operation_id): rec
        for rec in host.operations([native[k] for k in keys], names)
    }
    out: dict[str, dict[str, str]] = {}
    for k in keys:
        rec = found.get(native[k])
        if rec is None:
            continue
        out[k] = {
            n: p.expression
            for n, p in rec.parameters.items()
            if not p.missing and p.expression is not None
        }
    return out


def _only(result: ApplyResult, keep: Mapping[str, object]) -> ApplyResult:
    """``result`` with the outcomes in ``keep`` only (to generate them)."""
    return ApplyResult(
        result.context,
        result.setup,
        [o for o in result if o.pass_key in keep],
        result.notes,
    )


__all__ = [
    "KNOWN_FIXES",
    "NEVER_FIXED_KINDS",
    "NO_KNOWN_FIX",
    "Change",
    "FixOutcome",
    "FixReport",
    "FixRow",
    "KnownFix",
    "fix_flagged",
    "known_fix",
]
