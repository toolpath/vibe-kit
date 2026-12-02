"""The ``camkit`` command line.

    camkit context [--instance UUID] [--json]
    camkit doctor [--json]
    camkit fusion start [--wait S] [--json]
    camkit api search TEXT... [--limit N] [--json]
    camkit api show NAME [--json]
    camkit install-skills [--claude-skills-dir D] [--codex-skills-dir D] [--yes] [--json]
    camkit install-skills --from-plugin [--yes] [--json]
    camkit workspace --document HANDLE [--json]
    camkit run [--document HANDLE] [--save-as NAME.py] (SCRIPT | -) [ARGS...]
    camkit auth set | clear | status
    camkit repair [--json]
    camkit uninstall [--yes] [--remove-credentials] [--json]
    camkit version [--json]

With ``--json`` a command writes exactly one UTF-8 JSON object to stdout:
``{"ok": true, "data": {...}}`` or ``{"ok": false, "error": {"code", "message",
"choices"}}``. Exit status is 0 on success, 2 for invalid input and 1 for other
failures. ``run`` exits with the script's own status.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import importlib.metadata
import json
import os
import platform
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn, Protocol

import httpx

from camkit import __version__, paths
from camkit.errors import (
    AuthError,
    CamKitError,
    EngineError,
    FusionError,
    InvalidInput,
)
from camkit.fusion import DocumentContext, Fusion, split_document_handle
from camkit.fusion._discovery import (
    filesystem_denied,
    loopback_denied,
    probe,
    read_records,
)

if TYPE_CHECKING:
    from camkit.engine.records import KeyIdentity
    from camkit.install import Env

PROG = "camkit"
LOG_TAIL_LINES = 20
ENGINE_CHECK_TIMEOUT_S = 15.0

type Data = Mapping[str, object]


@dataclass(frozen=True, slots=True)
class Outcome:
    """A command's JSON ``data`` and its plain-text rendering."""

    data: Data
    text: str
    exit_code: int = 0


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise InvalidInput("invalid_arguments", f"{self.prog}: {message}")


# --------------------------------------------------------------------------
# Output


def _write_json(value: object) -> None:
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n"
    sys.stdout.flush()
    sys.stdout.buffer.write(data.encode("utf-8"))
    sys.stdout.buffer.flush()


def _error_json(e: CamKitError) -> dict[str, object]:
    return {
        "ok": False,
        "error": {
            "code": e.code,
            "message": e.message,
            "choices": [dict(c) for c in e.choices],
        },
    }


def _print_error(e: CamKitError) -> None:
    print(f"error [{e.code}]: {e.message}", file=sys.stderr)
    for choice in e.choices:
        row = ", ".join(f"{k}={v}" for k, v in choice.items())
        print(f"  - {row}", file=sys.stderr)


# --------------------------------------------------------------------------
# Sandbox and permission diagnosis


def _host_port(url: httpx.URL) -> str:
    return f"{url.host}:{url.port}" if url.port else str(url.host)


def denied(exc: BaseException) -> CamKitError | None:
    """Map a permission failure anywhere in ``exc``'s chain to the denied resource."""
    seen: set[int] = set()
    current: BaseException | None = exc
    url: httpx.URL | None = None
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, httpx.RequestError):
            with contextlib.suppress(RuntimeError):
                url = current.request.url
        if isinstance(current, OSError) and current.errno in (
            errno.EPERM,
            errno.EACCES,
        ):
            if current.filename is not None:
                return filesystem_denied(str(current.filename))
            if url is not None:
                return loopback_denied(_host_port(url))
        current = current.__cause__ or current.__context__
    return None


def connect(instance: str | None) -> contextlib.AbstractContextManager[Fusion]:
    """``Fusion.connect``. Discovery itself reports sandbox denials as
    ``filesystem_denied`` and ``loopback_denied``, naming the resource."""
    return Fusion.connect(instance)


def _instance_of(handle: str) -> str:
    return split_document_handle(handle)[0]


# --------------------------------------------------------------------------
# context


