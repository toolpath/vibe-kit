"""Saved job scripts: ``recipes/<sha256 of body>/<basename>.py``.

An identical name and body resolve to the same file, and a modified body gets
its own directory, so every saved version stays rerunnable.
"""

from __future__ import annotations

from pathlib import Path

from camkit._json import sha256_hex
from camkit.errors import InvalidInput

from .state import write_atomic

MAX_BASENAME = 120


def check_basename(name: str) -> str:
    """Accept only a plain ``*.py`` file name (no folders, no hidden names)."""
    ok = (
        name.endswith(".py")
        and len(name) > 3
        and len(name) <= MAX_BASENAME
        and Path(name).name == name
        and "/" not in name
        and "\\" not in name
        and not name.startswith(".")
        and name.isprintable()
        and name.strip() == name
    )
    if not ok:
        raise InvalidInput(
            "invalid_recipe_name",
            f"Recipe names are plain .py file names such as plan_top.py, not {name!r}",
        )
    return name


def save_recipe(recipes_dir: Path, body: bytes, basename: str) -> Path:
    """Store ``body`` as ``<recipes_dir>/<sha256>/<basename>`` and return the path."""
    name = check_basename(basename)
    path = recipes_dir / sha256_hex(body) / name
    if path.is_file() and path.read_bytes() == body:
        return path
    write_atomic(path, body)
    return path


__all__ = ["MAX_BASENAME", "check_basename", "save_recipe"]
