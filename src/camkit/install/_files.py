"""Small filesystem helpers: digests, atomic writes and directory swaps."""

from __future__ import annotations

import hashlib
import os
import shutil
import uuid
from pathlib import Path

# Created by Python or Finder inside installed folders; never part of a digest.
IGNORED_NAMES = frozenset({"__pycache__", ".DS_Store"})


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def tree_files(root: Path) -> list[str]:
    """Relative POSIX paths of the regular files under ``root``, sorted."""
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_NAMES)
        base = Path(dirpath)
        for name in filenames:
            if name in IGNORED_NAMES or name.endswith(".pyc"):
                continue
            out.append((base / name).relative_to(root).as_posix())
    return sorted(out)


def tree_digests(root: Path) -> dict[str, str]:
    return {rel: sha256_file(root / rel) for rel in tree_files(root)}


def matches(root: Path, digests: dict[str, str]) -> bool:
    """Every recorded file exists under ``root`` with its recorded digest."""
    for rel, digest in digests.items():
        path = root / rel
        if not path.is_file() or sha256_file(path) != digest:
            return False
    return True


def atomic_write(path: Path, data: bytes, *, mode: int | None = None) -> None:
    """Write ``data`` to a temporary file beside ``path``, then replace it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if mode is not None:
            tmp.chmod(mode)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def is_link(path: Path) -> bool:
    """A symlink, or a Windows directory junction (``mklink /J``), which
    ``is_symlink`` does not report."""
    return path.is_symlink() or path.is_junction()


def make_link(path: Path, text: str, *, junction: bool) -> None:
    """Recreate a link read with ``os.readlink``. A junction needs no symlink
    privilege; a symlink on Windows does (admin or Developer Mode)."""
    if junction:
        import _winapi  # Windows only, like junctions

        _winapi.CreateJunction(text, str(path))  # type: ignore[attr-defined,unused-ignore]
    else:
        path.symlink_to(text, target_is_directory=Path(text).is_dir())


def remove(path: Path) -> None:
    """Remove a file, link (only the link) or directory tree if present."""
    if path.is_junction():
        os.rmdir(path)  # removes the junction, not what it points at
    elif path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def copy_tree(src: Path, dst: Path, *, symlinks: bool = False) -> None:
    """Copy ``src`` to a new ``dst``, skipping caches.

    With ``symlinks`` the links inside are copied as links, not followed.
    """
    shutil.copytree(
        src,
        dst,
        ignore=shutil.ignore_patterns(*IGNORED_NAMES, "*.pyc"),
        symlinks=symlinks,
    )


def swap_in(staged: Path, final: Path) -> None:
    """Replace ``final`` with the already-staged sibling ``staged``.

    The old folder is renamed aside first, so ``final`` is never a mix of two
    versions. Both paths must be in the same directory.
    """
    aside = final.with_name(f".{final.name}.previous")
    remove(aside)
    if final.exists() or final.is_symlink():
        final.replace(aside)
    staged.replace(final)
    remove(aside)


def install_tree(src: Path, final: Path) -> None:
    """Copy ``src`` beside ``final`` and swap it in."""
    staged = final.with_name(f".{final.name}.incoming")
    remove(staged)
    final.parent.mkdir(parents=True, exist_ok=True)
    copy_tree(src, staged)
    swap_in(staged, final)


def prune_empty_dirs(root: Path) -> None:
    """Remove empty directories under and including ``root``."""
    if not root.is_dir():
        return
    for dirpath, _dirnames, _filenames in os.walk(root, topdown=False):
        p = Path(dirpath)
        try:
            p.rmdir()
        except OSError:
            continue
