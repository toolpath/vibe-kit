"""Setup, upgrade, rollback, resume, repair and uninstall against tmp folders."""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from camkit.errors import InvalidInput
from camkit.install import ADDIN_ID, ADDIN_NAME, SetupOptions, confirm, setup
from camkit.install import installer as inst
from camkit.install import skills as sk
from camkit.install.installer import FINISH_LINE, FIRST_ADDIN_LINE, InstallError
from camkit.install.launchers import invocation
from camkit.install.state import Backup, read_installed, read_journal

from .conftest import SKILLS, Crash, Kit


def _skill(kit: Kit, client: str, name: str = "toolpath-cam-plan") -> Path:
    base = kit.claude_skills if client == "claude" else kit.codex_skills
    return base / name / "SKILL.md"


def _snapshot(kit: Kit) -> dict[str, bytes]:
    """Every file the kit may touch outside workspaces, by path."""
    roots = [kit.layout.root, kit.addins, kit.claude_skills, kit.codex_skills]
    out: dict[str, bytes] = {}
    for root in roots:
        for p in sorted(root.rglob("*")) if root.exists() else []:
            if p.is_file() and "releases" not in p.relative_to(root).parts:
                out[str(p)] = p.read_bytes()
    return out


def test_fresh_setup_installs_everything(
    kit: Kit, addin_version: Callable[[Path], str]
) -> None:
    kit.setup("0.1.0")
    layout = kit.layout
    assert layout.active_file.read_text() == '{"version": "0.1.0"}\n'
    assert layout.launcher.stat().st_mode & 0o777 == 0o755
    assert addin_version(kit.addins / ADDIN_NAME) == "0.1.0"
    assert (layout.release_addin("0.1.0") / f"{ADDIN_NAME}.py").is_file()
    for client in ("claude", "codex"):
        for name in SKILLS:
            text = _skill(kit, client, name).read_text()
            assert f"Run {invocation(layout.launcher, 'darwin')} context" in text
            assert f"Bash: {invocation(layout.launcher, 'darwin')} doctor" in text
            assert f"Kit 0.1.0 at {layout.launcher}\n" in text
    installed = read_installed(layout.installed_file)
    assert installed is not None
    assert installed.version == "0.1.0" and installed.pending_confirmation
    assert installed.previous_version is None
    assert {(s.client, s.name) for s in installed.skills} == {
        (c, n) for c in ("claude", "codex") for n in SKILLS
    }
    assert kit.checks == [(layout.venv_python("0.1.0"), "0.1.0", "3.13.16")]
    assert kit.lines[-1] == FINISH_LINE
    assert sum("reload-skills" in line for line in kit.lines) == 1
    assert not any("Add from device" in line for line in kit.lines)
    # Live 2026-11-30: a running Fusion did not load the new add-in until restart.
    assert FIRST_ADDIN_LINE in kit.lines
    assert not layout.journal_file.exists() and not layout.backup_dir.exists()
    kit.lines.clear()
    kit.setup("0.1.0")
    assert FIRST_ADDIN_LINE not in kit.lines


def test_upgrade_keeps_previous_release_until_confirm(
    kit: Kit, addin_version: Callable[[Path], str]
) -> None:
    kit.setup("0.1.0")
    confirm(kit.env())
    kit.lines.clear()
    kit.setup("0.2.0")
    layout = kit.layout
    assert sorted(p.name for p in layout.releases.iterdir()) == ["0.1.0", "0.2.0"]
    installed = read_installed(layout.installed_file)
    assert installed is not None
    assert installed.previous_version == "0.1.0" and installed.pending_confirmation
    assert addin_version(kit.addins / ADDIN_NAME) == "0.2.0"
    assert "Kit 0.2.0" in _skill(kit, "codex").read_text()
    assert any("stop ToolpathCAMKit and run it again" in line for line in kit.lines)
    assert not any("reload-skills" in line for line in kit.lines)

    with pytest.raises(InstallError) as e:
        confirm(kit.env(), addin_version="0.1.0")
    assert e.value.code == "version_mismatch"
    assert (layout.releases / "0.1.0").is_dir()

    confirmed = confirm(kit.env(), addin_version="0.2.0")
    assert not confirmed.pending_confirmation and confirmed.previous_version is None
    assert [p.name for p in layout.releases.iterdir()] == ["0.2.0"]


