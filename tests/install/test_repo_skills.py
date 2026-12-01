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
    assert "toolpath-fusion-python" in names and "toolpath-cam-apply" in names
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
