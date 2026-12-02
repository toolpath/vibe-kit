"""Run the first-start setup that ``bootstrap_core`` plans.

Standard library only: this runs in Fusion's Python before the kit exists.
Expected failures (no network, a digest mismatch, a step that exits non-zero)
come back as a ``Result`` with a code and a plain message; nothing here raises
for them. Command output goes to ``<kit root>/runtime/bootstrap.log``.

Also a script for any Python 3.13 (the Claude Code plugin's ``bin/camkit``
runs it with the kit's own)::

    python -I bootstrap.py --folder <ToolpathCAMKit> --mode plugin|addin
        [--root <kit root>] [--claude-skills-dir D] [--codex-skills-dir D]
        [--addins-dir D] [--lock-held]

It prints each step and the outcome to stderr and exits 0 when the kit is set
up (or set up at a newer version than this folder's), 1 otherwise.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import io
import json
import os
import platform as platform_module
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

if __package__:  # as a script, the end of this file imports the package
    from . import bootstrap_core as core
    from .discovery import default_kit_root
    from .discovery import kit_root as usual_kit_root

Code = Literal[
    "ok",
    "unsupported",
    "bundle_invalid",
    "installed_invalid",
    "targets_required",
    "download_failed",
    "digest_mismatch",
    "extract_failed",
    "io_failed",
    "step_failed",
    "setup_running",
    "invalid_skills_dir",
]
Fetch = Callable[[str], bytes]

DOWNLOAD_TIMEOUT_S = 60.0
MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024
"""The pinned uv archives are about 20 MB."""
STEP_TIMEOUT_S = 30 * 60.0
LOCK_STALE_S = 60 * 60.0
"""A setup lock older than this, or whose process is gone, is stale: the
plugin's ``bin/camkit`` takes the same ``<kit root>/setup.lock`` by the same rule."""
SETUP_RUNNING = "Toolpath CAM Kit is already being set up; wait for it to finish."


@dataclass(frozen=True, slots=True)
class Result:
    code: Code
    message: str
    step: str | None = None
    """The action that failed (``bootstrap_core`` action names)."""
    exit_code: int | None = None
    log_path: Path | None = None

    @property
    def ok(self) -> bool:
        return self.code == "ok"


@dataclass(frozen=True, slots=True)
class Prepared:
    state: core.State
    plan: core.Plan | None
    """None when the platform is unsupported."""
    claude_skills: Path | None
    """Where setup writes Claude Code's skills; None when they come from the
    Claude Code plugin."""
    codex_skills: Path


def _read_json(path: Path) -> object:
    return json.loads(path.read_bytes().decode("utf-8-sig"))