def test_third_setup_prunes_all_but_active_and_previous(kit: Kit) -> None:
    kit.setup("0.1.0")
    kit.setup("0.2.0")
    kit.setup("0.3.0")
    assert sorted(p.name for p in kit.layout.releases.iterdir()) == ["0.2.0", "0.3.0"]


@pytest.mark.parametrize("step", ["backed_up", "addin", "skills", "launcher", "active"])
def test_failure_mid_setup_restores_previous_state(kit: Kit, step: str) -> None:
    kit.setup("0.1.0")
    before = _snapshot(kit)
    kit.raise_at = step
    with pytest.raises(RuntimeError):
        kit.setup("0.2.0")
    assert _snapshot(kit) == before
    assert not kit.layout.journal_file.exists()
    assert not kit.layout.backup_dir.exists()
    assert not (kit.addins / f".{ADDIN_NAME}.incoming").exists()


def test_failed_first_setup_leaves_nothing_behind(kit: Kit) -> None:
    kit.raise_at = "launcher"
    with pytest.raises(RuntimeError):
        kit.setup("0.1.0")
    assert not (kit.addins / ADDIN_NAME).exists()
    assert not kit.claude_skills.exists() or not any(kit.claude_skills.iterdir())
    assert not kit.layout.launcher.exists()
    assert not kit.layout.active_file.exists()


def test_failed_self_check_changes_nothing(kit: Kit) -> None:
    kit.setup("0.1.0")
    before = _snapshot(kit)
    kit.fail_check = True
    with pytest.raises(InstallError) as e:
        kit.setup("0.2.0")
    assert e.value.code == "self_check_failed"
    assert _snapshot(kit) == before


def test_interrupted_setup_rolls_back_then_resumes(
    kit: Kit, addin_version: Callable[[Path], str]
) -> None:
    kit.setup("0.1.0")
    before = _snapshot(kit)
    kit.crash_at = "skills"
    with pytest.raises(Crash):
        kit.setup("0.2.0")
    journal = read_journal(kit.layout.journal_file)
    assert journal is not None and journal.phase == "backed_up"
    assert addin_version(kit.addins / ADDIN_NAME) == "0.2.0"  # half-switched
    assert inst.status(kit.env())["interrupted_setup"] is True

    inst.recover(kit.env())
    assert _snapshot(kit) == before

    kit.crash_at = "skills"
    with pytest.raises(Crash):
        kit.setup("0.2.0")
    kit.crash_at = None
    kit.setup("0.2.0")
    assert kit.layout.active_file.read_text() == '{"version": "0.2.0"}\n'
    assert "Kit 0.2.0" in _skill(kit, "claude").read_text()
    assert not kit.layout.journal_file.exists()
    assert any("interrupted setup of 0.2.0" in line for line in kit.lines)


def test_setup_interrupted_after_switch_is_finished(kit: Kit) -> None:
    kit.setup("0.1.0")
    kit.setup("0.2.0")
    kit.crash_at = "switched"
    with pytest.raises(Crash):
        kit.setup("0.3.0")
    assert kit.layout.backup_dir.exists()
    confirm(kit.env())
    assert not kit.layout.backup_dir.exists()
    assert [p.name for p in kit.layout.releases.iterdir()] == ["0.3.0"]


def test_user_edited_skill_is_kept(kit: Kit) -> None:
    kit.setup("0.1.0")
    edited = _skill(kit, "claude")
    edited.write_text("my own instructions\n")
    kit.setup("0.2.0")
    assert edited.read_text() == "my own instructions\n"
    assert "Kit 0.2.0" in _skill(kit, "codex").read_text()
    assert any(f"Kept your edited skill {edited.parent}" in s for s in kit.lines)

    kit.lines.clear()
    inst.uninstall(kit.env(), remove_credentials=False)
    assert edited.read_text() == "my own instructions\n"
    assert not _skill(kit, "codex").exists()
    assert any(f"Kept your edited skill {edited.parent}" in s for s in kit.lines)


