"""The stable ``camkit`` launcher and how skills invoke it.

The launcher reads only ``active.json`` and runs that release's interpreter
directly: no uv, no network and no extracted download at run time. ``-I``
keeps the caller's directory and ``PYTHON*`` variables from shadowing the kit.
"""

from __future__ import annotations

import shlex
from pathlib import Path

from camkit.install.layout import Layout

_POSIX = """\
#!/bin/sh
# Toolpath CAM Kit launcher. Written by setup; `repair` rewrites it.
root={root}
fail() {{
  echo "camkit: $1" >&2
  echo "camkit: run 'Set up Toolpath CAM Kit' again to repair the install." >&2
  exit 1
}}
[ -f "$root/active.json" ] || fail "no active version in $root"
line=
IFS= read -r line < "$root/active.json" || [ -n "$line" ] || fail "unreadable $root/active.json"
version=${{line#*\\"version\\": \\"}}
version=${{version%%\\"*}}
case $version in
  ''|*/*|*..*|*'{{'*) fail "unreadable $root/active.json" ;;
esac
python="$root/releases/$version/venv/bin/python"
[ -x "$python" ] || fail "missing runtime $python"
CAMKIT_HOME=$root
export CAMKIT_HOME
exec "$python" -I -m camkit "$@"
"""

# Windows: the root is the launcher's parent folder, so nothing needs
# escaping. No parenthesized blocks, so paths containing ")" are safe.
_CMD = """\
@echo off
rem Toolpath CAM Kit launcher. Written by setup; `repair` rewrites it.
setlocal EnableExtensions DisableDelayedExpansion
for %%I in ("%~dp0..") do set "CAMKIT_ROOT=%%~fI"
if not exist "%CAMKIT_ROOT%\\active.json" goto :no_active
set "CAMKIT_VERSION="
for /f "usebackq tokens=2 delims={}: " %%V in ("%CAMKIT_ROOT%\\active.json") do set "CAMKIT_VERSION=%%~V"
if not defined CAMKIT_VERSION goto :no_active
set "CAMKIT_PY=%CAMKIT_ROOT%\\releases\\%CAMKIT_VERSION%\\venv\\Scripts\\python.exe"
if not exist "%CAMKIT_PY%" goto :no_runtime
set "CAMKIT_HOME=%CAMKIT_ROOT%"
"%CAMKIT_PY%" -I -m camkit %*
exit /b %ERRORLEVEL%
:no_active
echo camkit: no active version in "%CAMKIT_ROOT%" 1>&2
goto :repair
:no_runtime
echo camkit: missing runtime "%CAMKIT_PY%" 1>&2
:repair
echo camkit: run "Set up Toolpath CAM Kit" again to repair the install. 1>&2
exit /b 1
"""


def render(layout: Layout) -> bytes:
    """Launcher file content for ``layout`` (CRLF line endings on Windows)."""
    if layout.windows:
        return _CMD.replace("\n", "\r\n").encode("utf-8")
    return _POSIX.format(root=shlex.quote(str(layout.root))).encode("utf-8")


def launcher_mode(layout: Layout) -> int | None:
    return None if layout.windows else 0o755


def active_json(version: str) -> bytes:
    """The active-version pointer. The launchers parse exactly this shape."""
    return f'{{"version": "{version}"}}\n'.encode()


def invocation(launcher: Path, platform: str) -> str:
    """The quoted launcher command an agent pastes into its shell.

    PowerShell needs the call operator to run a quoted path; inside its
    double-quoted strings the backtick, ``$`` and ``"`` are special.
    """
    if platform == "win32":
        escaped = "".join("`" + c if c in '`$"' else c for c in str(launcher))
        return f'& "{escaped}"'
    return shlex.quote(str(launcher))


def bash_invocation(launcher: Path) -> str:
    """The launcher for a POSIX shell, including Git Bash on Windows.

    Git Bash accepts forward-slash Windows paths and runs ``.cmd`` files
    through cmd.exe. On macOS this equals ``invocation``.
    """
    return shlex.quote(str(launcher).replace("\\", "/"))


def client_invocation(launcher: Path, platform: str, client: str) -> str:
    """``{{CAMKIT}}`` for one client: Claude Code runs Bash (Git Bash on
    Windows); Codex runs the platform shell (PowerShell on Windows)."""
    if client == "claude":
        return bash_invocation(launcher)
    return invocation(launcher, platform)
