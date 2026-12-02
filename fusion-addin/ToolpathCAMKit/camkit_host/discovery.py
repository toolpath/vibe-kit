"""Per-instance discovery records: ``<kit root>/runtime/instances/<uuid>.json``.

The directory is user-only (0700) and each record (0600) is written atomically,
so a reader never sees a partial file. The kit root mirrors ``camkit.paths``.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path


def default_kit_root(platform: str, home: Path, environ: Mapping[str, str]) -> Path:
    """The per-user kit root for ``platform``, ignoring ``CAMKIT_HOME``."""
    if platform == "win32":
        base = environ.get("LOCALAPPDATA") or str(home / "AppData" / "Local")
        return Path(base) / "Toolpath" / "CAMKit"
    if platform == "darwin":
        return home / "Library" / "Application Support" / "Toolpath" / "CAMKit"
    data = environ.get("XDG_DATA_HOME") or str(home / ".local" / "share")
    return Path(data) / "toolpath-camkit"


def kit_root(platform: str = sys.platform) -> Path:
    override = os.environ.get("CAMKIT_HOME")
    if override:
        return Path(override)
    return default_kit_root(platform, Path.home(), os.environ)


def runtime_dir() -> Path:
    return kit_root() / "runtime" / "instances"


def _private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(path, 0o700)


def write_record(
    directory: Path, instance_uuid: str, record: dict[str, object]
) -> Path:
    """Write ``record`` as ``<instance_uuid>.json`` atomically with mode 0600."""
    _private_dir(directory)
    final = directory / f"{instance_uuid}.json"
    body = json.dumps(record, indent=2, sort_keys=True).encode("utf-8")
    fd, tmp = tempfile.mkstemp(
        prefix=f".{instance_uuid}.", suffix=".tmp", dir=directory
    )
    try:
        if os.name != "nt":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, final)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return final


def remove_record(path: Path | None) -> None:
    if path is not None:
        path.unlink(missing_ok=True)