def test_files_added_beside_a_skill_survive_updates(kit: Kit) -> None:
    kit.setup("0.1.0")
    extra = _skill(kit, "codex").parent / "notes.md"
    extra.write_text("mine\n")
    kit.setup("0.2.0")
    assert extra.read_text() == "mine\n"
    assert "Kit 0.2.0" in _skill(kit, "codex").read_text()


def test_same_named_skill_the_kit_did_not_write_is_left_alone(kit: Kit) -> None:
    theirs = _skill(kit, "codex")
    theirs.parent.mkdir(parents=True)
    theirs.write_text("someone else's skill\n")
    kit.setup("0.1.0")
    assert theirs.read_text() == "someone else's skill\n"
    assert any(f"Left {theirs.parent} unchanged" in s for s in kit.lines)
    inst.uninstall(kit.env(), remove_credentials=False)
    assert theirs.read_text() == "someone else's skill\n"


def test_uninstall_keeps_workspaces_and_unrelated_skills(kit: Kit) -> None:
    kit.setup("0.1.0")
    job = kit.layout.workspaces / "fusion" / "abc" / "recipes" / "job.py"
    job.parent.mkdir(parents=True)
    job.write_text("print('job')\n")
    unrelated = kit.claude_skills / "other-skill" / "SKILL.md"
    unrelated.parent.mkdir(parents=True)
    unrelated.write_text("other\n")
    other_addin = kit.addins / "SomeoneElse" / "SomeoneElse.py"
    other_addin.parent.mkdir()
    other_addin.write_text("")

    leftovers = inst.uninstall(kit.env(), remove_credentials=False)
    assert leftovers == []
    assert job.read_text() == "print('job')\n"
    assert unrelated.read_text() == "other\n"
    assert other_addin.exists()
    assert not (kit.addins / ADDIN_NAME).exists()
    for name in SKILLS:
        assert not _skill(kit, "claude", name).parent.exists()
    assert sorted(p.name for p in kit.layout.root.iterdir()) == ["workspaces"]
    assert any("--remove-credentials" in line for line in kit.lines)


def test_uninstall_can_remove_credentials(
    kit: Kit, monkeypatch: pytest.MonkeyPatch
) -> None:
    from camkit import auth

    cleared: list[bool] = []

    def clear_key() -> bool:
        cleared.append(True)
        return True

    monkeypatch.setattr(auth, "clear_key", clear_key)
    kit.setup("0.1.0")
    inst.uninstall(kit.env(), remove_credentials=True)
    assert cleared == [True]
    assert "Removed the stored API key." in kit.lines


def test_repair_restores_only_kit_owned_files(
    kit: Kit, addin_version: Callable[[Path], str]
) -> None:
    kit.setup("0.1.0")
    layout = kit.layout
    layout.launcher.unlink()
    layout.active_file.write_text("garbage")
    (kit.addins / ADDIN_NAME / f"{ADDIN_NAME}.py").write_text("broken")
    missing = _skill(kit, "codex").parent
    for p in missing.rglob("*"):
        if p.is_file():
            p.unlink()
    for p in sorted(missing.rglob("*"), reverse=True):
        p.rmdir()
    missing.rmdir()
    edited = _skill(kit, "claude")
    edited.write_text("mine\n")
    # Live 2026-11-30: repair swapped the whole add-in folder, deleting this.
    added = kit.addins / ADDIN_NAME / "notes.txt"
    added.write_text("not the kit's\n")

    assert inst.repair(kit.env()) == []
    assert added.read_text() == "not the kit's\n"
    assert layout.launcher.is_file()
    assert layout.active_file.read_text() == '{"version": "0.1.0"}\n'
    assert (kit.addins / ADDIN_NAME / f"{ADDIN_NAME}.py").read_text() == (
        "VERSION = '0.1.0'\n"
    )
    assert addin_version(kit.addins / ADDIN_NAME) == "0.1.0"
    assert "Kit 0.1.0" in _skill(kit, "codex").read_text()
    assert edited.read_text() == "mine\n"