def context_data(fusion: Fusion, ctx: DocumentContext) -> dict[str, object]:
    data_file = ctx.document.data_file
    return {
        "instance": ctx.instance_id,
        "fusion_build": fusion.hello.fusion_build,
        "document": ctx.handle,
        "name": ctx.document.name,
        "is_saved": ctx.document.is_saved,
        "is_modified": ctx.document.is_modified,
        "document_id": None if data_file is None else data_file.id,
        "version_id": None if data_file is None else data_file.version_id,
        "version_number": None if data_file is None else data_file.version_number,
        "has_cam": ctx.has_cam,
        "selection": {
            "count": ctx.selection.count,
            "occurrence_paths": list(ctx.selection.occurrence_paths),
            "truncated": ctx.selection.truncated,
        },
        "default_target": ctx.default_target,
        "default_reason": ctx.default_reason,
        "targets": [
            {
                "occurrence_path": t.occurrence_path,
                "component": t.component_name,
                "body": t.body_name,
            }
            for t in ctx.targets
        ],
        "targets_total": ctx.targets.total,
        "targets_truncated": ctx.targets.truncated,
    }


def cmd_context(args: argparse.Namespace) -> Outcome:
    instance: str | None = args.instance
    with connect(instance) as fusion:
        ctx = fusion.context()
        data = context_data(fusion, ctx)
    text = f"{ctx.summary()}\ndocument handle: {ctx.handle}"
    return Outcome(data, text)


# --------------------------------------------------------------------------
# workspace


def cmd_workspace(args: argparse.Namespace) -> Outcome:
    from camkit.workspace.resolver import resolve_active

    handle: str = args.document
    with connect(_instance_of(handle)) as fusion:
        _, info, _ = resolve_active(fusion, handle)
    verb = "created" if info.created else "resumed"
    text = f"{verb} workspace {info.workspace_id}\n{info.path}"
    return Outcome(info.to_json(), text)


# --------------------------------------------------------------------------
# run


def _script_path(script: str) -> Path:
    """Resolve a script path against the caller's directory, before any chdir."""
    path = Path(script).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    path = path.resolve()
    if not path.is_file():
        raise InvalidInput("script_not_found", f"No script at {path}")
    return path


def _exit_status(code: int) -> int:
    return 128 - code if code < 0 else code


def script_argv(path: Path | None, args: Sequence[str]) -> list[str]:
    """The kit interpreter running ``path`` (stdin when None) with ``args``.

    ``-E -s`` ignore ``PYTHON*`` variables and user site-packages, as the
    launcher's ``-I`` does for the CLI itself. A script read from stdin also
    gets ``-P``, so the caller's folder (any project) can't shadow an import;
    a script file keeps its own folder importable.
    """
    flags = ["-E", "-s"] if path is not None else ["-E", "-s", "-P"]
    return [sys.executable, *flags, "-" if path is None else str(path), *args]


def cmd_run(args: argparse.Namespace) -> int:
    from camkit.workspace import DOCUMENT_ENV
    from camkit.workspace.recipes import check_basename, save_recipe
    from camkit.workspace.resolver import resolve_active

    script: str = args.script
    handle: str | None = args.document
    save_as: str | None = args.save_as
    if save_as is not None:
        if script != "-":
            raise InvalidInput(
                "invalid_arguments", "--save-as stores a script read from stdin (-)"
            )
        if handle is None:
            raise InvalidInput(
                "invalid_arguments",
                "--save-as stores the recipe in the job workspace; pass --document",
            )
        check_basename(save_as)
    path = None if script == "-" else _script_path(script)
    body = sys.stdin.buffer.read() if script == "-" else None
    env = dict(os.environ)
    cwd: Path | None = None
    if handle is not None:
        with connect(_instance_of(handle)) as fusion:
            _, info, _ = resolve_active(fusion, handle)
        env[DOCUMENT_ENV] = handle
        cwd = info.path
        if save_as is not None and body is not None:
            path = save_recipe(info.recipes, body, save_as)
            body = None
            print(f"saved recipe: {path}", file=sys.stderr, flush=True)
    argv = script_argv(path, args.args)
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        done = subprocess.run(argv, cwd=cwd, env=env, input=body, check=False)
    except KeyboardInterrupt:
        return 130
    return _exit_status(done.returncode)


