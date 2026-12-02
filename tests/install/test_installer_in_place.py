"""Setup with the add-in used in place (``--addin-in-place``): the user's folder
is recorded, never copied, backed up, rewritten or deleted."""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from camkit.errors import InvalidInput
from camkit.install import ADDIN_NAME, SetupOptions, setup
from camkit.install import __main__ as install_main
from camkit.install import installer as inst
from camkit.install.installer import InstallError
from camkit.install.state import read_installed

from .conftest import SKILLS, Kit


def _folder(kit: Kit, version: str) -> Path:
    """An add-in folder as ``build_dist --folder`` writes it, somewhere of the user's."""
    bundle = kit.stage(version)
    folder = kit.tmp / "Downloads" / ADDIN_NAME
    shutil.rmtree(folder, ignore_errors=True)
    shutil.copytree(bundle / "addin" / ADDIN_NAME, folder)
    (folder / "kit" / "wheel").mkdir(parents=True)
    (folder / "kit" / "bundle.json").write_text(json.dumps({"version": version}))
    return folder


def _files(folder: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(folder)): p.read_bytes()
        for p in sorted(folder.rglob("*"))
        if p.is_file()
    }


def _in_place(kit: Kit, version: str) -> Path:
    folder = _folder(kit, version)
    opts = SetupOptions(bundle=folder / "kit", version=version, addin_in_place=folder)
    setup(kit.env(), opts)
    return folder


def test_in_place_setup_records_the_folder_and_copies_nothing_into_addins(
    kit: Kit,
) -> None:
    folder = _folder(kit, "0.1.0")
    before = _files(folder)
    setup(
        kit.env(),
        SetupOptions(bundle=folder / "kit", version="0.1.0", addin_in_place=folder),
    )
    assert _files(folder) == before
    assert not any(kit.addins.iterdir())
    installed = read_installed(kit.layout.installed_file)
    assert installed is not None
    assert installed.addin.path == folder and installed.addin_in_place
    assert installed.addin.files[f"{ADDIN_NAME}.py"]
    assert installed.pending_confirmation
    # The client reads kit_helpers.py from the release's copy (apidefs).
    assert (kit.layout.release_addin("0.1.0") / f"{ADDIN_NAME}.py").is_file()
    assert kit.layout.active_file.read_text() == '{"version": "0.1.0"}\n'
    assert kit.layout.launcher.is_file()
    assert {(s.client, s.name) for s in installed.skills} == {
        (c, n) for c in ("claude", "codex") for n in SKILLS
    }
    assert f"  Fusion add-in: {folder} (used in place, not changed)" in kit.lines
    assert not any("quit and reopen" in line for line in kit.lines)
    assert inst.status(kit.env())["addin"] == {
        "path": str(folder),
        "in_place": True,
        "pending": False,
        "ok": True,
    }


def test_a_scratch_root_needs_only_the_skill_folders_in_place(scratch: Kit) -> None:
    kit = scratch
    folder = _folder(kit, "0.1.0")
    env = replace(kit.env(), environ={"CAMKIT_HOME": str(kit.layout.root)})
    opts = SetupOptions(bundle=folder / "kit", version="0.1.0", addin_in_place=folder)
    with pytest.raises(InvalidInput) as e:
        setup(env, opts)
    assert e.value.code == "targets_required" and "--addins-dir" not in e.value.message
    dirs = {"claude": kit.tmp / "c", "codex": kit.tmp / "x"}
    setup(env, replace(opts, skill_dirs=dirs))
    assert (kit.tmp / "c" / "toolpath-cam-plan" / "SKILL.md").is_file()
    with pytest.raises(InvalidInput) as e:
        setup(env, replace(opts, skill_dirs=dirs, addins_dir=kit.addins))
    assert e.value.code == "addins_dir_in_place"