def test_repair_reports_a_broken_runtime(kit: Kit) -> None:
    kit.setup("0.1.0")
    kit.fail_check = True
    unfixed = inst.repair(kit.env())
    assert len(unfixed) == 1 and "Set up Toolpath CAM Kit" in unfixed[0]


def test_foreign_addin_folder_is_never_replaced(kit: Kit) -> None:
    foreign = kit.addins / ADDIN_NAME
    foreign.mkdir()
    (foreign / f"{ADDIN_NAME}.manifest").write_text(json.dumps({"id": "other"}))
    with pytest.raises(InstallError) as e:
        kit.setup("0.1.0")
    assert e.value.code == "addin_conflict"
    assert json.loads((foreign / f"{ADDIN_NAME}.manifest").read_text())["id"] == "other"
    assert not kit.layout.active_file.exists()


def test_bundle_addin_version_must_match(kit: Kit) -> None:
    bundle = kit.stage("0.1.0")
    manifest = bundle / "addin" / ADDIN_NAME / f"{ADDIN_NAME}.manifest"
    manifest.write_text(json.dumps({"id": ADDIN_ID, "version": "9.9.9"}))
    with pytest.raises(InstallError) as e:
        setup(kit.env(), SetupOptions(bundle=bundle, version="0.1.0"))
    assert e.value.code == "version_mismatch"


def test_missing_release_runtime_is_reported(kit: Kit) -> None:
    with pytest.raises(InstallError) as e:
        setup(kit.env(), SetupOptions(bundle=kit.tmp, version="0.1.0"))
    assert e.value.code == "release_missing"


def test_addins_folder_not_found(tmp_path: Path) -> None:
    kit = Kit(tmp_path)
    with pytest.raises(InstallError) as e:
        kit.setup("0.1.0")
    assert e.value.code == "fusion_addins_not_found"
    assert "--addins-dir" in e.value.message


def test_addins_folder_can_be_typed_in(tmp_path: Path) -> None:
    custom = tmp_path / "My Add-ins"
    custom.mkdir()
    kit = Kit(tmp_path, answers=[str(custom)])
    kit.setup("0.1.0")
    assert (custom / ADDIN_NAME).is_dir()
    assert any(f"installed at: {custom / ADDIN_NAME}" in s for s in kit.lines)
    assert any("Add from device" in s for s in kit.lines)
    # Upgrades reuse the recorded folder without asking again.
    kit.setup("0.2.0")
    assert (custom / ADDIN_NAME).is_dir()


def test_fusion_data_root_without_addins_folder_gets_one(tmp_path: Path) -> None:
    kit = Kit(tmp_path)
    kit.addins.parent.parent.mkdir(parents=True)  # .../Autodesk Fusion
    kit.setup("0.1.0")
    assert (kit.addins / ADDIN_NAME).is_dir()
    assert any("Add from device" in s for s in kit.lines)


def test_legacy_fusion_360_folder_is_used(tmp_path: Path) -> None:
    kit = Kit(tmp_path)
    legacy = kit.addins.parents[2] / "Autodesk Fusion 360" / "API" / "AddIns"
    legacy.mkdir(parents=True)
    kit.setup("0.1.0")
    assert (legacy / ADDIN_NAME).is_dir()


def test_status_reports_skill_states(kit: Kit) -> None:
    kit.setup("0.1.0")
    _skill(kit, "claude").write_text("mine\n")
    data = inst.status(kit.env())
    assert data["version"] == "0.1.0" and data["pending_confirmation"] is True
    skills = data["skills"]
    assert isinstance(skills, list)
    states = {(s["client"], s["name"]): s["state"] for s in skills}
    assert states[("claude", "toolpath-cam-plan")] == "edited"
    assert states[("codex", "toolpath-cam-plan")] == "ok"