def _same(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:  # either one does not exist
        return False


def prepare(
    folder: Path,
    kit_root: Path,
    *,
    environ: Mapping[str, str] | None = None,
    sys_platform: str | None = None,
    machine: str | None = None,
    skill_dirs: core.SkillDirs | None = None,
    mode: core.Mode = "addin",
    home: Path | None = None,
) -> Prepared | Result:
    """Read ``<folder>/kit/bundle.json`` and ``<kit root>/installed.json`` and
    say what setup would do. Reads only; writes nothing."""
    environ = os.environ if environ is None else environ
    home = Path.home() if home is None else home
    sys_platform = sys.platform if sys_platform is None else sys_platform
    dirs = skill_dirs or core.SkillDirs(None, None)
    key = core.platform_key(
        sys_platform, platform_module.machine() if machine is None else machine
    )
    bundle_path = folder / core.KIT_DIR / "bundle.json"
    try:
        bundle = core.parse_bundle(_read_json(bundle_path))
    except (OSError, ValueError) as e:
        return Result("bundle_invalid", f"{bundle_path} can't be used: {e}")
    installed_path = kit_root / "installed.json"
    try:
        installed = _read_json(installed_path) if installed_path.is_file() else None
        state = core.install_state(
            folder,
            bundle,
            installed,
            key,
            mode=mode,
            addin_exists=lambda path: Path(path).is_dir(),
        )
    except (OSError, ValueError) as e:
        return Result("installed_invalid", f"{installed_path} can't be read: {e}")
    codex = Path(dirs.codex or core.skill_base("codex", home, environ))
    if key is None or state.name == "unsupported":
        return Prepared(state, None, None, codex)
    default = default_kit_root(sys_platform, home, environ)
    custom = core.custom_kit_root(kit_root, default) and not _same(kit_root, default)
    if skill_dirs is None and custom and state.name in ("needed", "upgrade"):
        folders = (
            "the Codex skills and Fusion add-ins folders"
            if mode == "plugin"
            else "the Claude Code and Codex skills folders"
        )
        return Result(
            "targets_required",
            f"The kit root {kit_root} is not the default one ({default}), so "
            f"setup needs {folders}.",
        )
    # Setup keeps Claude Code's skills with the plugin once it has them.
    sticky = isinstance(installed, dict) and installed.get("claude_skills_from_plugin")
    claude = None
    if mode == "addin" and sticky is not True:
        try:
            claude = Path(dirs.claude or core.skill_base("claude", home, environ))
        except ValueError as e:
            if state.name in ("needed", "upgrade"):
                return Result("invalid_skills_dir", str(e))
    plan = core.make_plan(folder, kit_root, key, bundle, skill_dirs, mode)
    return Prepared(state, plan, claude, codex)


# -- download ---------------------------------------------------------------------


class _HttpsOnlyRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: object,
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        if urllib.parse.urlsplit(newurl).scheme != "https":
            raise urllib.error.URLError(f"refused a redirect to {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)  # type: ignore[arg-type]


def https_fetch(url: str) -> bytes:
    """``url``'s body over https, at most ``MAX_DOWNLOAD_BYTES``."""
    if urllib.parse.urlsplit(url).scheme != "https":
        raise ValueError(f"not an https URL: {url}")
    opener = urllib.request.build_opener(_HttpsOnlyRedirects)
    with opener.open(url, timeout=DOWNLOAD_TIMEOUT_S) as response:
        data: bytes = response.read(MAX_DOWNLOAD_BYTES + 1)
    if len(data) > MAX_DOWNLOAD_BYTES:
        raise ValueError(f"{url} is larger than {MAX_DOWNLOAD_BYTES} bytes")
    return data


def _member(archive: bytes, name: str, archive_name: str) -> bytes:
    """The one regular file ``name`` in a .tar.gz or .zip. Raises ValueError."""
    if not core.safe_relative(name):
        raise ValueError(f"refused the unsafe archive path {name!r}")
    if archive_name.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(archive)) as z:
            info = z.getinfo(name)
            if info.is_dir() or info.file_size > MAX_DOWNLOAD_BYTES:
                raise ValueError(f"{name} is not a file of a sensible size")
            return z.read(info)
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as t:
        tar_info = t.getmember(name)
        stream = t.extractfile(tar_info) if tar_info.isreg() else None
        if stream is None or tar_info.size > MAX_DOWNLOAD_BYTES:
            raise ValueError(f"{name} is not a regular file of a sensible size")
        return stream.read()


def _sidecar(dest: Path) -> Path:
    """``<uv>.sha256``: two lines, the digest of the archive ``dest`` was
    extracted from and the digest of ``dest`` itself, written after a verified
    extract (here and by the plugin's ``bin/camkit``)."""
    return dest.with_name(f"{dest.name}.sha256")


def _have_uv(step: core.Download) -> bool:
    """``dest`` is the binary the pinned archive held, unchanged since."""
    dest = Path(step.dest)
    try:
        lines = _sidecar(dest).read_text().split()
        binary = hashlib.sha256(dest.read_bytes()).hexdigest()
    except OSError:
        return False
    return lines == [step.sha256, binary]


def _install_uv(step: core.Download, fetch: Fetch) -> Result | None:
    if _have_uv(step):
        return None
    try:
        archive = fetch(step.url)
    except (OSError, ValueError, http.client.HTTPException) as e:
        return Result(
            "download_failed",
            f"Couldn't download uv from {step.url}: {e}. Check the internet "
            "connection and try again.",
            step.name,
        )
    digest = hashlib.sha256(archive).hexdigest()
    if digest != step.sha256:
        return Result(
            "digest_mismatch",
            f"The uv download has SHA-256 {digest}, not the pinned {step.sha256}; "
            "nothing was installed.",
            step.name,
        )
    archive_name = step.url.rsplit("/", 1)[-1]
    try:
        binary = _member(archive, step.member, archive_name)
    except (KeyError, ValueError, OSError, tarfile.TarError, zipfile.BadZipFile) as e:
        return Result(
            "extract_failed", f"Couldn't unpack uv from {archive_name}: {e}", step.name
        )
    dest = Path(step.dest)
    tmp = dest.with_name(f".{dest.name}.incoming")
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(binary)
        tmp.chmod(0o755)
        _sidecar(dest).unlink(missing_ok=True)
        os.replace(tmp, dest)
        binary_sha = hashlib.sha256(binary).hexdigest()
        _sidecar(dest).write_text(f"{step.sha256}\n{binary_sha}\n")
    except OSError as e:
        tmp.unlink(missing_ok=True)
        return Result("io_failed", f"Couldn't write {dest}: {e}", step.name)
    return None


# -- the other actions ---------------------------------------------------------------


def _copy_project(step: core.CopyProject) -> Result | None:
    source, staging, final = Path(step.source), Path(step.staging), Path(step.final)
    try:
        final.parent.mkdir(parents=True, exist_ok=True)
        shutil.rmtree(staging, ignore_errors=True)
        shutil.copytree(source, staging)
        if final.exists():
            shutil.rmtree(final)
        staging.rename(final)
    except OSError as e:
        return Result("io_failed", f"Couldn't copy {source} to {final}: {e}", step.name)
    return None


def _check_wheel(step: core.CheckWheel) -> Result | None:
    path = Path(step.path)
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as e:
        return Result("io_failed", f"Couldn't read {path}: {e}", step.name)
    if digest != step.sha256:
        return Result(
            "digest_mismatch",
            f"The kit wheel {path} does not match bundle.json; get a fresh copy "
            "of the add-in folder.",
            step.name,
        )
    return None


def _no_window() -> int:
    """Keep a console window from flashing up for each command on Windows."""
    if sys.platform == "win32":
        return subprocess.CREATE_NO_WINDOW
    return 0


def _run_step(
    step: core.Step, env: Mapping[str, str], log: io.BufferedWriter, log_path: Path
) -> Result | None:
    log.write(f"\n== {step.name}: {' '.join(step.argv)}\n".encode())
    log.flush()
    try:
        proc = subprocess.run(
            step.argv,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=STEP_TIMEOUT_S,
            check=False,
            creationflags=_no_window(),
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        log.write(f"== {step.name} did not run: {e}\n".encode())
        return Result(
            "step_failed",
            f"{step.say} failed: {e}. The details are in {log_path}.",
            step.name,
        )
    log.write(f"== {step.name} exited {proc.returncode}\n".encode())
    if proc.returncode != 0:
        return Result(
            "step_failed",
            f"{step.say} failed (exit {proc.returncode}). The details are in "
            f"{log_path}.",
            step.name,
            proc.returncode,
        )
    return None


def _stale(lock: Path) -> bool:
    try:
        if time.time() - lock.stat().st_mtime > LOCK_STALE_S:
            return True
        pid = (lock / "pid").read_text().strip()
    except OSError:
        return False
    if sys.platform == "win32" or not pid.isdigit():
        return False  # on Windows, os.kill(pid, 0) sends CTRL_C_EVENT
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def _take_lock(lock: Path) -> Result | None:
    """mkdir ``lock`` with this process's pid, replacing a stale one."""
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
        for _attempt in range(2):
            try:
                lock.mkdir()
            except FileExistsError:
                if not _stale(lock):
                    break
                shutil.rmtree(lock, ignore_errors=True)
                continue
            (lock / "pid").write_text(f"{os.getpid()}\n")
            return None
    except OSError as e:
        return Result("io_failed", f"Couldn't create {lock}: {e}")
    return Result("setup_running", SETUP_RUNNING)


def run(
    plan: core.Plan,
    report: Callable[[str], None],
    log_path: Path | None = None,
    *,
    fetch: Fetch = https_fetch,
    environ: Mapping[str, str] | None = None,
    lock_held: bool = False,
) -> Result:
    """Run every action of ``plan`` in order; stop at the first failure.

    ``report`` gets each action's few words before it starts. The log is
    appended to, never truncated. Holds ``<kit root>/setup.lock`` throughout;
    ``lock_held``: the caller (``bin/camkit``) holds it, and the lock's pid
    becomes this process's, the one doing the work.
    """
    lock = Path(plan.kit_root) / "setup.lock"
    if lock_held and not lock.is_dir():
        return Result(
            "setup_running",
            f"The setup lock {lock} is gone, so another setup may have started; "
            "try again in a minute.",
        )
    if lock_held:
        try:
            (lock / "pid").write_text(f"{os.getpid()}\n")
        except OSError as e:
            return Result("io_failed", f"Couldn't write {lock / 'pid'}: {e}")
    elif (busy := _take_lock(lock)) is not None:
        return busy
    try:
        return _run_actions(plan, report, log_path, fetch, environ)
    finally:
        if not lock_held:
            shutil.rmtree(lock, ignore_errors=True)


def _run_actions(
    plan: core.Plan,
    report: Callable[[str], None],
    log_path: Path | None,
    fetch: Fetch,
    environ: Mapping[str, str] | None,
) -> Result:
    log_path = Path(plan.log_path) if log_path is None else log_path
    env = plan.environment(os.environ if environ is None else environ)
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log = log_path.open("ab")
    except OSError as e:
        return Result("io_failed", f"Couldn't open the log {log_path}: {e}")
    with log:
        log.write(f"== Toolpath CAM Kit {plan.version} setup\n".encode())
        for action in plan.actions:
            report(action.say)
            if isinstance(action, core.Download):
                failed = _install_uv(action, fetch)
            elif isinstance(action, core.CopyProject):
                failed = _copy_project(action)
            elif isinstance(action, core.CheckWheel):
                failed = _check_wheel(action)
            else:
                failed = _run_step(action, env, log, log_path)
            if failed is not None:
                log.write(f"== {failed.step}: {failed.message}\n".encode())
                return replace(failed, log_path=log_path)
        log.write(b"== done\n")
    return Result(
        "ok", f"Toolpath CAM Kit {plan.version} is set up.", log_path=log_path
    )


# -- script ---------------------------------------------------------------------


def _say(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def main(
    argv: Sequence[str] | None = None,
    *,
    fetch: Fetch = https_fetch,
    sys_platform: str | None = None,
    machine: str | None = None,
) -> int:
    """Set the kit up from an add-in folder; see the module docstring."""
    p = argparse.ArgumentParser(prog="bootstrap.py", description=main.__doc__)
    p.add_argument("--folder", type=Path, required=True, help="ToolpathCAMKit folder")
    p.add_argument("--mode", choices=("plugin", "addin"), required=True)
    p.add_argument(
        "--root", type=Path, help="kit root (default: CAMKIT_HOME or the usual)"
    )
    p.add_argument("--claude-skills-dir", type=Path)
    p.add_argument("--codex-skills-dir", type=Path)
    p.add_argument("--addins-dir", type=Path)
    p.add_argument(
        "--lock-held", action="store_true", help="the caller holds setup.lock"
    )
    args = p.parse_args(argv)
    dirs = (args.claude_skills_dir, args.codex_skills_dir, args.addins_dir)
    skill_dirs = None
    if any(d is not None for d in dirs):
        skill_dirs = core.SkillDirs(*(None if d is None else d.resolve() for d in dirs))
    prepared = prepare(
        args.folder.resolve(),
        args.root or usual_kit_root(),
        skill_dirs=skill_dirs,
        mode=args.mode,
        sys_platform=sys_platform,
        machine=machine,
    )
    if isinstance(prepared, Result):
        _say(prepared.message)
        return 1
    state, plan = prepared.state, prepared.plan
    _say(state.message)
    if state.name in ("ready", "folder_outdated"):
        return 0
    if plan is None or state.name not in ("needed", "upgrade"):
        return 1
    result = run(plan, _say, fetch=fetch, lock_held=args.lock_held)
    _say(result.message)
    if not result.ok and result.log_path and str(result.log_path) not in result.message:
        _say(f"The details are in {result.log_path}.")
    return 0 if result.ok else 1


if __name__ == "__main__" and not __package__:
    # Run as a script: -I leaves this folder off sys.path, so import the
    # package from the add-in folder and run its copy of this module.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from camkit_host.bootstrap import main as package_main

    raise SystemExit(package_main())