# --------------------------------------------------------------------------
# doctor


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    status: str  # ok | warn | fail
    detail: str
    data: Data

    def to_json(self) -> dict[str, object]:
        return {
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
            **dict(self.data),
        }


def _sdk_version() -> str | None:
    try:
        return importlib.metadata.version("toolpath")
    except importlib.metadata.PackageNotFoundError:
        return None


def _check_runtime() -> Check:
    sdk = _sdk_version()
    data = {
        "camkit": __version__,
        "python": platform.python_version(),
        "executable": sys.executable,
        "sdk": sdk,
        "kit_root": str(paths.kit_root()),
    }
    if sdk is None:
        return Check("runtime", "fail", "the toolpath SDK is not installed", data)
    return Check(
        "runtime",
        "ok",
        f"camkit {__version__}, Python {platform.python_version()}, SDK {sdk}",
        data,
    )


def _install_env(
    out: Callable[[str], None] = lambda _line: None,
    self_check: Callable[[Path, str, str], None] = lambda _python, _version, _py: None,
) -> Env:
    from camkit import install
    from camkit.install.layout import Layout

    return install.Env(
        layout=Layout(paths.kit_root(), sys.platform),
        home=Path.home(),
        environ=dict(os.environ),
        out=out,
        self_check=self_check,
    )


def _check_install() -> Check:
    try:
        from camkit import install

        state = install.status(_install_env())
    except ImportError:
        return Check("install", "warn", "installer not available in this build", {})
    except Exception as e:  # the installer is optional for doctor
        return Check(
            "install", "warn", f"install status unreadable ({type(e).__name__})", {}
        )
    installed = state.get("installed") is True
    detail = (
        f"installed {state.get('version')} at {state.get('root')}"
        if installed
        else "not installed (running from a source checkout)"
    )
    addin = state.get("addin")
    if isinstance(addin, dict) and addin.get("pending") is True:
        detail += (
            "; Fusion's add-in is not installed yet: start Fusion once, then run "
            "'camkit repair'"
        )
        return Check("install", "warn", detail, {"state": state})
    return Check("install", "ok" if installed else "warn", detail, {"state": state})


def _log_tail(path: Path, lines: int = LOG_TAIL_LINES) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return text.splitlines()[-lines:]


def _check_fusion() -> Check:
    runtime = paths.runtime_dir()
    try:
        return _check_fusion_records(runtime)
    except FusionError as e:
        if e.code not in ("loopback_denied", "filesystem_denied"):
            raise
        return Check("fusion", "fail", e.message, {"code": e.code})


def _check_fusion_records(runtime: Path) -> Check:
    records = read_records(runtime)
    live: list[dict[str, object]] = []
    from camkit.fusion._constants import PROTOCOL_MAJOR

    incompatible = 0
    for record in records:
        hello = probe(record)
        if hello is None:
            continue
        compatible = hello.protocol_major == PROTOCOL_MAJOR
        incompatible += 0 if compatible else 1
        live.append(
            {
                "instance": hello.instance_id,
                "fusion_build": hello.fusion_build,
                "addin_version": hello.addin_version,
                "protocol": f"{hello.protocol_major}.{hello.protocol_minor}",
                "compatible": compatible,
                "python": hello.python,
                "capabilities": len(hello.capabilities),
                "dev": hello.dev,
                "addin_path": hello.addin_path,
            }
        )
    data: dict[str, object] = {
        "runtime_dir": str(runtime),
        "records": len(records),
        "instances": live,
    }
    log = paths.kit_root() / "runtime" / "addin.log"
    tail = _log_tail(log)
    if tail:
        data["addin_log"] = str(log)
        data["addin_log_tail"] = tail
    if any(i["compatible"] is True for i in live):
        n = sum(1 for i in live if i["compatible"] is True)
        return Check("fusion", "ok", f"{n} compatible add-in instance(s)", data)
    if incompatible:
        detail = "the running add-in speaks another protocol major; update the kit"
    elif records:
        detail = "discovery records exist but no add-in answered; restart the add-in"
    else:
        detail = "no running add-in found; start Fusion and the Toolpath CAM Kit add-in"
    return Check("fusion", "fail", detail, data)


