"""A fake kit release, download bundle and per-user folders in ``tmp_path``.

Nothing here runs uv or a real interpreter: the self-check is recorded instead.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from camkit.install import ADDIN_ID, ADDIN_NAME, Env, Layout, SetupOptions, setup
from camkit.install.installer import InstallError
from camkit.install.skills import skill_names
from camkit.paths import default_kit_root

PACKAGING = Path(__file__).resolve().parents[2] / "packaging"
if str(PACKAGING) not in sys.path:
    sys.path.insert(0, str(PACKAGING))

# The skills this repository ships, so a fake release installs the real set.
SKILLS = skill_names(Path(__file__).resolve().parents[2] / "skills")
PYTHON_VERSION = "3.13.16"


class Crash(BaseException):
    """Stands in for a killed process: setup's rollback does not catch it."""


@dataclass
class Kit:
    """Paths and a recorder for one fake per-user install."""

    tmp: Path
    platform: str = "darwin"
    lines: list[str] = field(default_factory=list)
    checks: list[tuple[Path, str, str]] = field(default_factory=list)
    fail_check: bool = False
    crash_at: str | None = None
    raise_at: str | None = None
    answers: list[str] | None = None
    root: Path | None = None
    """A scratch kit root (as ``CAMKIT_HOME`` makes); else the platform default."""

    @property
    def home(self) -> Path:
        return self.tmp / "home dir"

    @property
    def environ(self) -> dict[str, str]:
        return {"CLAUDE_CONFIG_DIR": str(self.tmp / "claude config")}

    @property
    def layout(self) -> Layout:
        root = self.root or default_kit_root(self.platform, self.home, self.environ)
        return Layout(root, self.platform)

    @property
    def addins(self) -> Path:
        return (
            self.home
            / "Library"
            / "Application Support"
            / "Autodesk"
            / "Autodesk Fusion"
            / "API"
            / "AddIns"
        )

    @property
    def claude_skills(self) -> Path:
        return self.tmp / "claude config" / "skills"

    @property
    def codex_skills(self) -> Path:
        return self.home / ".agents" / "skills"

    def _check(self, python: Path, version: str, python_version: str) -> None:
        self.checks.append((python, version, python_version))
        if self.fail_check:
            raise InstallError("self_check_failed", "the new runtime failed its check")

    def _checkpoint(self, step: str) -> None:
        if step == self.crash_at:
            raise Crash(step)
        if step == self.raise_at:
            raise RuntimeError(f"failed at {step}")

    def _ask(self, prompt: str) -> str:
        assert self.answers, prompt
        return self.answers.pop(0)

    def env(self) -> Env:
        return Env(
            layout=self.layout,
            home=self.home,
            environ=self.environ,
            out=self.lines.append,
            self_check=self._check,
            ask=self._ask if self.answers is not None else None,
            checkpoint=self._checkpoint,
        )

    def stage(self, version: str, *, skills: tuple[str, ...] = SKILLS) -> Path:
        """What the setup launcher leaves: a release with a runtime, and the bundle."""
        project = self.layout.project(version)
        project.mkdir(parents=True, exist_ok=True)
        (project / ".python-version").write_text(f"{PYTHON_VERSION}\n")
        for name in skills:
            d = project / "skills" / name
            (d / "recipes").mkdir(parents=True, exist_ok=True)
            (d / "SKILL.md").write_text(
                f"---\nname: {name}\n---\nRun {{{{CAMKIT}}}} context --json\n"
                f"Bash: {{{{CAMKIT_BASH}}}} doctor\n"
                f"Kit {{{{CAMKIT_VERSION}}}} at {{{{CAMKIT_PATH}}}}\n"
            )
            (d / "recipes" / "inspect.py").write_text(f"# {name} {version}\n")
        python = self.layout.venv_python(version)
        python.parent.mkdir(parents=True, exist_ok=True)
        python.write_text("#!/bin/sh\n")
        bundle = self.tmp / f"bundle {version}"
        addin = bundle / "addin" / ADDIN_NAME
        addin.mkdir(parents=True, exist_ok=True)
        (addin / f"{ADDIN_NAME}.py").write_text(f"VERSION = {version!r}\n")
        manifest = {"id": ADDIN_ID, "version": version, "runOnStartup": True}
        (addin / f"{ADDIN_NAME}.manifest").write_text(json.dumps(manifest))
        return bundle

    def setup(self, version: str, *, addins_dir: Path | None = None) -> None:
        bundle = self.stage(version)
        options = SetupOptions(bundle=bundle, version=version, addins_dir=addins_dir)
        setup(self.env(), options)


@pytest.fixture
def scratch(tmp_path: Path) -> Kit:
    """A kit whose root ``CAMKIT_HOME`` moved away from the default."""
    k = Kit(tmp_path, root=tmp_path / "Kit Root's Home")
    k.addins.mkdir(parents=True)
    return k


@pytest.fixture
def kit(tmp_path: Path) -> Kit:
    k = Kit(tmp_path)
    k.addins.mkdir(parents=True)
    return k


@pytest.fixture
def addin_version() -> Callable[[Path], str]:
    def read(folder: Path) -> str:
        manifest = json.loads((folder / f"{ADDIN_NAME}.manifest").read_text())
        version = manifest["version"]
        assert isinstance(version, str)
        return version

    return read
