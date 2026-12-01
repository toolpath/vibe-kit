# Working on the kit

The README is for people using the skills through an agent. This page is for people changing the
kit.

## Layout

| Path | What |
| --- | --- |
| `skills/` | The skills and their reference notes |
| `.claude-plugin/`, `.mcp.json` | Claude Code plugin manifest, single-plugin marketplace, and the Fusion MCP entry |
| `src/camkit/`, `pyproject.toml` | The `camkit` package and command: Engine client, CAM export reader, workspace, maps, verify, Fusion client |
| `engine/region_mesh.py` | Where each region lies, from the analysis mesh (used by `loader.py`) |
| `loader.py` | The one module a script run inside Fusion imports |
| `tp_import/` | The importer: CAM export to Fusion setups, tools and operations |
| `verify/` | Gouge and uncut-surface check of tool motion against the part |
| `tests/`, `fusion_tests/` | Unit tests (pytest); tests that run inside Fusion |
| `docs/design-patterns.md` | The patterns this repository uses |

## Running a local copy

```sh
git clone https://github.com/toolpath/vibe-kit.git
claude --plugin-dir ./vibe-kit
```

## Checks

The project uses [uv](https://docs.astral.sh/uv/) and Python 3.13 (`.python-version`). CI runs the
same steps (`.github/workflows/ci.yml`).

```sh
uv sync --locked
uv run --locked ruff format --check .
uv run --locked ruff check .
uv run --locked mypy
uv run --locked pytest -q
claude plugin validate .
```

The older code (`tp_import/`, `verify/`, `devtools/`, `loader.py`, `engine/region_mesh.py` and
their unit tests in `tests/test_*.py`) is outside ruff and mypy. Its unit tests run in a pytest
session of their own, listed in `pyproject.toml` and the CI workflow, because its top-level package
names clash with test packages.

`fusion_tests/` run inside Fusion.

## The commands behind the skills

Planning goes through `uv run camkit` and the recipes in `skills/toolpath-cam-plan/recipes/`. Set
`TOOLPATH_API_KEY` (or run `camkit auth set`) and, for an environment other than production,
`TOOLPATH_API_URL`. The `toolpath-fusion` and `toolpath-verify` skills still name the removed
`engine/toolpath.py` runner.

```sh
uv run --locked python -m verify.report out/part/run-1
```

Loading into Fusion goes through Fusion's MCP server and `loader.py`; see
`skills/toolpath-fusion/SKILL.md`.

## Where the importer came from

`tp_import/`, `fusion_tests/`, `devtools/` and six files in `tests/` are a copy of
[toolpath/f360-experiments](https://github.com/toolpath/f360-experiments) at `main`, commit
`666be90e3523b7da92be563e76a20e56f05c09e7` (2026-11-17), plus that repository's unmerged branch
`import-pass-failures`.

The importer may be changed here. A change that belongs upstream should go back as a pull request
to f360-experiments.