class EngineSession(Protocol):
    """What doctor needs from an Engine session."""

    @property
    def api_origin(self) -> str: ...

    def identity(self) -> KeyIdentity: ...

    def close(self) -> None: ...


def _open_engine() -> EngineSession:
    from camkit.engine import Engine

    return Engine.open(timeout_s=ENGINE_CHECK_TIMEOUT_S)


engine_opener: Callable[[], EngineSession] = _open_engine
"""Opens the session doctor validates the key with (a test hook)."""


def _check_engine() -> Check:
    """Engine key status and API origin. Never prints key, key id or org id."""
    from camkit.engine import resolve_api_key, resolve_base_url
    from camkit.engine.engine import _origin

    source = (
        "environment" if os.environ.get("TOOLPATH_API_KEY", "").strip() else "keychain"
    )
    try:
        resolve_api_key()
    except EngineError as e:
        try:
            origin = _origin(resolve_base_url())
        except InvalidInput as bad:
            return Check("engine", "fail", bad.message, {"code": bad.code})
        return Check(
            "engine",
            "warn",
            f"{e.message}. Local Fusion questions work without a key.",
            {"key": "missing", "api_origin": origin, "code": e.code},
        )
    try:
        session = engine_opener()
    except InvalidInput as e:  # TOOLPATH_API_URL is not an http(s) URL
        return Check("engine", "fail", e.message, {"code": e.code})
    origin = session.api_origin
    try:
        session.identity()
    except EngineError as e:
        key = (
            "expired"
            if e.code == "expired_api_key"
            else "refused"
            if isinstance(e, AuthError)
            else "unchecked"
        )
        return Check(
            "engine",
            "fail",
            f"{e.message} ({origin})",
            # Not "status": that key is the check's own ok/warn/fail.
            {
                "key": key,
                "key_source": source,
                "api_origin": origin,
                "code": e.code,
                "http_status": e.status,
            },
        )
    finally:
        session.close()
    return Check(
        "engine",
        "ok",
        f"key valid at {origin} (DFM access is checked by the first analysis)",
        {"key": "valid", "key_source": source, "api_origin": origin},
    )


def _confirm_install(install: Check, fusion: Check) -> tuple[Check, Check]:
    """Match the running add-in to the installed release.

    Only the installed release add-in confirms a pending setup, which prunes
    the release kept for rollback: a release (not development) add-in of the
    installed version, loaded from the folder setup installed it to. Any
    other running version means Fusion still runs the previous add-in; an
    answer that cannot be matched to the installed add-in confirms nothing.
    """
    state = install.data.get("state")
    if fusion.status != "ok" or not isinstance(state, dict) or not state["installed"]:
        return install, fusion
    version = state["version"]
    instances = fusion.data.get("instances")
    compatible = [
        i
        for i in (instances if isinstance(instances, list) else [])
        if isinstance(i, dict) and i.get("compatible") is True
    ]
    running = {str(i["addin_version"]) for i in compatible}
    if version not in running:
        detail = (
            f"Fusion runs add-in {', '.join(sorted(running))}, but {version} is "
            "installed. Restart Fusion, or stop and run ToolpathCAMKit in Utilities "
            "> Scripts and Add-Ins."
        )
        return install, Check("fusion", "warn", detail, fusion.data)
    if not state["pending_confirmation"]:
        return install, fusion
    addin = state.get("addin")
    installed_at = addin.get("path") if isinstance(addin, dict) else None
    release = [
        i
        for i in compatible
        if i.get("dev") is False
        and str(i["addin_version"]) == version
        and isinstance(installed_at, str)
        and _same_folder(i.get("addin_path"), installed_at)
    ]
    if not release:
        detail = (
            f"{install.detail}; not confirmed: the add-in that answered is not the "
            f"installed release add-in ({installed_at}). Restart Fusion and run "
            "doctor again."
        )
        return Check("install", "warn", detail, install.data), fusion
    from camkit import install as install_module

    try:
        env = _install_env()
        install_module.confirm(env, addin_version=str(release[0]["addin_version"]))
        state = install_module.status(env)
    except CamKitError as e:
        detail = (
            f"{install.detail}; confirming the Fusion handshake failed: {e.message}"
        )
        return Check("install", "warn", detail, install.data), fusion
    detail = f"{install.detail}; confirmed by Fusion add-in {version}"
    return Check("install", "ok", detail, {"state": state, "confirmed": True}), fusion


