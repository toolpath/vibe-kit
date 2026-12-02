"""``python -m camkit.install <command>``: setup, confirm, repair, uninstall,
status and self-check. Exit status 0 on success, 2 for invalid input, 1 otherwise.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import platform
import sys
from collections.abc import Sequence
from pathlib import Path

from camkit.errors import CamKitError
from camkit.install.installer import (
    Env,
    InstallError,
    SetupOptions,
    confirm,
    repair,
    run_self_check,
    setup,
    status,
    uninstall,
)
from camkit.install.layout import Layout
from camkit.paths import kit_root

SELF_CHECK_MODULES = (
    "httpx",
    "keyring",
    "numpy",
    "scipy",
    "toolpath",
    "camkit.engine",
    "camkit.fusion",
    "camkit.workspace",
    "camkit.auth",
)


def _say(line: str) -> None:
    print(line, flush=True)


def _ask(prompt: str) -> str:
    return input(prompt)


def _env(interactive: bool) -> Env:
    return Env(
        layout=Layout(kit_root(), sys.platform),
        home=Path.home(),
        environ=dict(os.environ),
        out=_say,
        self_check=run_self_check,
        ask=_ask if interactive and sys.stdin.isatty() else None,
    )


def _absolute(path: Path) -> Path:
    return path.expanduser().resolve()


def self_check(expect_version: str, expect_python: str | None) -> None:
    """Import the kit and its dependencies in this interpreter."""
    import camkit

    for name in SELF_CHECK_MODULES:
        importlib.import_module(name)
    if camkit.__version__ != expect_version:
        raise InstallError(
            "version_mismatch",
            f"camkit {camkit.__version__} is installed, expected {expect_version}",
        )
    if expect_python is not None and platform.python_version() != expect_python:
        raise InstallError(
            "version_mismatch",
            f"Python {platform.python_version()} runs the kit, expected {expect_python}",
        )
    print(json.dumps({"version": camkit.__version__, "python": sys.version.split()[0]}))


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m camkit.install")
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("setup", help="install a staged release and switch to it")
    s.add_argument("--bundle", type=Path, required=True, help="extracted download")
    s.add_argument("--version", required=True)
    s.add_argument("--addins-dir", type=Path, help="Fusion's add-ins folder")
    where = s.add_mutually_exclusive_group()
    where.add_argument(
        "--addin-in-place",
        type=Path,
        help="use this add-in folder where it is instead of copying the bundle's",
    )
    where.add_argument(
        "--addin-source",
        type=Path,
        help="copy the add-in from this folder instead of the bundle's",
    )
    s.add_argument(
        "--no-claude-skills",
        action="store_true",
        help="write no Claude Code skills (the Claude Code plugin provides them)",
    )
    s.add_argument("--claude-skills-dir", type=Path, help="Claude Code skills folder")
    s.add_argument("--codex-skills-dir", type=Path, help="Codex skills folder")
    s.add_argument("--no-input", action="store_true", help="never prompt")
    c = sub.add_parser("confirm", help="record a successful Fusion handshake")
    c.add_argument("--addin-version", help="version the running add-in reported")
    sub.add_parser("repair", help="restore kit-owned files")
    u = sub.add_parser("uninstall", help="remove the kit; keep CAM jobs")
    u.add_argument("--remove-credentials", action="store_true")
    st = sub.add_parser("status", help="show the install state")
    st.add_argument("--json", action="store_true")
    sc = sub.add_parser("self-check", help=argparse.SUPPRESS)
    sc.add_argument("--expect-version", required=True)
    sc.add_argument("--expect-python")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    command: str = args.command
    try:
        if command == "self-check":
            self_check(args.expect_version, args.expect_python)
            return 0
        env = _env(interactive=command == "setup" and not args.no_input)
        if command == "setup":
            # Folder flags are resolved against the folder setup runs in.
            skill_dirs: dict[str, Path] = {}
            if args.claude_skills_dir:
                skill_dirs["claude"] = _absolute(args.claude_skills_dir)
            if args.codex_skills_dir:
                skill_dirs["codex"] = _absolute(args.codex_skills_dir)
            setup(
                env,
                SetupOptions(
                    bundle=args.bundle.resolve(),
                    version=args.version,
                    addins_dir=_absolute(args.addins_dir) if args.addins_dir else None,
                    skill_dirs=skill_dirs,
                    addin_in_place=_absolute(args.addin_in_place)
                    if args.addin_in_place
                    else None,
                    addin_source=_absolute(args.addin_source)
                    if args.addin_source
                    else None,
                    claude_skills_from_plugin=args.no_claude_skills,
                ),
            )
            return 0
        if command == "confirm":
            confirm(env, addin_version=args.addin_version)
            return 0
        if command == "repair":
            return 1 if repair(env) else 0
        if command == "uninstall":
            return (
                1 if uninstall(env, remove_credentials=args.remove_credentials) else 0
            )
        data = status(env)
        if args.json:
            print(json.dumps({"ok": True, "data": data}))
        else:
            for key, value in data.items():
                print(f"{key}: {json.dumps(value)}")
        return 0
    except CamKitError as e:
        if command == "status" and args.json:
            error = {"code": e.code, "message": e.message}
            print(json.dumps({"ok": False, "error": error}))
        else:
            print(f"error [{e.code}]: {e.message}", file=sys.stderr)
        return e.exit_code
    except OSError as e:
        # Setup has already restored the previous install; say what failed.
        print(f"error [filesystem]: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    raise SystemExit(main())
