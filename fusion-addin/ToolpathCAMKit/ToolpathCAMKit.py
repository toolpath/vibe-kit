"""Toolpath CAM Kit add-in. Fusion calls ``run`` when it loads the add-in and
``stop`` when it unloads it; both delegate to ``camkit_host.lifecycle``.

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


def _package() -> str:
    """The add-in's package name, registering one if Fusion gave none.

    Fusion 2706.1.17 on macOS loads this file as a top-level module with no
    ``__package__``, so the host package and upstream's relative imports have
    no parent. Register the add-in folder as a package under a private name
    (Fusion may already hold this file as ``sys.modules["ToolpathCAMKit"]``).
    """
    if __package__:
        return __package__
    folder = Path(__file__).resolve().parent
    name = "toolpath_camkit_addin"
    existing = sys.modules.get(name)
    if existing is not None and list(getattr(existing, "__path__", [])) == [
        str(folder)
    ]:
        return name
    spec = importlib.machinery.ModuleSpec(name, None, is_package=True)
    spec.submodule_search_locations = [str(folder)]
    package = importlib.util.module_from_spec(spec)
    sys.modules[name] = package
    return name


def _lifecycle() -> ModuleType:
    return importlib.import_module(f"{_package()}.camkit_host.lifecycle")


def run(context: object) -> None:
    try:
        started = _lifecycle().start()
        _record("start ok" if started else "start refused (see Text Commands)")
    except Exception:
        context_note = f"__name__={__name__!r} __package__={__package__!r}\n"
        _record("start failed", context_note + traceback.format_exc())


def stop(context: object) -> None:
    try:
        _lifecycle().stop()
        _record("stop ok", create=False)
    except Exception:
        _record("stop failed", traceback.format_exc(), create=False)