def _same_folder(reported: object, installed: str) -> bool:
    if not isinstance(reported, str) or not reported:
        return False
    if Path(reported) == Path(installed):
        return True
    try:
        return os.path.samefile(reported, installed)
    except OSError:
        return False


def _check_dev_addin(install: Check, fusion: Check) -> Check | None:
    """A development add-in (fixture modelling tools) answering a release install."""
    state = install.data.get("state")
    installed = isinstance(state, Mapping) and state.get("installed") is True
    instances = fusion.data.get("instances")
    dev = [
        i
        for i in (instances if isinstance(instances, list) else [])
        if isinstance(i, Mapping) and i.get("dev") is True
    ]
    if not (installed and dev):
        return None
    return Check(
        "addin",
        "warn",
        "development add-in loaded (fixture modelling tools available); reinstall the release "
        "add-in by running setup again from the release download (repair keeps "
        "files it did not install), then restart Fusion",
        {"instances": [str(i.get("instance")) for i in dev]},
    )


def cmd_doctor(args: argparse.Namespace) -> Outcome:
    install, fusion = _confirm_install(_check_install(), _check_fusion())
    dev = _check_dev_addin(install, fusion)
    checks = [
        _check_runtime(),
        install,
        fusion,
        *([] if dev is None else [dev]),
        _check_engine(),
    ]
    healthy = all(c.status != "fail" for c in checks)
    text = "\n".join(f"{c.status:<4} {c.name}: {c.detail}" for c in checks)
    for c in checks:
        tail = c.data.get("addin_log_tail")
        if c.status != "ok" and isinstance(tail, list) and tail:
            text += f"\n\nadd-in log ({c.data.get('addin_log')}):\n" + "\n".join(
                str(line) for line in tail
            )
    data = {"healthy": healthy, "checks": [c.to_json() for c in checks]}
    return Outcome(data, text)


# --------------------------------------------------------------------------
# fusion start


def cmd_fusion(args: argparse.Namespace) -> Outcome:
    """``camkit fusion start``: launch Fusion if needed, wait for the add-in."""
    from camkit.fusion import launch

    started = launch.start(wait_s=args.wait)
    data = {
        "instance": started.record.instance_id,
        "pid": started.record.pid,
        "fusion_build": started.hello.fusion_build,
        "addin_version": started.hello.addin_version,
        "launched": started.launched,
        "waited_s": started.waited_s,
    }
    verb = "started" if started.launched else "already running"
    text = (
        f"Fusion {started.hello.fusion_build} {verb}; add-in "
        f"{started.hello.addin_version} answers (instance {started.record.instance_id}, "
        f"after {started.waited_s:g} s). Run `camkit context` next."
    )
    return Outcome(data, text)


# --------------------------------------------------------------------------
# api


def _entry_json(entry: object) -> dict[str, object]:
    from camkit.fusion.apidefs import ApiClass, ApiMember

    if isinstance(entry, ApiMember):
        return {
            "name": entry.qualname,
            "kind": entry.kind,
            "signature": entry.signature,
            "returns": entry.returns,
            "settable": entry.writable,
            "doc": entry.doc,
        }
    if isinstance(entry, ApiClass):
        return {
            "name": entry.qualname,
            "kind": entry.kind,
            "bases": list(entry.bases),
            "doc": entry.doc,
            "members": [
                {"name": m.name, "kind": m.kind, "signature": m.signature}
                for m in sorted(entry.members.values(), key=lambda m: m.name)
            ],
        }
    return {}


