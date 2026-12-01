"""Read-back snapshots of native operations and their comparison.

Shared by preview (an owned operation's manual edits), apply (the values
verified after a write) and verify (the delta since then). A snapshot holds
the operation's identity fields and the expression of every parameter the kit
wrote, as Fusion reads it back. Two snapshots are compared field by field and
expression by expression (whitespace ignored): the written values themselves
are checked by the host when it writes (``mismatches``), with tolerances.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from camkit._json import JSONValue
from camkit.fusion.records import OperationRecord, OperationTool


def tool_identity(tool: OperationTool | None) -> JSONValue:
    """An operation's tool as compared across sessions: GUID, number, type and
    diameter. Not the JSON digest: Fusion rewrites fields (a flat end mill's
    ``tip-diameter``) when a document is saved and reopened."""
    if tool is None:
        return None
    return {
        "guid": tool.guid,
        "number": tool.number,
        "type": tool.type,
        "diameter_mm": tool.diameter_mm,
    }


def observed_operation(
    rec: OperationRecord, parameters: Iterable[str]
) -> dict[str, JSONValue]:
    """The read-back fields apply records and verify compares later."""
    params: dict[str, JSONValue] = {}
    for name in parameters:
        got = rec.parameters.get(name)
        if got is not None and not got.missing:
            params[name] = got.expression
    return {
        "name": rec.name,
        "strategy": rec.strategy,
        "setup_id": None if rec.setup_id is None else int(rec.setup_id),
        "tool": tool_identity(rec.tool),
        "preset": rec.preset_name,
        "parameters": params,
    }


OBSERVED_KEYS = ("name", "strategy", "setup_id", "tool", "preset", "parameters")
"""The fields of a read-back snapshot (a stored record may carry more)."""


def stored_operation(verified: JSONValue) -> dict[str, JSONValue]:
    """The read-back snapshot part of a stored ``verified`` record."""
    if not isinstance(verified, dict):
        return {}
    return {k: verified[k] for k in OBSERVED_KEYS if k in verified}


def _norm(v: JSONValue) -> JSONValue:
    return v.replace(" ", "") if isinstance(v, str) else v


def operation_delta(
    expected: Mapping[str, JSONValue], observed: Mapping[str, JSONValue]
) -> dict[str, JSONValue]:
    """Fields of ``expected`` that ``observed`` does not hold, ``{k: [e, o]}``;
    parameters as ``parameters.<name>``."""
    delta: dict[str, JSONValue] = {}
    for key, want in expected.items():
        if key == "parameters" or (key == "preset" and want is None):
            continue
        got = observed.get(key)
        if want != got:
            delta[key] = [want, got]
    want_params = expected.get("parameters")
    got_params = observed.get("parameters")
    if isinstance(want_params, dict):
        got_map = got_params if isinstance(got_params, dict) else {}
        for name, want in want_params.items():
            got = got_map.get(name)
            if _norm(want) != _norm(got):
                delta[f"parameters.{name}"] = [want, got]
    return delta


def same_value(written: str, read: JSONValue) -> bool:
    """A written expression and its read-back agree (whitespace ignored; a
    length in mm within a relative 1e-6)."""
    if _norm(written) == _norm(read):
        return True
    if not written.endswith(" mm"):
        return False
    try:
        a = float(written.split()[0])
        b = float(str(read).split()[0])
    except (ValueError, IndexError):
        return False
    return abs(a - b) <= 1e-6 * max(1.0, abs(a))


def last_edit(verified: JSONValue) -> dict[str, JSONValue] | None:
    """The kit's last parameter edit that was refused, unreadable or read back
    differently (``code``, ``message``, ``expected``, ``observed``), else None."""
    row = verified.get("last_edit") if isinstance(verified, dict) else None
    return dict(row) if isinstance(row, dict) else None


def edit_delta(
    verified: JSONValue, observed: Mapping[str, JSONValue]
) -> dict[str, JSONValue]:
    """Edits made in Fusion since the record was verified: the read-back
    against the stored snapshot, less the parameters that now read as the
    kit's own unconfirmed last edit wrote them (they are the kit's write)."""
    stored = stored_operation(verified)
    if not stored:
        return {}
    delta = operation_delta(stored, observed)
    edit = last_edit(verified)
    expected = edit.get("expected") if edit is not None else None
    if not isinstance(expected, dict):
        return delta
    out: dict[str, JSONValue] = {}
    for key, pair in delta.items():
        name = key.removeprefix("parameters.")
        want = expected.get(name) if key.startswith("parameters.") else None
        if (
            isinstance(want, str)
            and isinstance(pair, list)
            and len(pair) == 2
            and same_value(want, pair[1])
        ):
            continue
        out[key] = pair
    return out


__all__ = [
    "OBSERVED_KEYS",
    "edit_delta",
    "last_edit",
    "observed_operation",
    "operation_delta",
    "same_value",
    "stored_operation",
    "tool_identity",
]
