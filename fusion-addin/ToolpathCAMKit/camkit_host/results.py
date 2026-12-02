"""The upstream ok()/error() envelope with kit refusal codes."""

from __future__ import annotations

from dataclasses import dataclass

import adsk.core
import adsk.fusion

from . import upstream
from .targets import Refusal

type ToolResult = upstream.ToolResult


def ok(payload: dict[str, object]) -> ToolResult:
    return upstream.common().ok(payload)


def refuse(
    code: str, message: str, details: dict[str, object] | None = None
) -> ToolResult:
    """A refusal the client maps to an error ``code``. Nothing was changed."""
    return upstream.common().error(message, {"code": code, **(details or {})})


def refused(refusal: Refusal) -> ToolResult:
    return refuse(refusal.code, refusal.message, refusal.details)


@dataclass(frozen=True, slots=True)
class Refused:
    """A refusal to return as is (keeps ``isinstance`` off Autodesk classes).
    ``leftover``: an operation the call made could not be deleted, so the
    drawings it selects stay."""

    result: ToolResult
    leftover: bool = False


def active_design() -> adsk.fusion.Design | Refused:
    design = upstream.common().design()
    if design is None:
        return Refused(
            refuse("no_active_design", "No active design. Open a design in Fusion.")
        )
    return design


def document_identity(doc: adsk.core.Document) -> dict[str, object]:
    data_file = doc.dataFile if doc.isSaved else None
    return {
        "name": doc.name,
        "session_handle": upstream.write_guard().document_handle(doc),
        "is_saved": doc.isSaved,
        "is_modified": doc.isModified,
        "data_file": None
        if data_file is None
        else {
            "id": data_file.id,
            "version_id": data_file.versionId,
            "version_number": data_file.versionNumber,
        },
    }
