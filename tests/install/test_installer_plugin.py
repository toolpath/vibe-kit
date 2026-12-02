"""Setup as the Claude Code plugin runs it (``--addin-source``,
``--no-claude-skills``): the add-in copied from the plugin's folder, no Claude
Code skills, a pending add-in until Fusion has run, and an in-place add-in
left alone."""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from camkit import cli
from camkit.errors import InvalidInput
from camkit.install import ADDIN_NAME, SetupOptions, setup
from camkit.install import __main__ as install_main
from camkit.install import installer as inst
from camkit.install.state import read_installed

from .conftest import SKILLS, Kit


def _plugin_folder(kit: Kit, version: str) -> Path:
    """The plugin's ``ToolpathCAMKit``: the add-in with its ``kit/``."""
    bundle = kit.stage(version)
    folder = kit.tmp / "plugin cache" / version / ADDIN_NAME
    shutil.copytree(bundle / "addin" / ADDIN_NAME, folder)
    (folder / "kit" / "wheel").mkdir(parents=True)
    (folder / "kit" / "bundle.json").write_text(json.dumps({"version": version}))
    return folder


def _plugin_setup(kit: Kit, version: str) -> Path:
    folder = _plugin_folder(kit, version)
    opts = SetupOptions(
        bundle=folder / "kit",
        version=version,
        addin_source=folder,
        claude_skills_from_plugin=True,
    )
    setup(kit.env(), opts)
    return folder


def test_the_plugin_copies_its_addin_folder_with_kit_and_writes_no_claude_skills(
    kit: Kit,
) -> None:
    folder = _plugin_setup(kit, "0.1.0")
    copied = kit.addins / ADDIN_NAME
    # The copy carries kit/bundle.json, so its own first start reads "ready".
    assert (copied / "kit" / "bundle.json").read_bytes() == (
        folder / "kit" / "bundle.json"
    ).read_bytes()
    assert (copied / f"{ADDIN_NAME}.py").is_file()
    assert not kit.claude_skills.exists()
    assert all((kit.codex_skills / n / "SKILL.md").is_file() for n in SKILLS)
    installed = read_installed(kit.layout.installed_file)
    assert installed is not None and installed.claude_skills_from_plugin
    assert installed.addin.path == copied and not installed.addin_in_place
    assert {s.client for s in installed.skills} == {"codex"}
    assert any("plugin provides them" in line for line in kit.lines)
    raw = json.loads(kit.layout.installed_file.read_text())
    assert raw["claude_skills_from_plugin"] is True


def test_the_plugin_removes_only_the_claude_skills_setup_recorded_and_nobody_edited(
    kit: Kit,
) -> None:
    kit.setup("0.1.0")
    edited = kit.claude_skills / SKILLS[0] / "SKILL.md"
    edited.write_text("the user's own words\n")
    foreign = kit.claude_skills / "someone-elses-skill"
    foreign.mkdir()
    (foreign / "SKILL.md").write_text("not the kit's\n")
    _plugin_setup(kit, "0.2.0")
    assert edited.read_text() == "the user's own words\n"
    assert (foreign / "SKILL.md").read_text() == "not the kit's\n"
    for name in SKILLS[1:]:
        assert not (kit.claude_skills / name).exists()
    installed = read_installed(kit.layout.installed_file)
    assert installed is not None
    kept = {(s.client, s.name) for s in installed.skills if s.client == "claude"}
    assert kept == {("claude", SKILLS[0])}  # still recorded: the user's edit stays
    assert any(f"Kept your edited skill {edited.parent}" in s for s in kit.lines)