def test_repair_restores_a_deleted_addin_folder_and_manifest(kit: Kit) -> None:
    kit.setup("0.1.0")
    folder = kit.addins / ADDIN_NAME
    (folder / f"{ADDIN_NAME}.manifest").unlink()
    assert inst.repair(kit.env()) == []
    assert inst.addin_is_ours(folder)
    shutil.rmtree(folder)
    assert inst.repair(kit.env()) == []
    assert (folder / f"{ADDIN_NAME}.py").read_text() == "VERSION = '0.1.0'\n"


def test_runtime_declares_and_self_checks_numpy_and_scipy() -> None:
    from importlib.metadata import requires

    from camkit.install.__main__ import SELF_CHECK_MODULES

    declared = {
        r.split(">")[0].split("=")[0].split(" ")[0].lower()
        for r in requires("toolpath-cam-kit") or []
    }
    assert {"numpy", "scipy"} <= declared
    assert {"numpy", "scipy"} <= set(SELF_CHECK_MODULES)


# -- per-user targets: never a surprising location ------------------------------


def _scratch_env(kit: Kit, **environ: str) -> inst.Env:
    return replace(kit.env(), environ={"CAMKIT_HOME": str(kit.layout.root), **environ})


def test_a_scratch_kit_root_never_falls_back_to_the_real_folders(
    scratch: Kit,
) -> None:
    kit = scratch
    # Review 2026-11-30: a scratch CAMKIT_HOME install wrote the skills into the
    # real ~/.claude/skills, because the default folders still applied.
    bundle = kit.stage("0.1.0")
    with pytest.raises(InvalidInput) as e:
        setup(_scratch_env(kit), SetupOptions(bundle=bundle, version="0.1.0"))
    assert e.value.code == "targets_required"
    for flag in ("--addins-dir", "--claude-skills-dir", "--codex-skills-dir"):
        assert flag in e.value.message
    assert not any(kit.addins.iterdir())
    assert not kit.claude_skills.exists() and not kit.codex_skills.exists()
    assert not kit.layout.active_file.exists() and not kit.lines

    claude, codex = kit.tmp / "scratch claude", kit.tmp / "scratch codex"
    options = SetupOptions(
        bundle=bundle,
        version="0.1.0",
        addins_dir=kit.addins,
        skill_dirs={"claude": claude, "codex": codex},
    )
    setup(_scratch_env(kit), options)
    assert (claude / "toolpath-cam-plan" / "SKILL.md").is_file()
    assert (codex / "toolpath-cam-apply" / "SKILL.md").is_file()
    assert not kit.claude_skills.exists() and not kit.codex_skills.exists()


def test_setup_prints_every_target_and_its_origin_before_writing(kit: Kit) -> None:
    bundle = kit.stage("0.1.0")
    seen: list[tuple[str, bool]] = []  # each line, and whether the add-in existed

    def out(line: str) -> None:
        seen.append((line, (kit.addins / ADDIN_NAME).exists()))

    setup(replace(kit.env(), out=out), SetupOptions(bundle=bundle, version="0.1.0"))
    lines = [line for line, _ in seen]
    start = lines.index("Setup writes only these places:")
    assert lines[start + 1 : start + 5] == [
        f"  kit and launcher: {kit.layout.root}",
        f"  Fusion add-in: {kit.addins / ADDIN_NAME} (Fusion's folder)",
        f"  Claude Code skills: {kit.claude_skills} (CLAUDE_CONFIG_DIR)",
        f"  Codex skills: {kit.codex_skills} (default)",
    ]
    assert not any(existed for _, existed in seen[: start + 5])


