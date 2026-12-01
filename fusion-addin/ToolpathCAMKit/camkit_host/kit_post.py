"""Post owned operations to G-code text with Fusion's generic post (``kit_post``).

For motion verification only: each operation is posted on its own through the
library's generic FANUC post (``fanuc.cps``, millimetres, no machine
definition needed for 3-axis) into a fresh folder under the workspace's
``artifacts`` directory, and the file's name, size and SHA-256 are returned
with the operation's setup WCS (world mm), so the client can read the moves
back into part coordinates.

Guards: the target body's revision, ownership (every operation must carry the
workspace's ``toolpath.camkit`` marker; others are reported ``not_owned``, not
posted), a valid generated toolpath, at most ``MAX_OPERATIONS`` a call, a
``BUDGET_S`` time budget (the rest come back ``budget_exhausted``) and a size
cap per file. The output folder must be an existing kit workspace's
``artifacts`` directory. Posting writes no document change.

Ported from toolpath/vibe-kit (``loader.post_motion``/``find_post``), typed and
guarded.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import time
import uuid
from pathlib import Path

import adsk.cam
import adsk.core

from . import kit_cam, targets, upstream
from .results import Refused, ToolResult, active_design, ok, refuse, refused

MAX_OPERATIONS = 50
MAX_FILE_BYTES = 64 * 1024 * 1024
BUDGET_S = 20.0
"""Stop before the host's main-thread limit; the client posts the rest."""
POST_FILE = "fanuc.cps"
POST_DESCRIPTION = "FANUC"
PROGRAM_BASE = 1000
"""The Fanuc post wants a numeric program name."""
POSTS_DIR = "posts"
WORKSPACE_MARKER = (".camkit", "state.sqlite3")
_BUNDLE_POSTS = ("Applications", "CAM360", "Data", "Posts")


def artifacts_folder(raw: str) -> Path | str:
    """The workspace ``artifacts`` directory ``raw`` names, or why not: an
    absolute, existing, non-symlinked directory named ``artifacts`` beside the
    workspace's ``.camkit/state.sqlite3``."""
    if not raw:
        return "Pass artifacts_dir, the workspace's artifacts directory."
    path = Path(raw)
    if not path.is_absolute():
        return "artifacts_dir must be absolute."
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        return "artifacts_dir does not exist."
    if resolved != path or not resolved.is_dir():
        return "artifacts_dir must be a directory, named without links or '..'."
    if resolved.name != "artifacts":
        return "artifacts_dir must be a workspace's 'artifacts' directory."
    if not resolved.parent.joinpath(*WORKSPACE_MARKER).is_file():
        return "artifacts_dir is not inside a CAM Kit workspace."
    return resolved


def _bundle_post(start: Path) -> Path | None:
    """``fanuc.cps`` in the Fusion application bundle above ``start``."""
    for parent in start.parents:
        candidate = parent.joinpath(*_BUNDLE_POSTS, POST_FILE)
        if candidate.is_file():
            return candidate
        if parent.name.endswith(".app") or parent.name == "Fusion":
            libraries = parent / "Contents" / "Libraries"
            candidate = libraries.joinpath(*_BUNDLE_POSTS, POST_FILE)
            if candidate.is_file():
                return candidate
    return None


def find_post(cam: adsk.cam.CAM) -> Path | None:
    """The generic FANUC post on this install: the generic post folder, the
    library's post cache, else the copy in Fusion's own install."""
    folders: list[str] = []
    with contextlib.suppress(Exception):
        folders.append(cam.genericPostFolder)
    with contextlib.suppress(Exception):
        folders.append(adsk.cam.CAMManager.get().libraryManager.fusion360PostFolder)
    for folder in folders:
        candidate = Path(folder) / POST_FILE
        if candidate.is_file():
            return candidate
    return _bundle_post(Path(adsk.core.__file__).resolve())


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _post_one(
    cam: adsk.cam.CAM, op: adsk.cam.Operation, post: Path, out: Path, program: int
) -> dict[str, object]:
    name = str(program)
    before = set(os.listdir(out))
    inp = adsk.cam.PostProcessInput.create(
        name, str(post), str(out), adsk.cam.PostOutputUnitOptions.MillimetersOutput
    )
    if inp is None:
        return {"status": "post_failed", "error": "PostProcessInput.create failed"}
    inp.isOpenInEditor = False
    try:
        posted = cam.postProcess(op, inp)
    except Exception as e:
        return {"status": "post_failed", "error": str(e) or type(e).__name__}
    made = sorted(set(os.listdir(out)) - before)
    if not posted or not made:
        return {
            "status": "post_failed",
            "error": "Fusion's post wrote no file"
            + ("" if posted else " (returned false)"),
        }
    file = out / made[0]
    size = file.stat().st_size
    if size > MAX_FILE_BYTES:
        file.unlink()
        return {"status": "too_large", "error": f"{size} bytes over {MAX_FILE_BYTES}"}
    return {
        "status": "posted",
        "file": str(file),
        "bytes": size,
        "sha256": _sha256(file),
        "extra_files": made[1:],
    }


