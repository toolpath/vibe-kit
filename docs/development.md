# Working on the kit

The README is for people using the skills through an agent. This page is for people changing the
kit.

## Layout

| Path | What |
| --- | --- |
| `skills/` | The skills and their reference notes and recipes |
| `src/camkit/`, `pyproject.toml` | The `camkit` package and command: Engine client, CAM export reader, workspace, maps, verify, Fusion client, installer |
| `fusion-addin/ToolpathCAMKit/` | The Fusion add-in: entry point, manifest and `camkit_host/` (the kit's handlers) |
| `fusion-addin/stubs/adsk/` | Checked stubs of the Fusion API members the add-in uses |
| `packaging/` | `assemble_addin.py`, `build_dist.py`, the pinned upstream (`upstream.toml`) and uv (`uv-release.toml`), the setup launchers |
| `job-template/` | `shop.example.toml` and notes, installed with the kit and never loaded |
| `engine/region_mesh.py` | Where each region lies, from the analysis mesh (used by `loader.py`) |
| `loader.py` | The one module a script run inside Fusion's MCP server imports |
| `tp_import/` | The importer: CAM export to Fusion setups, tools and operations |
| `verify/` | Gouge and uncut-surface check of tool motion against the part |
| `tests/`, `fusion_tests/` | Unit tests (pytest); tests that run inside Fusion |
| `docs/design-patterns.md` | The patterns this repository uses |

The add-in's Fusion API types come from `fusion-addin/stubs`. Fusion's embedded Python is 3.14, so
keep add-in syntax to what both 3.13 and 3.14 accept.

## Checks

The project uses [uv](https://docs.astral.sh/uv/) and Python 3.13 (`.python-version`). CI runs the
same steps (`.github/workflows/ci.yml`).

```sh
uv sync --locked
uv run --locked ruff format --check .
uv run --locked ruff check .
uv run --locked mypy
uv run --locked python packaging/assemble_addin.py
uv run --locked pytest -q
```

The add-in artifact tests import the add-in `assemble_addin.py` built and skip when the upstream
archive is not cached in `build/cache`.

The older code (`tp_import/`, `verify/`, `devtools/`, `loader.py`, `engine/region_mesh.py` and
their unit tests in `tests/test_*.py`) is outside ruff and mypy. Its unit tests run in a pytest
session of their own, listed in `pyproject.toml` and the CI workflow, because its top-level package
names clash with test packages.

`fusion_tests/` run inside Fusion.

## Rebuild the add-in and the download

```sh
uv run --locked python packaging/assemble_addin.py            # build/addin/ToolpathCAMKit
uv run --locked python packaging/assemble_addin.py --dev --install   # dev add-in into Fusion
uv run --locked python packaging/build_dist.py --platform macos-arm64 \
  --addin build/addin/ToolpathCAMKit --out dist                # ZIP and .sha256
```

- `assemble_addin.py` downloads the pinned upstream archive (cached in `build/cache`), verifies its
  digest and every file's digest, checks the file list equals the import closure of the registered
  tools, applies `fusion-addin/patches/*.patch` (none today), overlays the kit's files and adds the
  upstream licenses and notices. `--tarball PATH` or `CAMKIT_UPSTREAM_TARBALL` avoids the download.
  `--addins-dir` picks the install folder.
- `--dev` adds a `.camkit-dev` marker and the fixture's modelling tools. Exploring Fusion uses
  `kit_python` (`Fusion.python`), which every build serves.
- `build_dist.py` needs a clean tree at a `cam-kit-v<version>` tag that matches the project version.
  It checks that `pyproject.toml`, `camkit.__version__` and the add-in manifest agree and that the
  lock is current. `--allow-dirty` is for local builds only: the result records `dirty: true` and is
  not a release. Each platform ZIP carries a `.sha256`.
- Before handing a ZIP out, check it with `shasum -c`, and scan its files and the wheel inside it
  for user paths, user names, API keys, `.env`, workspaces, SQLite files and bytecode. The pinned uv
  binary carries its own build paths; nothing else may.
- To raise a pin: change `packaging/upstream.toml` or `packaging/uv-release.toml`, recompute the
  digests, and rerun the live smoke on each supported OS. To raise the SDK, change
  `tool.uv.sources` and `uv.lock`, then redo decoding against a real response.
- A release needs the manifest `version`, `ADDIN_VERSION` in `camkit_host/constants.py`, the
  project version and `camkit.__version__` to agree. Setup and doctor compare them.

## Install from a download

The ZIP's launcher (`Set up Toolpath CAM Kit.command`, or `.cmd` on Windows) installs uv's Python,
the locked dependencies and the kit wheel into `<kit root>/releases/<version>/`, then runs
`python -m camkit.install setup`, which installs the add-in, the skills for Claude Code and Codex,
and the `camkit` launcher. `camkit repair`, `camkit install-skills` and `camkit uninstall` work on
that install.

The kit root defaults to `~/Library/Application Support/Toolpath/CAMKit` on macOS and
`%LOCALAPPDATA%\Toolpath\CAMKit` on Windows. `CAMKIT_HOME` overrides it. A setup into a
`CAMKIT_HOME` root must name every per-user folder, so a scratch install never writes the real
add-in or skills:

```sh
CAMKIT_HOME=/tmp/kit "dist/unzipped/Toolpath CAM Kit 0.1.0/Set up Toolpath CAM Kit.command" \
  --addins-dir /tmp/kit-addins --claude-skills-dir /tmp/kit-claude --codex-skills-dir /tmp/kit-codex
```

## Work with Fusion live

A Fusion started with `open` does not see a shell variable, and the add-in computes the default
kit root itself, so a live run uses the default root. From source, run the command as
`uv run --locked python -m camkit ...`.

Restart Fusion on macOS (bundle id `com.autodesk.fusion360`):

```sh
osascript -e 'tell application id "com.autodesk.fusion360" to quit'
open -b com.autodesk.fusion360
```

The add-in has `runOnStartup` set and starts with Fusion. Check it with
`uv run --locked python -m camkit doctor`.

- Start and stop failures go to `<kit root>/runtime/addin.log`. Fusion otherwise shows them only in
  its Text Commands panel. `doctor` prints the tail of the log when the add-in is not healthy.
- A discovery record per session is in `<kit root>/runtime/instances/`. A record with no answering
  add-in is stale and is skipped.
- After `assemble_addin.py --dev --install`, restart Fusion (or stop and run `ToolpathCAMKit` in
  Utilities, Scripts and Add-Ins). `doctor --json` shows 41 capabilities and `dev: true`; a release
  build shows 34 and `dev: false` (no modelling tools, so `examples/fixture/create_plate.py` needs
  the dev build).
- `doctor` warns when a release install answers with a development add-in, because `repair` keeps
  files it did not install. `camkit fusion start` launches Fusion and waits for the add-in.
- Fusion can show a dialog (recovered documents, a second instance) that stalls a run. Dismiss it
  by hand.
- Do not commit documents, workspaces, keys or presigned URLs. Fixtures stay synthetic.

## The commands behind the skills

Planning goes through `uv run camkit` and the recipes in `skills/toolpath-cam-plan/recipes/`. Set
`TOOLPATH_API_KEY` (or run `camkit auth set`) and, for an environment other than production,
`TOOLPATH_API_URL`. Anything else in Fusion goes through `kit_python` and the
`toolpath-fusion-python` skill. The `toolpath-fusion` and `toolpath-verify` skills still name the
removed `engine/toolpath.py` runner.

```sh
uv run --locked python -m verify.report out/part/run-1
```

Loading a plan into Fusion still goes through Fusion's built-in MCP server, registered by hand, and
`loader.py`; see `skills/toolpath-fusion/SKILL.md`.

## Where the importer came from

`tp_import/`, `fusion_tests/`, `devtools/` and six files in `tests/` are a copy of
[toolpath/f360-experiments](https://github.com/toolpath/f360-experiments) at `main`, commit
`666be90e3523b7da92be563e76a20e56f05c09e7` (2026-11-17), plus that repository's unmerged branch
`import-pass-failures`.

The importer may be changed here. A change that belongs upstream should go back as a pull request
to f360-experiments.