@pytest.mark.parametrize("value", ["~/.claude-work", "relative/claude"])
def test_a_relative_claude_config_dir_is_refused(kit: Kit, value: str) -> None:
    bundle = kit.stage("0.1.0")
    env = replace(kit.env(), environ={"CLAUDE_CONFIG_DIR": value})
    with pytest.raises(InvalidInput) as e:
        setup(env, SetupOptions(bundle=bundle, version="0.1.0"))
    assert e.value.code == "invalid_skills_dir" and value in e.value.message
    assert not kit.layout.active_file.exists()
    chosen = kit.tmp / "chosen"
    setup(
        env,
        SetupOptions(bundle=bundle, version="0.1.0", skill_dirs={"claude": chosen}),
    )
    assert (chosen / "toolpath-cam-plan" / "SKILL.md").is_file()


def test_an_upgrade_keeps_the_skill_folders_chosen_at_first_setup(kit: Kit) -> None:
    chosen = {"claude": kit.tmp / "my claude", "codex": kit.tmp / "my codex"}
    first = SetupOptions(bundle=kit.stage("0.1.0"), version="0.1.0", skill_dirs=chosen)
    setup(kit.env(), first)
    kit.lines.clear()
    setup(kit.env(), SetupOptions(bundle=kit.stage("0.2.0"), version="0.2.0"))
    for base in chosen.values():
        assert "Kit 0.2.0" in (base / "toolpath-cam-plan" / "SKILL.md").read_text()
    assert not kit.claude_skills.exists() and not kit.codex_skills.exists()
    assert f"  Codex skills: {chosen['codex']} (current install)" in kit.lines


def test_a_restore_interrupted_part_way_is_finished_without_loss(
    kit: Kit, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Review 2026-11-30: a second recovery deleted targets the first had
    # already moved back, because their backup copies were gone.
    kit.setup("0.1.0")
    before = _snapshot(kit)
    kit.crash_at = "active"
    with pytest.raises(Crash):
        kit.setup("0.2.0")
    real_move = shutil.move
    moves: list[str] = []

    def crash_after_two(src: str, dst: str) -> object:
        if len(moves) == 2:
            raise Crash("killed while restoring")
        moves.append(dst)
        return real_move(src, dst)

    monkeypatch.setattr(shutil, "move", crash_after_two)
    with pytest.raises(Crash):
        inst.recover(kit.env())
    monkeypatch.setattr(shutil, "move", real_move)
    inst.recover(kit.env())
    assert _snapshot(kit) == before


def test_uninstall_from_a_scratch_root_leaves_the_real_addin(scratch: Kit) -> None:
    kit = scratch
    real = kit.addins / ADDIN_NAME
    real.mkdir()
    manifest = {"id": ADDIN_ID, "version": "0.1.0"}
    (real / f"{ADDIN_NAME}.manifest").write_text(json.dumps(manifest))
    (real / f"{ADDIN_NAME}.py").write_text("")
    kit.layout.root.mkdir(parents=True)
    inst.uninstall(_scratch_env(kit), remove_credentials=False)
    assert (real / f"{ADDIN_NAME}.manifest").is_file()


def test_uninstall_without_its_record_still_removes_the_addin(kit: Kit) -> None:
    # Review r1: the launcher exports CAMKIT_HOME, so a damaged installed.json
    # made uninstall treat the real root as a scratch one and keep the add-in.
    kit.setup("0.1.0")
    kit.layout.installed_file.unlink()
    env = replace(kit.env(), environ={"CAMKIT_HOME": str(kit.layout.root)})
    assert inst.uninstall(env, remove_credentials=False) == []
    assert not (kit.addins / ADDIN_NAME).exists()
    assert f"Removed {kit.addins / ADDIN_NAME}" in kit.lines


def _link_to_checkout(kit: Kit, folder: Path) -> Path:
    """Move ``folder`` into a fake checkout and leave a symlink in its place."""
    checkout = kit.tmp / "checkout" / folder.name
    checkout.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(folder), str(checkout))
    folder.symlink_to(checkout, target_is_directory=True)
    return checkout


