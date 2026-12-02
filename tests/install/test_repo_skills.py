"""The skills this repository ships render for both clients, and the Fusion
Python skill's hazard table is the preflight registry."""

from __future__ import annotations

import re
from pathlib import Path

from camkit.fusion.preflight import hazard_table
from camkit.install import skills as sk

SKILLS = Path(__file__).resolve().parents[2] / "skills"
SUBS = sk.Substitutions(
    launcher="'/kit/bin/camkit'",
    launcher_bash="'/kit/bin/camkit'",
    launcher_path="/kit/bin/camkit",
    version="9.9.9",
)


def test_every_shipped_skill_renders_without_placeholders() -> None:
    names = sk.skill_names(SKILLS)
    assert names == (
        "toolpath-cam-apply",
        "toolpath-cam-plan",
        "toolpath-cam-verify",
        "toolpath-fusion-python",
    )
    for name in names:
        rendered = sk.render(SKILLS / name, SUBS)
        assert all(b"{{CAMKIT" not in data for data in rendered.values()), name
        head = rendered["SKILL.md"].decode().split("---")[1]
        assert re.search(rf"^name: {name}$", head, re.M), name
        description = re.search(r"^description: (.+)$", head, re.M)
        assert description is not None and len(description.group(1)) < 1024
    python = sk.render(SKILLS / "toolpath-fusion-python", SUBS)
    assert {"SKILL.md", "references/cookbook.md", "recipes/machines.py"} <= set(python)
    assert len([r for r in python if r.startswith("recipes/")]) >= 6


def test_the_cookbook_hazard_table_is_the_preflight_registry() -> None:
    text = (
        SKILLS / "toolpath-fusion-python" / "references" / "cookbook.md"
    ).read_text()
    block = text.split("<!-- hazards:start -->\n", 1)[1].split(
        "\n<!-- hazards:end -->", 1
    )[0]
    assert block == hazard_table()


def test_the_plan_and_apply_skills_point_to_fusion_python() -> None:
    for name in ("toolpath-cam-plan", "toolpath-cam-apply"):
        text = (SKILLS / name / "SKILL.md").read_text()
        assert "toolpath-fusion-python" in text, name
        assert "never tell the user it cannot be done" in text.lower(), name


def test_the_apply_skill_sends_motion_checks_to_verify() -> None:
    text = (SKILLS / "toolpath-cam-apply" / "SKILL.md").read_text()
    section = text.split("## 7. ", 1)[1].split("\n## 8. ", 1)[0]
    assert "toolpath-cam-verify" in section and "check_motion.py" in section


def test_the_plugin_renders_recipe_paths_through_the_skill_folder() -> None:
    subs = sk.plugin_substitutions("9.9.9")
    for name in sk.skill_names(SKILLS):
        rendered = sk.render(SKILLS / name, subs)
        assert all(b"{{CAMKIT" not in data for data in rendered.values()), name
        text = rendered["SKILL.md"].decode()
        assert "`camkit`" in text and "Kit 9.9.9" in text, name
        assert "<skill>" not in text, name
        # Every recipe path resolves from this skill's folder.
        for rel in re.findall(r"\$\{CLAUDE_SKILL_DIR\}/([\w./-]+\.py)", text):
            assert (SKILLS / name / rel).resolve().is_file(), (name, rel)
    plan = sk.render(SKILLS / "toolpath-cam-plan", subs)["SKILL.md"].decode()
    assert "${CLAUDE_SKILL_DIR}/recipes/plan_top_first.py" in plan
    assert "${CLAUDE_SKILL_DIR}/../toolpath-cam-apply/recipes/apply_setup.py" in plan
    # The installed rendering still names this skill's folder <skill>.
    installed = sk.render(SKILLS / "toolpath-cam-plan", SUBS)["SKILL.md"].decode()
    assert "<skill>/recipes/plan_top_first.py" in installed