def cmd_api(args: argparse.Namespace) -> Outcome:
    """``camkit api search|show``: Fusion's API from this build's definition
    files, and the kit helpers."""
    from camkit.fusion import apidefs

    index = apidefs.load()
    source = index.source
    where = {
        "build": None if source is None else source.build,
        "defs": None if source is None else str(source.path),
        "from": None if source is None else source.how,
    }
    if args.action == "search":
        text = " ".join(args.words)
        hits = index.search(text, args.limit)
        data = {
            **where,
            "query": text,
            "hits": [{**_entry_json(h.entry), "score": h.score} for h in hits],
        }
        lines = [h.entry.line()[:160] for h in hits] or ["no matches"]
        head = f"Fusion {where['build']} API, {len(hits)} match(es) for {text!r}:"
        return Outcome(data, "\n".join([head, *lines]))
    name = " ".join(args.words)
    found = index.show(name)
    entries = found if isinstance(found, list) else [found]
    data = {**where, "entries": [_entry_json(e) for e in entries]}
    return Outcome(data, apidefs.render(found, index))


# --------------------------------------------------------------------------
# install-skills


def cmd_install_skills(args: argparse.Namespace) -> Outcome:
    """Install or update the active release's skills for Claude Code and
    Codex; lists every target and asks first unless ``--yes``. With
    ``--from-plugin``, remove the kit's Claude Code skills instead (the
    plugin's ``camkit`` runs this once)."""
    from camkit import install

    if args.from_plugin:
        if args.claude_skills_dir or args.codex_skills_dir:
            raise InvalidInput(
                "invalid_arguments", "--from-plugin takes no skills folders."
            )
        if not args.yes and (args.json or not sys.stdin.isatty()):
            raise InvalidInput(
                "confirmation_required",
                "install-skills --from-plugin removes the kit's Claude Code skills "
                "and needs confirmation. Run it in a terminal to be asked, or pass "
                "--yes.",
            )
        question = "Remove the kit's Claude Code skills (the plugin has them)? [y/N] "
        if not args.yes and input(question).strip().lower() not in ("y", "yes"):
            return Outcome(
                {"messages": ["Nothing was changed."]}, "Nothing was changed."
            )
        lines = install.claude_skills_from_plugin(_install_env())
        return Outcome({"messages": lines}, "\n".join(lines))

    dirs: dict[str, Path] = {}
    for client, value in (
        ("claude", args.claude_skills_dir),
        ("codex", args.codex_skills_dir),
    ):
        if value is not None:
            path = Path(value)
            if not path.is_absolute():
                raise InvalidInput(
                    "invalid_skills_dir",
                    f"--{client}-skills-dir {value} is not absolute",
                )
            dirs[client] = path

    def approve(targets: list[str]) -> bool:
        if not args.json:
            print("install-skills writes only these folders:")
            for line in targets:
                print(f"  {line}")
        if args.yes:
            return True
        if args.json or not sys.stdin.isatty():
            raise InvalidInput(
                "confirmation_required",
                "install-skills writes to your agents' skills folders and needs "
                "confirmation. Run it in a terminal to be asked, or pass --yes. "
                "Targets: " + "; ".join(targets),
            )
        return input("Install these skills? [y/N] ").strip().lower() in ("y", "yes")

    lines = install.install_skills(_install_env(), dirs, approve=approve)
    return Outcome({"messages": lines}, "\n".join(lines))


# --------------------------------------------------------------------------
# auth and version