def test_without_fusion_the_addin_waits_for_repair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    kit = Kit(tmp_path)  # Fusion has never started: no AddIns folder
    _plugin_setup(kit, "0.1.0")
    assert inst.PENDING_ADDIN_LINE in kit.lines
    installed = read_installed(kit.layout.installed_file)
    assert installed is not None and installed.addin_pending
    assert inst.status(kit.env())["addin"] == {
        "path": str(kit.layout.release_addin("0.1.0")),
        "in_place": False,
        "pending": True,
        "ok": True,
    }
    monkeypatch.setenv("CAMKIT_HOME", str(kit.layout.root))
    monkeypatch.setenv("HOME", str(kit.home))
    check = cli._check_install()
    assert check.status == "warn" and "'camkit repair'" in check.detail

    unfixed = inst.repair(kit.env())
    assert len(unfixed) == 1 and "start Fusion once" in unfixed[0]
    kit.addins.mkdir(parents=True)  # Fusion has run once
    kit.lines.clear()
    assert inst.repair(kit.env()) == []
    copied = kit.addins / ADDIN_NAME
    assert (copied / "kit" / "bundle.json").is_file()
    assert f"Installed Fusion's add-in in {copied}" in kit.lines
    installed = read_installed(kit.layout.installed_file)
    assert installed is not None and not installed.addin_pending
    assert installed.addin.path == copied and installed.addin.files
    assert inst.repair(kit.env()) == []  # now an ordinary copied add-in

    # Uninstalling a pending add-in removes nothing outside the kit root.
    other = Kit(tmp_path / "other")
    _plugin_setup(other, "0.1.0")
    assert inst.uninstall(other.env(), remove_credentials=False) == []
    assert not other.layout.installed_file.exists()


def test_the_plugin_leaves_an_in_place_addin_alone_and_updates_the_rest(
    kit: Kit,
) -> None:
    in_place = kit.tmp / "Downloads" / ADDIN_NAME
    bundle = kit.stage("0.1.0")
    shutil.copytree(bundle / "addin" / ADDIN_NAME, in_place)
    (in_place / "kit").mkdir()
    setup(
        kit.env(),
        SetupOptions(bundle=in_place / "kit", version="0.1.0", addin_in_place=in_place),
    )
    before = read_installed(kit.layout.installed_file)
    assert before is not None
    kit.lines.clear()
    _plugin_setup(kit, "0.2.0")
    assert not any(kit.addins.iterdir())
    installed = read_installed(kit.layout.installed_file)
    assert installed is not None
    assert installed.version == "0.2.0" and installed.addin_in_place
    assert installed.addin == before.addin
    assert kit.layout.active_file.read_text() == '{"version": "0.2.0"}\n'
    assert f"  Fusion add-in: {in_place} (used in place, not changed)" in kit.lines
    assert any(f"still comes from {in_place}" in line for line in kit.lines)
    assert not any(
        (kit.claude_skills / n).exists() for n in SKILLS
    )  # the in-place setup's Claude skills went to the plugin


def test_a_scratch_root_plugin_setup_needs_the_addins_and_codex_folders(
    scratch: Kit,
) -> None:
    kit = scratch
    folder = _plugin_folder(kit, "0.1.0")
    env = replace(kit.env(), environ={"CAMKIT_HOME": str(kit.layout.root)})
    opts = SetupOptions(
        bundle=folder / "kit",
        version="0.1.0",
        addin_source=folder,
        claude_skills_from_plugin=True,
    )
    with pytest.raises(InvalidInput) as e:
        setup(env, opts)
    assert e.value.code == "targets_required"
    assert "--addins-dir, --codex-skills-dir." in e.value.message
    dirs = {"codex": kit.tmp / "x"}
    setup(env, replace(opts, addins_dir=kit.addins, skill_dirs=dirs))
    assert (kit.addins / ADDIN_NAME / "kit" / "bundle.json").is_file()


def test_the_command_line_passes_the_plugin_options_through(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: list[SetupOptions] = []
    monkeypatch.setattr(install_main, "setup", lambda _env, opts: seen.append(opts))
    folder = tmp_path / "plugin" / ADDIN_NAME
    argv = ["setup", "--bundle", str(folder / "kit"), "--version", "0.1.0"]
    argv += ["--no-input", "--addin-source", str(folder), "--no-claude-skills"]
    assert install_main.main(argv) == 0
    assert seen[0].addin_source == folder.resolve()
    assert seen[0].claude_skills_from_plugin and seen[0].addin_in_place is None
    with pytest.raises(SystemExit) as e:
        install_main.main([*argv, "--addin-in-place", str(folder)])
    assert e.value.code == 2


def test_an_installed_record_from_before_the_plugin_reads_as_before(kit: Kit) -> None:
    kit.setup("0.1.0")
    raw = json.loads(kit.layout.installed_file.read_text())
    assert raw["addin"].pop("pending") is False
    assert raw.pop("claude_skills_from_plugin") is False
    kit.layout.installed_file.write_text(json.dumps(raw))
    installed = read_installed(kit.layout.installed_file)
    assert installed is not None
    assert not installed.addin_pending and not installed.claude_skills_from_plugin
