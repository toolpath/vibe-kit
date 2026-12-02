"""Toolpath CAM Kit add-in. Fusion calls ``run`` when it loads the add-in and
``stop`` when it unloads it; both delegate to ``camkit_host.lifecycle`` (the
bridge), ``camkit_host.kit_ui`` (the setup prompt and toolbar) and
``camkit_host.chat.chat_ui`` (the chat palette and its Chat button).

Fusion shows add-in errors only in its Text Commands panel, so start and stop
failures are also appended to ``<kit root>/runtime/addin.log`` for ``camkit
doctor``. That path is computed here without importing the host package, so an
import failure is recorded too.
"""

import datetime
import importlib
import importlib.machinery
import importlib.util
import os
import sys
import traceback
from pathlib import Path
from types import ModuleType

_LOG_LIMIT_BYTES = 256 * 1024


def _log_path(platform: str = sys.platform) -> Path:
    # Same kit root as camkit.paths and camkit_host.discovery (a test keeps them equal).
    override = os.environ.get("CAMKIT_HOME")
    if override:
        root = Path(override)
    elif platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        root = Path(base) / "Toolpath" / "CAMKit"
    elif platform == "darwin":
        root = Path.home() / "Library" / "Application Support" / "Toolpath" / "CAMKit"
    else:
        data = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
        root = Path(data) / "toolpath-camkit"
    return root / "runtime" / "addin.log"


def _record(event: str, detail: str = "", *, create: bool = True) -> None:
    """Append one event to the add-in log. Never raises.

    ``create=False`` skips the write when the runtime folder is gone: the kit
    was uninstalled while Fusion still had the add-in loaded.
    """
    try:
        path = _log_path()
        if not create and not path.parent.is_dir():
            return
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > _LOG_LIMIT_BYTES:
            path.replace(path.with_suffix(".log.1"))
        stamp = datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")
        with path.open("a", encoding="utf-8") as stream:
            stream.write(f"{stamp} {event}\n{detail}")
    except Exception:
        pass


_PRIVATE_PACKAGE = "toolpath_camkit_addin"


def _forget_private_package() -> None:
    """Drop the private package and every module under it from ``sys.modules``.

    Fusion's interpreter lives for the whole session and cannot purge a
    package name it does not know about, so after an upgrade "stop and run"
    would keep serving the old host code.
    """
    prefix = _PRIVATE_PACKAGE + "."
    for key in [
        k for k in sys.modules if k == _PRIVATE_PACKAGE or k.startswith(prefix)
    ]:
        del sys.modules[key]


def _package(*, fresh: bool) -> str:
    """The add-in's package name, registering one if Fusion gave none.

    Fusion 2706.1.17 on macOS loads this file as a top-level module with no
    ``__package__``, so the host package and upstream's relative imports have
    no parent. Register the add-in folder as a package under a private name
    (Fusion may already hold this file as ``sys.modules["ToolpathCAMKit"]``).
    ``fresh`` drops an earlier registration and its modules first, so ``run``
    imports the code on disk; ``stop`` reuses the running one.
    """
    if __package__:
        return __package__
    folder = Path(__file__).resolve().parent
    name = _PRIVATE_PACKAGE
    existing = sys.modules.get(name)
    if (
        not fresh
        and existing is not None
        and list(getattr(existing, "__path__", [])) == [str(folder)]
    ):
        return name
    _forget_private_package()
    spec = importlib.machinery.ModuleSpec(name, None, is_package=True)
    spec.submodule_search_locations = [str(folder)]
    package = importlib.util.module_from_spec(spec)
    sys.modules[name] = package
    return name


def _lifecycle(*, fresh: bool) -> ModuleType:
    return importlib.import_module(f"{_package(fresh=fresh)}.camkit_host.lifecycle")


def _loaded(module: str) -> ModuleType | None:
    return sys.modules.get(f"{__package__ or _PRIVATE_PACKAGE}.camkit_host.{module}")


def _stop_ui() -> None:
    """Remove the loaded chat (palette, Chat button, a running turn), then the
    setup UI (toolbar, handlers). Never raises."""
    for module, what in (("chat.chat_ui", "chat"), ("kit_ui", "kit ui")):
        ui = _loaded(module)
        if ui is not None:
            try:
                ui.stop()
            except Exception:
                _record(f"{what} stop failed", traceback.format_exc(), create=False)


def _other_copy() -> bool:
    """Another copy of the add-in is installed for Fusion, so this one must not
    start a bridge. Any failure to tell counts as no: the bridge starts."""
    try:
        package = _package(fresh=False)
        bootstrap = importlib.import_module(f"{package}.camkit_host.bootstrap")
        discovery = importlib.import_module(f"{package}.camkit_host.discovery")
        folder = Path(__file__).resolve().parent
        outcome = bootstrap.prepare(folder, discovery.kit_root())
        return bool(outcome.state.name == "other_copy")
    except Exception:
        return False


def _start_ui() -> None:
    """The setup prompt and toolbar. A failure here is recorded and never
    stops the add-in: the bridge, if any, is already running."""
    try:
        ui = importlib.import_module(f"{_package(fresh=False)}.camkit_host.kit_ui")
        ui.start(Path(__file__).resolve().parent, _record)
    except Exception:
        _record("kit ui start failed", traceback.format_exc())


def _start_chat() -> None:
    """The chat palette and its Chat button, after the toolbar it joins. A
    failure here is recorded and never stops the add-in."""
    try:
        package = _package(fresh=False)
        chat = importlib.import_module(f"{package}.camkit_host.chat.chat_ui")
        chat.start(Path(__file__).resolve().parent, _record)
    except Exception:
        _record("chat start failed", traceback.format_exc())


def _stop_running() -> None:
    """Stop a host the loaded lifecycle still runs before ``run`` loads afresh:
    otherwise a ``run`` with no ``stop`` before it (or after a failed one)
    starts a second server beside it, and every command must choose."""
    _stop_ui()
    old = _loaded("lifecycle")
    if old is not None and getattr(old, "_running", None) is not None:
        try:
            old.stop()
        except Exception:
            _record("stop before run failed", traceback.format_exc())


def run(context: object) -> None:
    other_copy = False
    try:
        _stop_running()
        lifecycle = _lifecycle(fresh=True)
        other_copy = _other_copy()
        if other_copy:  # kit_ui says so; Status still works
            _record("start skipped: another copy is installed")
        else:
            started = lifecycle.start()
            _record("start ok" if started else "start refused (see Text Commands)")
    except Exception:
        context_note = f"__name__={__name__!r} __package__={__package__!r}\n"
        _record("start failed", context_note + traceback.format_exc())
    _start_ui()
    if not other_copy:
        _start_chat()


def stop(context: object) -> None:
    _stop_ui()
    try:
        _lifecycle(fresh=False).stop()
        _record("stop ok", create=False)
    except Exception:
        _record("stop failed", traceback.format_exc(), create=False)
    finally:
        if not __package__:
            _forget_private_package()