def cmd_auth(args: argparse.Namespace) -> int:
    try:
        from camkit import auth
    except ImportError as e:
        raise CamKitError(
            "auth_unavailable",
            "Key storage is not installed in this kit build yet. Set the "
            "TOOLPATH_API_KEY environment variable instead.",
        ) from e
    if args.action == "set":
        if not sys.stdin.isatty():
            # An agent's shell has no terminal: getpass would read stdin or
            # prompt on a terminal the agent can't see, and a key must never
            # be piped in from chat.
            raise InvalidInput(
                "terminal_required",
                "camkit auth set asks for the key with a hidden prompt. Run it "
                "yourself in a terminal, or set TOOLPATH_API_KEY.",
            )
        try:
            auth.prompt_and_set()
        except EOFError:
            raise InvalidInput("terminal_required", "No key was entered.") from None
    elif args.action == "status":
        print(auth.status_line())
    elif auth.clear_key():
        print("Removed the stored API key.")
    else:
        print("No stored API key.")
    return 0


# --------------------------------------------------------------------------
# repair and uninstall


class _Report:
    """What an install command says: shown as it happens, or kept for ``--json``."""

    def __init__(self, live: bool) -> None:
        self.lines: list[str] = []
        self._live = live

    def __call__(self, line: str) -> None:
        self.lines.append(line)
        if self._live:
            print(line, flush=True)


def cmd_repair(args: argparse.Namespace) -> Outcome:
    """Restore the kit's own files (launcher, add-in files, unedited skills).

    Same logic as ``python -m camkit.install repair``. Files you edited or
    added stay as they are.
    """
    from camkit.install import repair, run_self_check
    from camkit.install.installer import REPAIRED_PREFIX

    report = _Report(live=not args.json)
    unfixed = repair(_install_env(report, run_self_check))
    if unfixed:
        raise CamKitError("repair_incomplete", " ".join(unfixed))
    restored = [
        line.removeprefix(REPAIRED_PREFIX)
        for line in report.lines
        if line.startswith(REPAIRED_PREFIX)
    ]
    data = {"restored": restored, "messages": report.lines}
    return Outcome(data, "")


def _confirm_uninstall(args: argparse.Namespace) -> bool:
    if args.yes:
        return True
    if args.json or not sys.stdin.isatty():
        raise InvalidInput(
            "confirmation_required",
            "Uninstall removes the kit and needs confirmation. Run it in a "
            "terminal to be asked, or pass --yes.",
        )
    answer = input(
        f"Remove the Toolpath CAM Kit from {paths.kit_root()}? "
        "Your CAM jobs stay. [y/N] "
    )
    return answer.strip().lower() in ("y", "yes")


def cmd_uninstall(args: argparse.Namespace) -> Outcome:
    """Remove the launcher, the kit's unedited skills, the runtime and the add-in.

    Same logic as ``python -m camkit.install uninstall``. Workspaces, Fusion
    documents and edited skills stay. The stored API key stays unless
    ``--remove-credentials``.

    This runs from the release venv it deletes. On macOS and Linux that is
    safe: open files survive unlinking, and everything this command still
    needs after the delete is imported first. On Windows a running
    ``python.exe`` can't be deleted, so the installer reports the folders it
    couldn't remove, and this command exits 1 and lists them for deleting by
    hand. That Windows path hasn't been tested on Windows.
    """
    from camkit import install

    if not _confirm_uninstall(args):
        return Outcome({"uninstalled": False}, "Nothing was removed.")
    report = _Report(live=not args.json)
    leftovers = install.uninstall(
        _install_env(report), remove_credentials=args.remove_credentials
    )
    if leftovers:
        raise CamKitError("uninstall_incomplete", " ".join(leftovers))
    return Outcome({"uninstalled": True, "messages": report.lines}, "")


def cmd_version(args: argparse.Namespace) -> Outcome:
    data = {
        "version": __version__,
        "python": platform.python_version(),
        "sdk": _sdk_version(),
    }
    return Outcome(data, f"camkit {__version__}")