def test_a_linked_skill_folder_is_never_adopted_or_deleted_through(kit: Kit) -> None:
    # Review r1: a developer's ~/.claude/skills/<skill> -> checkout link with the
    # rendered content was adopted, and uninstall deleted the checkout's files.
    kit.stage("0.1.0")
    target = _skill(kit, "claude").parent
    rendered = sk.render(
        kit.layout.skills_source("0.1.0") / target.name,
        inst._substitutions(kit.layout, "0.1.0", "claude"),
    )
    for rel, data in rendered.items():
        (target / rel).parent.mkdir(parents=True, exist_ok=True)
        (target / rel).write_bytes(data)
    checkout = _link_to_checkout(kit, target)
    kit.setup("0.1.0")
    installed = read_installed(kit.layout.installed_file)
    assert installed is not None
    assert target not in {s.tree.path for s in installed.skills}
    assert any(f"Left {target} unchanged" in line for line in kit.lines)
    inst.uninstall(kit.env(), remove_credentials=False)
    assert sorted(p.name for p in checkout.rglob("*")) == [
        "SKILL.md",
        "inspect.py",
        "recipes",
    ]


def test_an_owned_skill_replaced_by_a_link_is_not_deleted_through(kit: Kit) -> None:
    kit.setup("0.1.0")
    checkout = _link_to_checkout(kit, _skill(kit, "codex").parent)
    kit.lines.clear()
    inst.uninstall(kit.env(), remove_credentials=False)
    assert (checkout / "SKILL.md").is_file()
    assert (checkout / "recipes" / "inspect.py").is_file()
    assert any(f"Left {_skill(kit, 'codex').parent}" in line for line in kit.lines)


def test_a_failed_setup_puts_a_linked_skill_folder_back_as_a_link(kit: Kit) -> None:
    kit.setup("0.1.0")
    target = _skill(kit, "codex").parent
    _link_to_checkout(kit, target)
    kit.raise_at = "launcher"
    with pytest.raises(RuntimeError):
        kit.setup("0.2.0")
    assert target.is_symlink()


def test_links_inside_a_skill_folder_are_backed_up_and_restored_as_links(
    kit: Kit,
) -> None:
    kit.setup("0.1.0")
    target = _skill(kit, "codex").parent
    elsewhere = kit.tmp / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "notes.md").write_text("mine")
    (target / "linked").symlink_to(elsewhere, target_is_directory=True)
    (target / "dangling").symlink_to(kit.tmp / "gone")
    kit.raise_at = "launcher"
    with pytest.raises(RuntimeError):
        kit.setup("0.2.0")
    for name, to in (("linked", elsewhere), ("dangling", kit.tmp / "gone")):
        assert (target / name).is_symlink()
        assert Path(os.readlink(target / name)) == to
    assert (elsewhere / "notes.md").read_text() == "mine"

    kit.raise_at = None
    kit.setup("0.2.0")  # a dangling link no longer fails the backup
    assert "Kit 0.2.0" in _skill(kit, "claude").read_text()


def test_a_link_is_recorded_not_copied_and_a_junction_counts_as_a_link(
    kit: Kit, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Review r2: copying a link needs the symlink privilege on Windows, and a
    # junction is not is_symlink(), so it was adopted and written through.
    kit.setup("0.1.0")
    target = _skill(kit, "codex").parent
    checkout = _link_to_checkout(kit, target)
    (backup,) = inst._take_backups(kit.layout, [target])
    assert backup.copy is None and backup.link == str(checkout)
    assert not any(kit.layout.backup_dir.iterdir())
    assert Backup.decode(backup.encode(), "b") == backup

    junction = kit.tmp / "junction"
    junction.mkdir()
    real = Path.is_junction
    monkeypatch.setattr(
        Path, "is_junction", lambda p: p == junction or real(p), raising=True
    )
    assert sk.through_link(junction, [])
    made: list[tuple[Path, str, bool]] = []
    monkeypatch.setattr(
        inst, "make_link", lambda p, text, junction: made.append((p, text, junction))
    )
    monkeypatch.setattr(inst, "remove", lambda p: None)
    gone = kit.tmp / "replaced"
    inst._restore((Backup(gone, None, "C:\\\\checkout\\\\skill", True),))
    assert made == [(gone, "C:\\\\checkout\\\\skill", True)]
