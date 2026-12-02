"""The setup dialogs' words and choices, as data. No I/O, no ``adsk``.

``kit_ui`` shows what these functions return; every sentence a user reads in
the add-in's own dialogs is written here.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePath
from typing import Literal

DISK_MB = 300
"""The kit root after a first start, measured on 2026-12-02 (311 MB)."""

TITLE = "Toolpath CAM Kit"
PROGRESS_TITLE = "Setting up Toolpath CAM Kit"
KEY_HELP = (
    "Stored in the macOS Keychain / Windows Credential Manager. "
    "From your organization's Toolpath Portal."
)
SETUP_FIRST = (
    "Toolpath CAM Kit is not set up yet. Run setup first: Toolpath CAM Kit > "
    "Run setup again."
)
ALREADY_RUNNING = "Setup is already running; wait for it to finish."
KEY_STORED = "Key stored."


@dataclass(frozen=True, slots=True)
class Box:
    title: str
    body: str


@dataclass(frozen=True, slots=True)
class Choice:
    """What to show after ``bootstrap.prepare``: a Yes/No prompt or a notice."""

    kind: Literal["prompt", "notice"]
    box: Box


@dataclass(frozen=True, slots=True)
class Folders:
    """The folders setup writes."""

    kit: PurePath
    claude_skills: PurePath | None
    """None when Claude Code's skills come from the Claude Code plugin."""
    codex_skills: PurePath


def _prompt(name: str, message: str, folders: Folders) -> Box:
    title = (
        "Update Toolpath CAM Kit?" if name == "upgrade" else "Set up Toolpath CAM Kit?"
    )
    paths = (folders.kit, folders.claude_skills, folders.codex_skills)
    listed = "".join(f"  {p}\n" for p in paths if p is not None)
    body = (
        f"{message}\n\n"
        "Setup writes to these folders:\n"
        f"{listed}\n"
        "It downloads the kit's own Python and packages once and uses about "
        f"{DISK_MB} MB of disk. Nothing is downloaded or written until you "
        "agree.\n\n"
        "Yes: set up now.\n"
        "No: not now. Toolpath CAM Kit > Run setup again asks again."
    )
    return Box(title, body)


def choose(
    name: str | None,
    message: str,
    folders: Folders | None,
    *,
    declined: bool,
    again: bool,
) -> Choice | None:
    """What to show for ``prepare``'s state ``name`` (None: ``prepare`` failed).

    ``declined``: the user chose "Not now" earlier in this session; ``again``:
    the user asked from the toolbar, which ignores that.
    """
    if name in ("needed", "upgrade") and folders is not None:
        if declined and not again:
            return None
        return Choice("prompt", _prompt(name, message, folders))
    if name == "ready":
        return Choice("notice", Box(TITLE, message)) if again else None
    return Choice("notice", Box(TITLE, message))


def success_box(claude_skills_from_plugin: bool) -> Box:
    skills = (
        "Claude Code gets its skills from the vibe-kit plugin (if you removed the "
        "plugin, run camkit install-skills); Codex skills are installed."
        if claude_skills_from_plugin
        else "The skills are installed for Claude Code and Codex."
    )
    return Box(
        TITLE,
        "Toolpath CAM Kit is set up.\n\n"
        "Next:\n"
        "- Set your API key: Toolpath CAM Kit > Set API key.\n"
        f"- {skills}",
    )


def failure_box(step: str | None, message: str, log_path: str | None) -> Box:
    lines = [f"Setup failed at: {step}." if step else "Setup failed.", "", message]
    if log_path:
        lines += ["", f"Log: {log_path}"]
    lines += [
        "",
        "Nothing was left half-installed; you can run setup again from the toolbar.",
    ]
    return Box(TITLE, "\n".join(lines))


def status_box(
    version: str,
    state: str,
    kit_root: PurePath,
    key_line: str | None,
    port: int | None,
) -> Box:
    """The Status command's text. ``key_line`` is ``camkit.auth status``'s
    output, or None when the kit is not set up yet."""
    lines = [
        f"Add-in version: {version}",
        f"Install: {state}",
        f"Kit folder: {kit_root}",
        key_line or "API key: unknown until the kit is set up.",
        f"Bridge: listening on port {port}." if port else "Bridge: not running.",
    ]
    return Box(TITLE, "\n".join(lines))


def key_status_line(returncode: int | None, out: str, err: str) -> str:
    """The Status line from ``camkit.auth status`` (None: it did not run)."""
    if returncode == 0 and out:
        return out
    return f"API key: couldn't check ({err or f'exit {returncode}'})."


def key_failed(detail: str) -> str:
    """The Set API key failure sentence; ``detail`` is the command's last error
    line (``camkit.auth`` never prints the key)."""
    reason = detail.split("]: ", 1)[-1].strip() or "no reason given"
    return f"The key was not stored: {reason}"