def kit_post(
    operation_ids: list[int] | None = None,
    workspace_id: str = "",
    artifacts_dir: str = "",
    target: str = "",
    revision: str = "",
) -> ToolResult:
    """Post each owned operation (by native id) to its own G-code file."""
    ids = [int(i) for i in (operation_ids or [])]
    if not 1 <= len(ids) <= MAX_OPERATIONS or len(set(ids)) != len(ids):
        return refuse(
            "invalid_input", f"Pass 1..{MAX_OPERATIONS} distinct operation ids."
        )
    if not workspace_id:
        return refuse(
            "invalid_input", "Pass the workspace_id that owns the operations."
        )
    folder = artifacts_folder(artifacts_dir)
    if isinstance(folder, str):
        return refuse("invalid_input", folder)
    started = time.monotonic()
    design = active_design()
    if isinstance(design, Refused):
        return design.result
    found = targets.resolve(design, target)
    if isinstance(found, targets.Refusal):
        return refused(found)
    if not revision or found.body.revisionId != revision:
        return refuse(
            "revision_changed",
            "The body revision differs from the expected one; capture again.",
            {"expected": revision, "observed": found.body.revisionId},
        )
    cam = kit_cam.cam_or_refusal()
    if isinstance(cam, Refused):
        return cam.result
    post = find_post(cam)
    if post is None:
        return refuse(
            "post_unavailable", f"Fusion's generic post {POST_FILE} was not found."
        )
    by_id = {op.operationId: op for op in upstream.cam_common().walk_operations(cam)}
    out = folder / POSTS_DIR / uuid.uuid4().hex
    out.mkdir(parents=True)
    rows: list[dict[str, object]] = []
    for n, i in enumerate(ids):
        op = by_id.get(i)
        row: dict[str, object] = {"operation_id": i}
        rows.append(row)
        if op is None:
            row["status"] = "not_found"
            continue
        attrs = kit_cam.camkit_attributes(op.attributes)
        setup = op.parentSetup
        row.update(
            {
                "name": op.name,
                "strategy": op.strategy,
                "attributes": attrs,
                "setup_id": None if setup is None else setup.operationId,
                "setup_name": None if setup is None else setup.name,
                "wcs": None if setup is None else kit_cam.setup_readback(setup)["wcs"],
            }
        )
        if attrs.get("workspace_id") != workspace_id:
            row["status"] = "not_owned"
            continue
        facts = upstream.cam_common().op_state_facts(op)
        if not (facts.get("has_toolpath") and facts.get("is_toolpath_valid")):
            row["status"] = "no_toolpath"
            row["state"] = facts
            continue
        if time.monotonic() - started > BUDGET_S:
            row["status"] = "budget_exhausted"
            continue
        row.update(_post_one(cam, op, post, out, PROGRAM_BASE + n))
    return ok(
        {
            "post": {"file": POST_FILE, "path": str(post), "units": "mm"},
            "out_dir": str(out),
            "body_revision": found.body.revisionId,
            "operations": rows,
            "seconds": round(time.monotonic() - started, 3),
        }
    )


_S: dict[str, object] = {"type": "string"}

# name, write status, handler, main-thread timeout enforced, properties, required,
# description (registration.KIT_TOOLS' shape). Posting changes no document.
TOOLS: tuple[
    tuple[str, str, upstream.Handler, bool, dict[str, dict[str, object]], tuple[str, ...], str],
    ...,
] = (
    (
        "kit_post", "read", kit_post, True,
        {
            "operation_ids": {"type": "array", "items": {"type": "integer"}, "maxItems": MAX_OPERATIONS},
            "workspace_id": _S, "artifacts_dir": _S, "target": _S, "revision": _S,
        },
        ("operation_ids", "workspace_id", "artifacts_dir", "revision"),
        "Post owned operations, one G-code file each, with Fusion's generic FANUC post "
        "(mm, no machine) into the workspace's artifacts directory; returns files and WCS.",
    ),
)  # fmt: skip


__all__ = ["TOOLS", "artifacts_folder", "find_post", "kit_post"]