@pytest.mark.parametrize("step", ["backed_up", "addin", "skills", "launcher", "active"])
def test_a_failed_in_place_upgrade_rolls_back_and_leaves_the_folder(
    kit: Kit, step: str
) -> None:
    _in_place(kit, "0.1.0")
    installed_before = kit.layout.installed_file.read_bytes()
    folder = _folder(kit, "0.2.0")
    before = _files(folder)
    kit.raise_at = step
    with pytest.raises(RuntimeError):
        setup(
            kit.env(),
            SetupOptions(bundle=folder / "kit", version="0.2.0", addin_in_place=folder),
        )
    assert _files(folder) == before
    assert kit.layout.installed_file.read_bytes() == installed_before
    assert kit.layout.active_file.read_text() == '{"version": "0.1.0"}\n'
    assert not kit.layout.journal_file.exists()
    assert not any(kit.addins.iterdir())


def test_uninstall_and_repair_never_touch_an_in_place_folder(kit: Kit) -> None:
    folder = _in_place(kit, "0.1.0")
    (folder / f"{ADDIN_NAME}.py").write_text("the user's edit\n")
    before = _files(folder)
    unfixed = inst.repair(kit.env())
    assert len(unfixed) == 1 and "does not rewrite it" in unfixed[0]
    assert _files(folder) == before

    kit.lines.clear()
    assert inst.uninstall(kit.env(), remove_credentials=False) == []
    assert _files(folder) == before
    assert any(f"Left the add-in folder {folder} in place" in s for s in kit.lines)
    assert not kit.layout.installed_file.exists()


def test_an_in_place_setup_refuses_while_a_copied_addin_is_installed(
    kit: Kit,
) -> None:
    kit.setup("0.1.0")
    copied = kit.addins / ADDIN_NAME
    with pytest.raises(InstallError) as e:
        _in_place(kit, "0.2.0")
    assert e.value.code == "addin_already_installed"
    assert str(copied) in e.value.message and "camkit uninstall" in e.value.message
    assert kit.layout.active_file.read_text() == '{"version": "0.1.0"}\n'

    inst.uninstall(kit.env(), remove_credentials=False)
    _in_place(kit, "0.2.0")


def test_a_copied_setup_refuses_while_an_in_place_addin_is_present(kit: Kit) -> None:
    folder = _in_place(kit, "0.1.0")
    with pytest.raises(InstallError) as e:
        kit.setup("0.2.0")
    assert e.value.code == "addin_already_installed"
    assert str(folder) in e.value.message
    assert not any(kit.addins.iterdir())

    # Once the folder is gone, the copy goes to Fusion's folder, never beside it.
    shutil.rmtree(folder)
    kit.setup("0.2.0")
    assert (kit.addins / ADDIN_NAME / f"{ADDIN_NAME}.py").is_file()
    assert not folder.exists()
    installed = read_installed(kit.layout.installed_file)
    assert installed is not None and not installed.addin_in_place


def test_a_development_addin_folder_is_refused(kit: Kit) -> None:
    folder = _folder(kit, "0.1.0")
    (folder / ".camkit-dev").write_text("dev\n")
    with pytest.raises(InstallError) as e:
        setup(
            kit.env(),
            SetupOptions(bundle=folder / "kit", version="0.1.0", addin_in_place=folder),
        )
    assert e.value.code == "dev_addin"
    assert not kit.layout.active_file.exists()


def test_an_installed_record_from_before_in_place_reads_as_a_copy(kit: Kit) -> None:
    kit.setup("0.1.0")
    raw = json.loads(kit.layout.installed_file.read_text())
    assert raw["addin"].pop("in_place") is False
    kit.layout.installed_file.write_text(json.dumps(raw))
    installed = read_installed(kit.layout.installed_file)
    assert installed is not None and installed.addin_in_place is False


def test_the_command_line_passes_the_folder_through(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: list[SetupOptions] = []
    monkeypatch.setattr(install_main, "setup", lambda _env, opts: seen.append(opts))
    folder = tmp_path / "Downloads" / ADDIN_NAME
    argv = ["setup", "--bundle", str(folder / "kit"), "--version", "0.1.0"]
    argv += ["--no-input", "--addin-in-place", str(folder)]
    assert install_main.main(argv) == 0
    assert seen[0].addin_in_place == folder.resolve()
    assert seen[0].addins_dir is None
