"""Post owned operations to G-code for motion verification (the ``kit_post``
host tool).

    from camkit.fusion import Fusion, post_operations

    with Fusion.connect() as fusion:
        run = post_operations(
            fusion, [3, 4], workspace_id=ws_id, artifacts_dir=ws.artifacts.root,
            target=target,
        )
        text = run.operations[0].gcode()

Each operation is posted on its own with Fusion's generic FANUC post (mm, no
machine definition) into a fresh folder under the workspace's ``artifacts``
directory. Operations the workspace does not own, without a valid toolpath, or
past the host's time budget come back with a status rather than a file; the
budget's leftovers are posted in further calls.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Literal

from camkit._json import JSONValue, arr, integer, number, obj, opt, string
from camkit._json import field as required
from camkit.errors import FusionError, InvalidInput
from camkit.geometry import Frame, Vec3

from .client import HostCaller
from .records import CaptureTarget

MAX_POST_OPERATIONS: Final = 50
POST_TIMEOUT_S: Final = 60.0
MAX_ROUNDS: Final = 20

type PostStatus = Literal[
    "posted",
    "not_found",
    "not_owned",
    "no_toolpath",
    "post_failed",
    "too_large",
    "budget_exhausted",
]
_STATUSES: Final[tuple[PostStatus, ...]] = (
    "posted",
    "not_found",
    "not_owned",
    "no_toolpath",
    "post_failed",
    "too_large",
    "budget_exhausted",
)


@dataclass(frozen=True, slots=True)
class PostedOperation:
    """One operation's post: its file (``status == "posted"``) or why not,
    with its kit marker and its setup's WCS (Fusion world, mm)."""

    operation_id: int
    status: PostStatus
    name: str | None
    strategy: str | None
    setup_id: int | None
    setup_name: str | None
    workspace_id: str | None
    logical_id: str | None
    wcs_world: Frame | None
    path: Path | None
    sha256: str | None
    size: int | None
    error: str | None
    state: Mapping[str, JSONValue] | None = field(default=None, repr=False)
    """The operation's state facts where it has no toolpath to post."""

    def gcode(self) -> str:
        """The posted text, after checking the file is the one posted."""
        if self.path is None or self.sha256 is None:
            raise FusionError(
                "post_missing", f"Operation {self.operation_id} was not posted"
            )
        data = self.path.read_bytes()
        if hashlib.sha256(data).hexdigest() != self.sha256:
            raise FusionError(
                "post_changed", f"{self.path} changed since it was posted"
            )
        return data.decode("utf-8", "replace")

    def line(self) -> str:
        what = f"{self.size} bytes" if self.status == "posted" else (self.error or "")
        return (
            f"op {self.operation_id} {self.name!r} ({self.strategy}, setup "
            f"{self.setup_name!r}): {self.status} {what}".rstrip()
        )


@dataclass(frozen=True, slots=True)
class PostRun:
    """Every requested operation's post, in request order."""

    post_path: str
    out_dirs: tuple[Path, ...]
    body_revision: str
    operations: tuple[PostedOperation, ...]
    seconds: float

    def summary(self, limit: int = 10) -> str:
        posted = sum(1 for o in self.operations if o.status == "posted")
        lines = [
            f"posted {posted}/{len(self.operations)} operations with "
            f"{Path(self.post_path).name} in {self.seconds:.1f} s"
        ]
        lines += [f"  {o.line()}" for o in self.operations[: max(0, limit)]]
        return "\n".join(lines)


def _frame(value: object, path: str) -> Frame:
    d = obj(value, path)

    def vec(key: str) -> Vec3:
        return Vec3.of([number(v, f"{path}.{key}") for v in arr(d[key], path)])

    return Frame(vec("origin_mm"), vec("x_axis"), vec("z_axis"))


def _row(value: object, path: str) -> PostedOperation:
    d = obj(value, path)
    status = required(d, "status", path, string)
    if status not in _STATUSES:
        raise FusionError("host_error", f"{path}.status {status!r} is unknown")
    attrs = opt(d, "attributes", path, obj) or {}
    wcs = d.get("wcs")
    file = opt(d, "file", path, string)
    return PostedOperation(
        operation_id=required(d, "operation_id", path, integer),
        status=next(s for s in _STATUSES if s == status),
        name=opt(d, "name", path, string),
        strategy=opt(d, "strategy", path, string),
        setup_id=opt(d, "setup_id", path, integer),
        setup_name=opt(d, "setup_name", path, string),
        workspace_id=opt(attrs, "workspace_id", f"{path}.attributes", string),
        logical_id=opt(attrs, "logical_id", f"{path}.attributes", string),
        wcs_world=None if wcs is None else _frame(wcs, f"{path}.wcs"),
        path=None if file is None else Path(file),
        sha256=opt(d, "sha256", path, string),
        size=opt(d, "bytes", path, integer),
        error=opt(d, "error", path, string),
        state=dict(state) if isinstance(state := d.get("state"), dict) else None,
    )


def post_operations(
    host: HostCaller,
    operation_ids: Sequence[int],
    *,
    workspace_id: str,
    artifacts_dir: Path | str,
    target: CaptureTarget | str,
    revision: str | None = None,
) -> PostRun:
    """Post each operation (native ids) the workspace owns to its own G-code
    file under ``artifacts_dir/posts/<run>/``. The host refuses
    ``revision_changed`` unless the target body is at ``revision`` (default:
    the target's)."""
    if isinstance(target, CaptureTarget):
        occurrence, revision = target.occurrence_path, revision or target.body_revision
    else:
        occurrence = target
    if not revision:
        raise InvalidInput("invalid_input", "post_operations() needs the body revision")
    ids = [int(i) for i in operation_ids]
    if not ids or len(set(ids)) != len(ids):
        raise InvalidInput("invalid_input", "Pass distinct operation ids")
    rows: dict[int, PostedOperation] = {}
    out_dirs: list[Path] = []
    post_path, body_revision, seconds = "", revision, 0.0
    pending = ids
    for _ in range(MAX_ROUNDS):
        if not pending:
            break
        chunk = pending[:MAX_POST_OPERATIONS]
        args: dict[str, JSONValue] = {
            "operation_ids": list(chunk),
            "workspace_id": workspace_id,
            "artifacts_dir": str(artifacts_dir),
            "target": occurrence,
            "revision": revision,
        }
        page = obj(host.call("kit_post", args, timeout_s=POST_TIMEOUT_S), "kit_post")
        post_path = required(obj(page["post"], "kit_post.post"), "path", "post", string)
        out_dirs.append(Path(required(page, "out_dir", "kit_post", string)))
        body_revision = required(page, "body_revision", "kit_post", string)
        seconds += required(page, "seconds", "kit_post", number)
        got = [
            _row(r, f"kit_post.operations[{i}]")
            for i, r in enumerate(arr(page["operations"], "kit_post.operations"))
        ]
        if [r.operation_id for r in got] != chunk:
            raise FusionError("host_error", "kit_post answered other operations")
        left = [r.operation_id for r in got if r.status == "budget_exhausted"]
        if left == chunk:
            raise FusionError(
                "post_timeout", f"Posting operation {chunk[0]} exceeded the budget"
            )
        rows.update({r.operation_id: r for r in got})
        pending = left + pending[len(chunk) :]
    return PostRun(
        post_path=post_path,
        out_dirs=tuple(out_dirs),
        body_revision=body_revision,
        operations=tuple(rows[i] for i in ids),
        seconds=round(seconds, 3),
    )


__all__ = [
    "MAX_POST_OPERATIONS",
    "PostRun",
    "PostStatus",
    "PostedOperation",
    "post_operations",
]
