"""Toolpath CAM Kit.

``from camkit import Workspace`` is the entry point for job scripts. It is
imported on first use, so ``import camkit`` stays light.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

__version__ = "0.1.0"

if TYPE_CHECKING:
    from camkit.workspace import Workspace


def __getattr__(name: str) -> object:
    if name == "Workspace":
        from camkit.workspace import Workspace

        return Workspace
    raise AttributeError(f"module 'camkit' has no attribute {name!r}")


__all__ = ["Workspace", "__version__"]
