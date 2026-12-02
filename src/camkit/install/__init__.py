"""Per-user installation of the Toolpath CAM Kit.

The setup launcher installs a release's runtime with its bundled uv, then runs
``python -m camkit.install setup`` from that release's own interpreter.
"""

from camkit.install.installer import (
    Env,
    InstallError,
    SetupOptions,
    claude_skills_from_plugin,
    confirm,
    install_skills,
    recover,
    repair,
    run_self_check,
    setup,
    status,
    uninstall,
)
from camkit.install.layout import ADDIN_ID, ADDIN_NAME, Layout

__all__ = [
    "ADDIN_ID",
    "ADDIN_NAME",
    "Env",
    "InstallError",
    "Layout",
    "SetupOptions",
    "claude_skills_from_plugin",
    "confirm",
    "install_skills",
    "recover",
    "repair",
    "run_self_check",
    "setup",
    "status",
    "uninstall",
]
