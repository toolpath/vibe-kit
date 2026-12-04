"""The fixes known for what Fusion says about an imported operation, and how one round of them is
judged. No Fusion here: `loader.fix_warnings` and `loader.settle_fixes` apply these, and
`fusion_run.py check` runs the round. Each fix was found to clear its message on imported plans;
a message with no entry has no known fix and is reported as it is.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Mapping, Optional

# Leads that fit wherever the tool does: Fusion's defaults do not fit a hole or pocket little wider
# than the tool, and it then leaves the contour out.
SHORT_LEADS = {"entry_distance": "0 mm", "entry_radius": "0.1 mm", "entry_verticalRadius": "0 mm"}
LEAD_COLLISION = "lead parameters would cause a collision"
LEAD_OUT_DROPPED = "Lead-out is dropped"
BOUNDARY_OVERLAP = "Boundary Overlap is not allowed"
# Fusion's own choice already, made explicit: it drops the lead-out and says so on every generation.
NO_LEAD_OUT = {"exit_sameAsEntry": "false", "doLeadOut": "false"}


def message(row: Mapping[str, Any]) -> str:
    """What Fusion says about the operation of a `loader.status` row: its warning and error text."""
    return "\n".join(str(row[k]) for k in ("warning", "warningMessage", "error", "errorMessage") if row.get(k))


def fixes_for(row: Mapping[str, Any]) -> Dict[str, str]:
    """The parameters to set, as expressions, on the operation of a `loader.status` row; empty where
    it needs none or none is known."""
    text, strategy = message(row), row.get("strategy")
    fixes: Dict[str, str] = {}
    if BOUNDARY_OVERLAP in text:
        fixes["boundaryOverlap"] = "0 mm"
    if strategy == "contour2d":
        if LEAD_COLLISION in text:
            fixes.update(SHORT_LEADS)
            fixes["exit_sameAsEntry"] = "true"
        if LEAD_OUT_DROPPED in text:
            fixes.update(NO_LEAD_OUT)
    return fixes


def generates(row: Mapping[str, Any]) -> bool:
    """Whether Fusion generates the operation of a `loader.status` row (or of an import summary's
    operation row) when the kit starts generation (`loader.start_generation`): every operation but
    a note (a Manual NC, `strategy` "manual"), a suppressed one, which has nothing to generate, and
    a protected one, which Fusion refuses to generate. What the kit starts and fixes."""
    return counted(row) and not row.get("isProtected")


def counted(row: Mapping[str, Any]) -> bool:
    """Whether an operation of a `loader.status` row (or of an import summary's operation row) is
    one the kit counts and reports on: every operation but a note and a suppressed one. A protected
    one (tp-rs's toolpath imported as is) counts: its error or missing toolpath is a finding."""
    return row.get("strategy") != "manual" and not row.get("isSuppressed")


def flagged(row: Mapping[str, Any], among: Callable[[Mapping[str, Any]], bool] = generates) -> bool:
    """Whether Fusion has anything to say about an operation `among` takes (by default one it
    generates, which the fixes act on), or made no toolpath for it. A note (a pass Toolpath itself
    refused) is not Fusion's to flag."""
    if not among(row):
        return False
    return bool(row.get("hasWarning") or row.get("hasError") or not row.get("hasToolpath"))


def helped(before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
    """Whether a fix was worth keeping: the operation has a toolpath and no error, and none of the
    messages the fix was for is still there."""
    if not after.get("hasToolpath") or after.get("hasError"):
        return False
    text = message(after)
    return not any(n in text for n in (LEAD_COLLISION, LEAD_OUT_DROPPED, BOUNDARY_OVERLAP) if n in message(before))


def key(row: Mapping[str, Any]) -> str:
    return f"{row.get('setup')} / {row.get('name')}"


def report(rows: List[Mapping[str, Any]], kept: List[str], reverted: List[str],
           generating: Optional[List[str]] = None) -> Dict[str, Any]:
    """One round in a few lines: how many operations are clean, which fixes were kept or put back,
    what is still flagged (grouped by message), and the passes Toolpath refused."""
    remaining: Dict[str, List[str]] = {}
    for row in rows:
        if flagged(row, counted):
            text = " ".join(message(row).split()) or "no toolpath, and no message"
            remaining.setdefault(text, []).append(key(row))
    made = [r for r in rows if counted(r)]
    out: Dict[str, Any] = {
        "operations": len(made),
        "clean": sum(1 for r in made if not flagged(r, counted)),
        "fixed": kept,
        "putBack": reverted,
        "remaining": remaining,
        "toolpathRefused": [key(r) for r in rows if r.get("strategy") == "manual"],
        "stillGenerating": generating or [],
    }
    return {k: v for k, v in out.items() if v or k in ("operations", "clean")}
