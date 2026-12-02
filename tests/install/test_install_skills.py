"""``camkit install-skills``: the active release's skills into Claude Code and
Codex folders, listed first, confirmed, with ownership like setup's."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from camkit import cli
from camkit import install as install_module
from camkit.install import SetupOptions, setup
from camkit.install.state import read_installed

from .conftest import SKILLS, Kit


@pytest.fixture
def installed(kit: Kit, monkeypatch: pytest.MonkeyPatch) -> Kit:
    kit.setup("0.1.0")
    monkeypatch.setenv("CAMKIT_HOME", str(kit.layout.root))
    monkeypatch.setenv("HOME", str(kit.home))
    # The CLI reads sys.platform: give it the kit's, so its default root is
    # the one the fake kit was set up in on any machine.
    monkeypatch.setattr(sys, "platform", kit.platform)
    monkeypatch.setattr(install_module, "run_self_check", lambda *_args: None)
    return kit


def _json(
    capsys: pytest.CaptureFixture[str], *argv: str
) -> tuple[int, dict[str, object]]:
    status = cli.main([*argv, "--json"])
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 1, out
    body = json.loads(out[0])
    assert isinstance(body, dict)
    return status, body


def _dirs(tmp: Path) -> tuple[Path, Path, list[str]]:
    claude, codex = tmp / "new claude" / "skills", tmp / "new codex" / "skills"
    return (
        claude,
        codex,
        ["--claude-skills-dir", str(claude), "--codex-skills-dir", str(codex)],
    )


def test_installs_lists_and_records_then_keeps_edits(
    installed: Kit, capsys: pytest.CaptureFixture[str]
) -> None:
    claude, codex, flags = _dirs(installed.tmp)
    # A skill the release gained after setup ran.
    extra = installed.layout.skills_source("0.1.0") / "toolpath-cam-extra"
    extra.mkdir()
    (extra / "SKILL.md").write_text("---\nname: x\n---\nRun {{CAMKIT}} api search\n")
    status = cli.main(["install-skills", *flags, "--yes"])
    out = capsys.readouterr().out
    assert status == 0
    assert f"Claude Code: {claude / 'toolpath-cam-extra'}" in out
    assert f"installed: {codex / 'toolpath-cam-plan'}" in out
    text = (claude / "toolpath-cam-extra" / "SKILL.md").read_text()
    assert "{{CAMKIT}}" not in text and "bin/camkit" in text
    record = read_installed(installed.layout.installed_file)
    assert record is not None
    paths = {s.tree.path for s in record.skills}
    assert (
        claude / "toolpath-cam-extra" in paths and codex / "toolpath-cam-apply" in paths
    )
    assert (
        installed.claude_skills / "toolpath-cam-plan" in paths
    )  # setup's copies stay owned

    edited = codex / "toolpath-cam-extra" / "SKILL.md"
    edited.write_text("mine\n")
    (extra / "SKILL.md").write_text("---\nname: x\n---\nnew text\n")
    status, body = _json(capsys, "install-skills", *flags, "--yes")
    messages = body["data"]["messages"]  # type: ignore[index]
    assert status == 0 and edited.read_text() == "mine\n"
    assert f"kept_edited: {codex / 'toolpath-cam-extra'}" in messages
    assert "new text" in (claude / "toolpath-cam-extra" / "SKILL.md").read_text()


def test_nothing_is_written_without_confirmation(
    installed: Kit, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    claude, codex, flags = _dirs(installed.tmp)
    status, body = _json(capsys, "install-skills", *flags)
    assert status == 2 and body["error"]["code"] == "confirmation_required"  # type: ignore[index]
    assert str(claude / "toolpath-cam-plan") in body["error"]["message"]  # type: ignore[index]
    assert not claude.exists() and not codex.exists()
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    assert cli.main(["install-skills", *flags]) == 0
    assert "Nothing was installed." in capsys.readouterr().out
    assert not claude.exists()


def test_a_scratch_kit_root_needs_both_folders(
    scratch: Kit, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    claude, codex = scratch.tmp / "claude", scratch.tmp / "codex"
    bundle = scratch.stage("0.1.0")
    options = SetupOptions(
        bundle=bundle,
        version="0.1.0",
        addins_dir=scratch.addins,
        skill_dirs={"claude": claude, "codex": codex},
    )
    setup(scratch.env(), options)
    monkeypatch.setenv("CAMKIT_HOME", str(scratch.layout.root))
    monkeypatch.setenv("HOME", str(scratch.home))
    status, body = _json(capsys, "install-skills", "--yes")
    assert status == 2 and body["error"]["code"] == "targets_required"  # type: ignore[index]
    status, body = _json(
        capsys,
        "install-skills",
        "--claude-skills-dir",
        "rel",
        "--codex-skills-dir",
        "x",
        "--yes",
    )
    assert body["error"]["code"] == "invalid_skills_dir"  # type: ignore[index]


@pytest.mark.skipif(sys.platform == "win32", reason="runs the POSIX launcher")
def test_runs_through_the_installed_launcher_into_the_default_folders(
    tmp_path: Path,
) -> None:
    # Review r1: the launcher always exports CAMKIT_HOME, so install-skills
    # refused every real install with targets_required.
    kit = Kit(tmp_path, platform=sys.platform)
    kit.addins.mkdir(parents=True)
    kit.setup("0.1.0", addins_dir=kit.addins)
    python = kit.layout.venv_python("0.1.0")
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    python.chmod(0o755)
    environ = {
        "HOME": str(kit.home),
        "PATH": os.environ.get("PATH", ""),
        **kit.environ,
    }
    proc = subprocess.run(
        [str(kit.layout.launcher), "install-skills", "--yes", "--json"],
        env=environ,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    messages = json.loads(proc.stdout)["data"]["messages"]
    assert f"unchanged: {kit.claude_skills / 'toolpath-cam-plan'}" in messages
    assert f"unchanged: {kit.codex_skills / 'toolpath-cam-apply'}" in messages


def test_from_plugin_hands_claude_skills_over_until_a_plain_install_skills(
    installed: Kit, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", installed.environ["CLAUDE_CONFIG_DIR"])
    edited = installed.claude_skills / SKILLS[0] / "SKILL.md"
    edited.write_text("mine\n")
    link = installed.tmp / "linked skill"
    shutil.move(installed.claude_skills / SKILLS[1], link)
    (installed.claude_skills / SKILLS[1]).symlink_to(link)
    # No terminal: --yes is enough.
    assert cli.main(["install-skills", "--from-plugin", "--yes"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "Claude Code's skills now come from the Claude Code plugin."
    assert edited.read_text() == "mine\n" and (link / "SKILL.md").is_file()
    assert not any((installed.claude_skills / n).exists() for n in SKILLS[2:])
    assert all((installed.codex_skills / n / "SKILL.md").is_file() for n in SKILLS)
    record = read_installed(installed.layout.installed_file)
    assert record is not None and record.claude_skills_from_plugin
    claude = {s.name for s in record.skills if s.client == "claude"}
    assert claude == {SKILLS[0]}  # the edited copy stays recorded

    # Sticky: a setup that would write Claude Code's skills (an upgrade) doesn't.
    (installed.claude_skills / SKILLS[1]).unlink()
    installed.setup("0.2.0")
    assert not any((installed.claude_skills / n).exists() for n in SKILLS[1:])
    record = read_installed(installed.layout.installed_file)
    assert record is not None and record.claude_skills_from_plugin

    # A plain install-skills writes them again and clears the flag.
    assert cli.main(["install-skills", "--yes"]) == 0
    assert all((installed.claude_skills / n / "SKILL.md").is_file() for n in SKILLS)
    record = read_installed(installed.layout.installed_file)
    assert record is not None and not record.claude_skills_from_plugin


def test_from_plugin_asks_without_yes_and_takes_no_folders(
    installed: Kit, capsys: pytest.CaptureFixture[str]
) -> None:
    status, body = _json(capsys, "install-skills", "--from-plugin")
    assert status == 2 and body["error"]["code"] == "confirmation_required"  # type: ignore[index]
    status, body = _json(
        capsys, "install-skills", "--from-plugin", "--codex-skills-dir", "/x", "--yes"
    )
    assert status == 2 and body["error"]["code"] == "invalid_arguments"  # type: ignore[index]
    assert all((installed.claude_skills / n).is_dir() for n in SKILLS)
