"""Per-user kit locations.

The kit root is ``%LOCALAPPDATA%\\Toolpath\\CAMKit`` on Windows and
``~/Library/Application Support/Toolpath/CAMKit`` on macOS. ``CAMKIT_HOME``
overrides it (tests and development). The Fusion add-in computes the same
runtime directory independently, because it runs in Fusion's own Python.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def kit_root(platform: str = sys.platform) -> Path:
    """Kit root for ``platform`` (a ``sys.platform`` value)."""
    override = os.environ.get("CAMKIT_HOME")
    if override:
        return Path(override)
    if platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "Toolpath" / "CAMKit"
    if platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Toolpath" / "CAMKit"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / (
        "toolpath-camkit"
    )


def runtime_dir() -> Path:
    """Per-instance discovery records written by the Fusion add-in."""
    return kit_root() / "runtime" / "instances"


def workspaces_dir() -> Path:
    """Customer job workspaces. Never removed by uninstall."""
    return kit_root() / "workspaces"


def fusion_workspaces_dir() -> Path:
    return workspaces_dir() / "fusion"
