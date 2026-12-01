"""The job workspace of one saved Fusion design: capture, shop inputs, plans.

from camkit import Workspace

with Workspace.active() as job:
    source = job.capture_selected_component()
    shop = job.shop_inputs(source)
    report = job.engine.analyze(source.step)
"""

from camkit.cam_export.translate.holds import Hold

from .recipes import save_recipe
from .resolver import DocumentIdentity, WorkspaceInfo, workspace_dir
from .shop import ShopOverrides
from .state import WorkspaceState
from .workspace import DOCUMENT_ENV, Capture, JobShop, Workspace

__all__ = [
    "DOCUMENT_ENV",
    "Capture",
    "DocumentIdentity",
    "Hold",
    "JobShop",
    "ShopOverrides",
    "Workspace",
    "WorkspaceInfo",
    "WorkspaceState",
    "save_recipe",
    "workspace_dir",
]
