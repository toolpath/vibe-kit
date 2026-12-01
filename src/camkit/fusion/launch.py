"""``camkit fusion start``: launch Fusion if it is not running and wait for
the kit add-in to answer.

macOS launches by bundle id (``open -b com.autodesk.fusion360``). Windows
starts ``FusionLauncher.exe`` from ``%LOCALAPPDATA%\\Autodesk\\webdeploy\\
production\\<id>\\`` (not run on Windows yet). Other platforms have no Fusion.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from camkit.errors import FusionError

from ._discovery import HostHello, InstanceRecord, choose

BUNDLE_ID = "com.autodesk.fusion360"
MAC_PROCESS = "Autodesk Fusion.app/Contents/MacOS/Autodesk Fusion"
WINDOWS_LAUNCHER = "FusionLauncher.exe"
DEFAULT_WAIT_S = 240.0
POLL_S = 2.0

type Runner = Callable[[Sequence[str]], int]


def _run(argv: Sequence[str]) -> int:
    try:
        return subprocess.run(
            list(argv), capture_output=True, timeout=30, check=False
        ).returncode
    except (OSError, subprocess.TimeoutExpired):
        return 127


@dataclass(frozen=True, slots=True)
class Started:
    record: InstanceRecord
    hello: HostHello
    launched: bool
    waited_s: float


def is_running(platform: str = sys.platform, run: Runner = _run) -> bool:
    """Whether a Fusion process runs (whether or not the add-in answers)."""
    if platform == "darwin":
        return run(["pgrep", "-f", MAC_PROCESS]) == 0
    # Windows: tasklist exits 0 with or without a match, so the launcher is
    # started anyway; it brings a running Fusion forward (not run on Windows).
    return False


def windows_launcher(environ: Mapping[str, str] | None = None) -> Path | None:
    env = os.environ if environ is None else environ
    local = env.get("LOCALAPPDATA")
    if not local:
        return None
    production = Path(local) / "Autodesk" / "webdeploy" / "production"
    found = sorted(
        production.glob(f"*/{WINDOWS_LAUNCHER}"), key=lambda p: p.stat().st_mtime
    )
    return found[-1] if found else None


def launch(platform: str = sys.platform, run: Runner = _run) -> None:
    """Start Fusion; ``fusion_not_installed`` when it is not installed."""
    if platform == "darwin":
        if run(["open", "-b", BUNDLE_ID]) != 0:
            raise FusionError(
                "fusion_not_installed",
                f"macOS found no application {BUNDLE_ID}: install Autodesk Fusion first.",
            )
        return
    if platform == "win32":
        launcher = windows_launcher()
        if launcher is not None:
            subprocess.Popen([str(launcher)], close_fds=True)
            return
        raise FusionError(
            "fusion_not_installed",
            f"No {WINDOWS_LAUNCHER} under %LOCALAPPDATA%\\Autodesk\\webdeploy: "
            "install Autodesk Fusion first.",
        )
    raise FusionError(
        "fusion_not_installed", f"Autodesk Fusion does not run on {platform}."
    )


def start(
    *,
    wait_s: float = DEFAULT_WAIT_S,
    platform: str = sys.platform,
    run: Runner = _run,
    find: Callable[[], tuple[InstanceRecord, HostHello]] = choose,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Started:
    """Make sure Fusion runs and the add-in answers; waits up to ``wait_s``.

    Raises ``fusion_not_installed``, ``choose_instance`` (several sessions) or
    ``fusion_start_timeout`` (Fusion runs but no add-in answered in time).
    """
    began = clock()
    try:
        record, hello = find()
        return Started(record, hello, False, 0.0)
    except FusionError as e:
        if e.code != "fusion_unavailable":
            raise
    launched = False
    if not is_running(platform, run):
        launch(platform, run)
        launched = True
    while True:
        try:
            record, hello = find()
            return Started(record, hello, launched, round(clock() - began, 1))
        except FusionError as e:
            if e.code != "fusion_unavailable":
                raise
        if clock() - began >= wait_s:
            raise FusionError(
                "fusion_start_timeout",
                f"Fusion is running but the Toolpath CAM Kit add-in did not answer "
                f"within {wait_s:g} s. A dialog (document recovery, sign-in, an "
                "update) may be waiting in Fusion; otherwise check Utilities > "
                "Add-Ins and `camkit doctor` (it shows the add-in log).",
            )
        sleep(POLL_S)


__all__ = ["BUNDLE_ID", "Started", "is_running", "launch", "start"]
