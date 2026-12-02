"""Add-in assembly: closure and digest checks, and the assembled artifact itself.

The artifact tests use the pinned upstream tarball from the assembly cache
(``build/cache``, filled by ``packaging/assemble_addin.py``) or
``CAMKIT_UPSTREAM_TARBALL``; they skip when neither is present, because tests
never use the network.
"""

from __future__ import annotations

import importlib
import importlib.util
import io
import json
import os
import shutil
import socket
import sys
import tarfile
from pathlib import Path
from types import ModuleType

import pytest
from fusion_fakes import PROJECT, addin_package, application

from camkit._json import JSONValue
from camkit.errors import FusionError, InvalidInput
from camkit.fusion import Fusion


def _assembler() -> ModuleType:
    name = "camkit_test_assemble_addin"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(
        name, PROJECT / "packaging" / "assemble_addin.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_closure_follows_function_local_imports_and_package_inits() -> None:
    files = {
        "pkg/__init__.py": b"",
        "pkg/a.py": b"from . import b\ndef f():\n    from .c import thing\n",
        "pkg/b.py": b"from ..lib import util\n",
        "pkg/c.py": b"thing = 1\n",
        "pkg/unused.py": b"",
        "lib/util/__init__.py": b"from .x import *\n",
        "lib/util/x.py": b"",
    }
    closure = _assembler().import_closure(files, ["pkg/a.py"])
    assert closure == set(files) - {"pkg/unused.py"}
    assert "pkg/__init__.py" not in _assembler().import_closure(
        files, ["pkg/a.py"], ["pkg/__init__.py"]
    )
    with pytest.raises(_assembler().AssemblyError):
        _assembler().import_closure(
            {"pkg/a.py": b"from .missing import x\n"}, ["pkg/a.py"]
        )


def _tarball(path: Path, prefix: str, files: dict[str, bytes]) -> None:
    with tarfile.open(path, "w:gz") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(f"{prefix}/{name}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))


def test_digest_mismatch_compares_content_to_the_pinned_tree(tmp_path: Path) -> None:
    asm = _assembler()
    files = {"a.py": b"x = 1\n"}
    sha = {"a.py": asm.sha256_bytes(files["a.py"])}
    up = asm.Upstream("u", "c", "0" * 64, "p", ("a.py",), (), sha, {}, {})
    same = tmp_path / "same.tar.gz"
    _tarball(same, "p", files)
    with pytest.raises(asm.AssemblyError, match="all 1 packaged files match"):
        asm.verify_tarball(up, same)
    changed = tmp_path / "changed.tar.gz"
    _tarball(changed, "p", {"a.py": b"x = 2\n"})
    with pytest.raises(asm.AssemblyError, match=r"changed \['a.py'\]"):
        asm.verify_tarball(up, changed)
    pinned = asm.Upstream(
        "u", "c", asm.sha256_file(same), "p", ("a.py",), (), sha, {}, {}
    )
    assert asm.verify_tarball(pinned, same) == files


def test_the_notices_name_the_chat_fonts_and_their_shipped_licenses() -> None:
    asm = _assembler()
    text = asm.notices(asm.load_upstream(), b"UPSTREAM\n").decode("utf-8")
    assert "Open Sans and Nunito" in text
    assert "SIL Open Font License 1.1" in text
    fonts = PROJECT / "fusion-addin/ToolpathCAMKit/camkit_host/chat/palette/fonts"
    for name in ("OpenSans-OFL.txt", "Nunito-OFL.txt"):
        assert name in text and (fonts / name).is_file()
    assert text.endswith("UPSTREAM\n")


def test_upstream_manifest_lists_the_registered_tools() -> None:
    asm = _assembler()
    up = asm.load_upstream()
    roots = {r.rsplit("/", 1)[-1].removesuffix(".py") for r in up.roots}
    source = (
        PROJECT / "fusion-addin/ToolpathCAMKit/camkit_host/registration.py"
    ).read_text()
    dev_roots = {r.rsplit("/", 1)[-1].removesuffix(".py") for r in up.dev_roots}

    def listed(name: str) -> set[str]:
        block = source.split(f"\n{name} = (", 1)[1].split(")", 1)[0]
        return {
            line.strip().strip('",')
            for line in block.splitlines()
            if line.strip() and not line.strip().startswith("#")
        }

    assert listed("UPSTREAM_TOOLS") == RELEASE_TOOLS - {
        t for t in RELEASE_TOOLS if t.startswith("kit_")
    }
    assert listed("UPSTREAM_TOOLS") <= roots
    assert listed("DEV_UPSTREAM_TOOLS") == dev_roots == DEV_TOOLS
    assert not dev_roots & roots and not set(up.dev_files) & set(up.files)
    assert (
        "commands/__init__.py" in up.replaced and "commands/__init__.py" not in up.files
    )


RELEASE_TOOLS = frozenset(
    {
        # kit_* handlers
        "kit_capture",
        "kit_context",
        "kit_exec_cleanup",
        "kit_exec_notes",
        "kit_exec_operation",
        "kit_exec_prepare",
        "kit_exec_toolpath_stats",
        "kit_faces",
        "kit_find_owned",
        "kit_mark_owned",
        "kit_operation_list",
        "kit_operation_read",
        "kit_post",
        "kit_probe",
        "kit_python",
        "kit_setup_create",
        "kit_setup_read",
        "kit_tool_libraries",
        "kit_tool_library",
        "kit_tool_library_import",
        # upstream
        "cam_activate_setup",
        "cam_create_operation",
        "cam_create_setup",
        "cam_edit_operation",
        "cam_edit_setup",
        "cam_edit_tools",
        "cam_generate",
        "cam_get",
        "cam_get_status",
        "cam_inspect_toolpaths",
        "cam_select_geometry",
        "doc_get",
        "doc_save",
        "sys_get_selection",
        "view_switch_workspace",
    }
)
"""Everything a release add-in serves: no upstream tool that writes or reads
arbitrary files (``design_export``, ``doc_insert_import``) and no modelling tool.
``kit_python`` runs any code as the user, so the session token is the boundary."""
DEV_TOOLS = frozenset(
    {
        "assembly_move",
        "doc_new",
        "doc_save_as",
        "model_create_component",
        "model_extrude",
        "sketch_add_geometry",
        "sketch_create",
    }
)
"""What a development build adds: the fixture's modelling tools (kit_python is
in every build; the old dev-only kit_dev_exec is gone)."""


def _cached_tarball() -> Path | None:
    override = os.environ.get("CAMKIT_UPSTREAM_TARBALL")
    if override:
        return Path(override)
    asm = _assembler()
    cached = (
        PROJECT
        / "build"
        / "cache"
        / f"fusion-essentials-{asm.load_upstream().commit}.tar.gz"
    )
    return cached if cached.is_file() else None


needs_tarball = pytest.mark.skipif(
    _cached_tarball() is None,
    reason="pinned upstream tarball not cached; run assemble_addin.py",
)


@needs_tarball
@pytest.mark.parametrize("dev", [False, True])
def test_assembled_artifact_layout(tmp_path: Path, dev: bool) -> None:
    asm = _assembler()
    tarball = _cached_tarball()
    assert tarball is not None
    built = asm.assemble(asm.load_upstream(), tarball, tmp_path, dev=dev)
    manifest = json.loads((built / "build-manifest.json").read_text())
    listed = {f["path"]: f["sha256"] for f in manifest["files"]}
    for rel, digest in listed.items():
        assert asm.sha256_file(built / rel) == digest
    on_disk = {p.relative_to(built).as_posix() for p in built.rglob("*") if p.is_file()}
    assert on_disk == set(listed) | {"build-manifest.json"}
    assert (built / ".camkit-dev").exists() is dev
    assert (built / "camkit_host/kit_python.py").is_file()
    assert (built / "camkit_host/kit_helpers.py").is_file()
    assert not (built / "camkit_host/kit_dev.py").exists()
    # The chat's palette and icons ship byte for byte beside its Python.
    source = PROJECT / "fusion-addin/ToolpathCAMKit"
    chat = sorted(
        p.relative_to(source).as_posix()
        for p in (source / "camkit_host/chat").rglob("*")
        if p.is_file() and "__pycache__" not in p.parts
    )
    for suffix in (".py", ".html", ".js", ".css", ".png", ".woff2"):
        assert any(rel.endswith(suffix) for rel in chat), suffix
    for rel in chat:
        assert listed[rel] == asm.sha256_file(source / rel), rel
    upstream = asm.load_upstream()
    for rel in upstream.dev_files:
        assert (built / rel).exists() is dev, rel
    tools = built / "commands" / "mcpServer" / "tools"
    for gone in ("design_export.py", "doc_insert_import.py", "find_geometry.py"):
        assert not (tools / gone).exists()
    for name in (
        "LICENSE-MIT",
        "LICENSE-APACHE",
        "THIRD_PARTY_NOTICES.md",
        "ToolpathCAMKit.py",
    ):
        assert (built / name).is_file()
    assert (built / "commands/__init__.py").read_bytes() == (
        PROJECT / "fusion-addin/ToolpathCAMKit/commands/__init__.py"
    ).read_bytes()


@needs_tarball
@pytest.mark.parametrize("dev", [False, True])
def test_assembled_artifact_serves_in_a_clean_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dev: bool
) -> None:
    asm = _assembler()
    tarball = _cached_tarball()
    assert tarball is not None
    built = asm.assemble(asm.load_upstream(), tarball, tmp_path / "out", dev=dev)
    home = tmp_path / "kit"
    monkeypatch.setenv("CAMKIT_HOME", str(home))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.chdir(tmp_path)
    runtime = home / "runtime" / "instances"
    with addin_package(monkeypatch, built, "ToolpathCAMKit") as package:
        entry = importlib.import_module(f"{package}.ToolpathCAMKit")
        entry.run({})
        try:
            records = list(runtime.glob("*.json"))
            assert len(records) == 1
            # Calls answer in milliseconds: a stalled one fails in seconds.
            with Fusion.connect(runtime_dir=runtime, read_timeout_s=10.0) as fusion:
                caps = set(fusion.capabilities)
                assert caps == (RELEASE_TOOLS | DEV_TOOLS if dev else RELEASE_TOOLS)
                assert fusion.hello.python
                assert fusion.hello.addin_path == str(built.resolve())
                application().activeDocument = None
                with pytest.raises(FusionError) as e:
                    fusion.context()
                assert e.value.code == "no_active_design"
                with pytest.raises(FusionError) as e:
                    fusion.call(
                        "kit_capture",
                        {
                            "file_path": "/x.step",
                            "expect_document": "session:" + "0" * 32,
                        },
                    )
                assert e.value.code == "stale_document"
                # Every kit apply write is behind the same document guard.
                vec: list[JSONValue] = [0.0, 0.0, 1.0]
                owner: dict[str, JSONValue] = {
                    "workspace_id": "w",
                    "logical_id": "l",
                    "mutation_id": "m",
                }
                writes: dict[str, dict[str, JSONValue]] = {
                    "kit_tool_library_import": {"library_json": '{"data": []}'},
                    "kit_setup_create": {
                        "name": "S",
                        "revision": "r",
                        "origin_mm": vec,
                        "x_axis": [1.0, 0.0, 0.0],
                        "z_axis": vec,
                        "stock_lower_mm": [-1.0, -1.0, -1.0],
                        "stock_upper_mm": [1.0, 1.0, 1.0],
                    },
                    "kit_exec_prepare": {
                        "name": "S",
                        "revision": "r",
                        "origin_mm": vec,
                        "x_axis": [1.0, 0.0, 0.0],
                        "z_axis": vec,
                        "stock_wcs_lower_mm": [-1.0, -1.0, -1.0],
                        "stock_wcs_upper_mm": [1.0, 1.0, 1.0],
                        **owner,
                    },
                    "kit_exec_operation": {
                        "setup_id": 1,
                        "revision": "r",
                        "spec": {},
                        "tool_index": 0,
                        "tool_entry_sha256": "0" * 64,
                        **owner,
                    },
                    "kit_exec_cleanup": {"workspace_id": "w"},
                    "kit_exec_notes": {
                        "setup_id": 1,
                        "workspace_id": "w",
                        "mutation_id": "m",
                        "notes": [],
                    },
                }
                for tool, arguments in writes.items():
                    with pytest.raises(FusionError) as e:
                        fusion.call(
                            tool,
                            {**arguments, "expect_document": "session:" + "0" * 32},
                        )
                    assert e.value.code == "stale_document", tool
                # kit_python: in every build, behind the guard, write needs a document.
                ran = fusion.python("result = 6 * 7", preflight="off")
                assert ran.ok and ran.result == 42
                assert ran.receipt is not None and not ran.receipt.changed
                with pytest.raises(InvalidInput) as bad:
                    fusion.call("kit_python", {"code": "x = 1", "mode": "write"})
                assert bad.value.code == "invalid_input"
                with pytest.raises(FusionError) as e:
                    fusion.call(
                        "kit_python",
                        {
                            "code": "x = 1",
                            "mode": "write",
                            "expect_document": "session:" + "0" * 32,
                        },
                    )
                assert e.value.code == "stale_document"
        finally:
            entry.stop({})
        assert list(runtime.glob("*.json")) == []
    assert not (tmp_path / "home").exists(), "the host wrote under the home folder"


@needs_tarball
def test_failed_start_leaves_no_listener(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start that fails after the server bound (here: the discovery record
    cannot be written) closes the listener; stop() would never see it."""
    asm = _assembler()
    tarball = _cached_tarball()
    assert tarball is not None
    built = asm.assemble(asm.load_upstream(), tarball, tmp_path / "out", dev=False)
    monkeypatch.setenv("CAMKIT_HOME", str(tmp_path / "kit"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    ports: list[int] = []
    with addin_package(monkeypatch, built, "ToolpathCAMKit") as package:
        discovery = importlib.import_module(f"{package}.camkit_host.discovery")

        def refuse(directory: Path, instance: str, record: dict[str, object]) -> Path:
            port = record["port"]
            assert isinstance(port, int)
            ports.append(port)
            raise PermissionError(13, "denied", str(directory))

        monkeypatch.setattr(discovery, "write_record", refuse)
        entry = importlib.import_module(f"{package}.ToolpathCAMKit")
        entry.run({})
        try:
            assert len(ports) == 1
            with pytest.raises(ConnectionRefusedError):
                socket.create_connection(("127.0.0.1", ports[0]), timeout=2).close()
        finally:
            entry.stop({})


@needs_tarball
def test_entry_loaded_as_top_level_module_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fusion 2706.1.17 on macOS loads the entry file with no ``__package__``."""
    asm = _assembler()
    tarball = _cached_tarball()
    assert tarball is not None
    built = asm.assemble(asm.load_upstream(), tarball, tmp_path / "out", dev=False)
    home = tmp_path / "kit"
    monkeypatch.setenv("CAMKIT_HOME", str(home))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    runtime = home / "runtime" / "instances"
    with addin_package(monkeypatch, built, "unused_package"):
        spec = importlib.util.spec_from_file_location(
            "ToolpathCAMKit", built / "ToolpathCAMKit.py"
        )
        assert spec is not None and spec.loader is not None
        entry = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, "ToolpathCAMKit", entry)
        spec.loader.exec_module(entry)
        assert not entry.__package__
        try:
            entry.run({})
            assert len(list(runtime.glob("*.json"))) == 1
            assert "start ok" in (home / "runtime" / "addin.log").read_text()
        finally:
            entry.stop({})
            for key in [
                k for k in sys.modules if k.startswith("toolpath_camkit_addin")
            ]:
                del sys.modules[key]
        assert list(runtime.glob("*.json")) == []


@needs_tarball
def test_stop_after_uninstall_leaves_no_runtime_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live 2026-11-30: uninstalling with Fusion open, then quitting Fusion,
    recreated ``runtime/addin.log`` from the still-loaded add-in's stop."""
    asm = _assembler()
    tarball = _cached_tarball()
    assert tarball is not None
    built = asm.assemble(asm.load_upstream(), tarball, tmp_path / "out", dev=False)
    home = tmp_path / "kit"
    monkeypatch.setenv("CAMKIT_HOME", str(home))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    with addin_package(monkeypatch, built, "unused_package"):
        spec = importlib.util.spec_from_file_location(
            "ToolpathCAMKit", built / "ToolpathCAMKit.py"
        )
        assert spec is not None and spec.loader is not None
        entry = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, "ToolpathCAMKit", entry)
        spec.loader.exec_module(entry)
        try:
            entry.run({})
            assert (home / "runtime" / "addin.log").is_file()
            shutil.rmtree(home / "runtime")  # what uninstall removes
        finally:
            entry.stop({})
            for key in [
                k for k in sys.modules if k.startswith("toolpath_camkit_addin")
            ]:
                del sys.modules[key]
    assert not (home / "runtime").exists()