# --------------------------------------------------------------------------
# Entry point


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog=PROG,
        description="Toolpath CAM Kit",
        epilog="Environment: TOOLPATH_API_KEY overrides the stored API key; "
        "TOOLPATH_API_URL sets the Engine API base URL (default "
        "https://api.toolpath.com; `camkit doctor` shows its origin).",
    )
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)

    p = sub.add_parser("context", help="what is open in Fusion (no workspace)")
    p.add_argument("--instance", help="Fusion session UUID when several run")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("doctor", help="check installation, Fusion and Engine")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("fusion", help="start Fusion and wait for the kit add-in")
    p.add_argument("action", choices=("start",))
    p.add_argument(
        "--wait", type=float, default=240.0, help="seconds to wait (default 240)"
    )
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("api", help="search Fusion's API and the kit helpers")
    p.add_argument("action", choices=("search", "show"))
    p.add_argument("words", nargs="+", help="search words, or a name to show")
    p.add_argument("--limit", type=int, default=20, help="search results (max 100)")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser(
        "install-skills",
        help="install or update the kit's skills for Claude Code and Codex",
    )
    p.add_argument("--claude-skills-dir", help="Claude Code skills folder (absolute)")
    p.add_argument("--codex-skills-dir", help="Codex skills folder (absolute)")
    p.add_argument(
        "--from-plugin",
        action="store_true",
        help="remove the kit's Claude Code skills: the Claude Code plugin has them",
    )
    p.add_argument("--yes", "-y", action="store_true", help="don't ask to confirm")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("workspace", help="create or resume the document's workspace")
    p.add_argument("--document", required=True, help="handle from `camkit context`")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("run", help="run a Python script, optionally in the job")
    p.add_argument("--document", help="handle from `camkit context`")
    p.add_argument("--save-as", help="store the stdin script as recipes/<sha>/NAME.py")
    p.add_argument("script", help="script path, or - to read it from stdin")
    p.add_argument("args", nargs=argparse.REMAINDER, help="arguments for the script")

    p = sub.add_parser("auth", help="store, remove or show where the API key is from")
    p.add_argument("action", choices=("set", "clear", "status"))

    p = sub.add_parser(
        "repair", help="restore the kit's own files; keeps files you edited"
    )
    p.add_argument("--json", action="store_true")

    p = sub.add_parser(
        "uninstall",
        help="remove the kit; keeps your CAM jobs, Fusion documents and edited skills",
    )
    p.add_argument("--yes", "-y", action="store_true", help="don't ask to confirm")
    p.add_argument(
        "--remove-credentials",
        action="store_true",
        help="also remove the stored Toolpath API key (otherwise it stays)",
    )
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("version", help="print the kit version")
    p.add_argument("--json", action="store_true")
    return parser


_OUTCOMES: Mapping[str, Callable[[argparse.Namespace], Outcome]] = {
    "context": cmd_context,
    "doctor": cmd_doctor,
    "fusion": cmd_fusion,
    "api": cmd_api,
    "install-skills": cmd_install_skills,
    "workspace": cmd_workspace,
    "repair": cmd_repair,
    "uninstall": cmd_uninstall,
    "version": cmd_version,
}
_STATUS: Mapping[str, Callable[[argparse.Namespace], int]] = {
    "run": cmd_run,
    "auth": cmd_auth,
}


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI and return the process exit status."""
    raw = list(sys.argv[1:] if argv is None else argv)
    as_json = bool(raw) and raw[0] != "run" and "--json" in raw
    try:
        args = _parser().parse_args(raw)
        command: str = args.command
        if command in _STATUS:
            return _STATUS[command](args)
        outcome = _OUTCOMES[command](args)
    except CamKitError as e:
        failure = e
    except OSError as e:
        failure = denied(e) or CamKitError(
            "os_error", f"{type(e).__name__}: {e.strerror or e}"
        )
    except KeyboardInterrupt:
        return 130
    except Exception as e:  # report, in the requested format, instead of a trace
        failure = CamKitError("internal_error", f"{type(e).__name__}: {e}")
    else:
        if as_json:
            _write_json({"ok": True, "data": dict(outcome.data)})
        elif outcome.text:
            print(outcome.text)
        return outcome.exit_code
    if failure.code not in ("loopback_denied", "filesystem_denied"):
        failure = denied(failure) or failure
    if as_json:
        _write_json(_error_json(failure))
    else:
        _print_error(failure)
    return failure.exit_code


__all__ = ["denied", "main"]
