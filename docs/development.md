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
| `tests/` | Unit tests (pytest); `tests/live/` runs against Fusion only when asked |
| `docs/` | Overview, architecture (with the patterns the code follows), mapping, agent guide, decisions |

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

## Live tests

`tests/live/` drives a running Fusion through the kit's add-in: holds and tool orientation,
continued stock, refused parameters and selections, kit notes, chord drawing, adopting the user's
setup, library tools, capture, and refusing a stale body. They skip unless `CAMKIT_LIVE=1`, and
then need the development add-in (they build the fixture plate with its modelling tools). Each test
uses a new document and closes it unsaved; nothing calls the Engine.

```sh
uv run --locked python packaging/assemble_addin.py --dev --install   # then restart Fusion
CAMKIT_LIVE=1 uv run --locked pytest -q -p no:cacheprovider tests/live
```

Afterwards put the release add-in back (run setup again from the release download: `repair` keeps
files it did not install) and restart Fusion. These tests replace vibe-kit's `fusion_tests/`, which
ran inside Fusion through its own runner.

## Rebuild the add-in and the download

There is no release page yet: the ZIP is built here and shared by whoever maintains the kit.

```sh
uv run --locked python packaging/assemble_addin.py            # build/addin/ToolpathCAMKit
uv run --locked python packaging/assemble_addin.py --dev --install   # dev add-in into Fusion
uv run --locked python packaging/build_dist.py --platform macos-arm64 \
  --addin build/addin/ToolpathCAMKit --out dist                # ZIP and .sha256
```

- `assemble_addin.py` downloads the pinned upstream archive (cached in `build/cache`), verifies its
  digest and every file's digest, checks the file list equals the import closure of the registered
  tools, applies `fusion-addin/patches/*.patch` (there is no patch folder today), overlays the kit's files and adds the
  upstream licenses and notices. `--tarball PATH` or `CAMKIT_UPSTREAM_TARBALL` avoids the download.
  `--addins-dir` picks the install folder.
- `--dev` adds a `.camkit-dev` marker and the fixture's modelling tools. Exploring Fusion uses
  `kit_python` (`Fusion.python`), which every build serves.
- `build_dist.py` needs a clean tree (a `cam-kit-v<version>` tag on HEAD, if there is one, must
  match the project version). It checks that `pyproject.toml`, `camkit.__version__` and the add-in manifest agree and that the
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
  Utilities, Scripts and Add-Ins). `doctor --json` shows `dev: true` and more capabilities than a
  release build, which shows `dev: false` (it has no modelling tools, so
  `examples/fixture/create_plate.py` needs the dev build).
- `doctor` warns when a release install answers with a development add-in, because `repair` keeps
  files it did not install. `camkit fusion start` launches Fusion and waits for the add-in.
- Fusion can show a dialog (recovered documents, a second instance) that stalls a run. Dismiss it
  by hand.
- Do not commit documents, workspaces, keys or presigned URLs. Fixtures stay synthetic.

## The commands behind the skills

Planning goes through `uv run camkit` and the recipes in `skills/toolpath-cam-plan/recipes/`. Set
`TOOLPATH_API_KEY` (or run `camkit auth set`) and, for an environment other than production,
`TOOLPATH_API_URL`. Anything else in Fusion goes through `kit_python` and the
`toolpath-fusion-python` skill. Checking motion goes through
`skills/toolpath-cam-verify/recipes/check_motion.py` (`Workspace.check_motion`).

A plan goes into Fusion through the kit's apply (`skills/toolpath-cam-apply/SKILL.md`).

## Where the importer came from

The translation in `src/camkit/cam_export/translate/` is a typed port of
[toolpath/f360-experiments](https://github.com/toolpath/f360-experiments) at `main`, commit
`666be90e3523b7da92be563e76a20e56f05c09e7` (2026-11-17), plus that repository's unmerged branch
`import-pass-failures`. Vibe-kit's own importer changes (holds, the polyline refit, no scallop
boundary overlap, the post-generation fix table, turning) were folded in from this repository at
`3452bba` ([0013](decisions/0013-merge-with-vibe-kit.md)).

The importer may be changed here. A change that belongs upstream should go back as a pull request
to f360-experiments.

## Comparing translations on the same parts

Not yet run. Where vibe-kit's earlier importer and the kit's executor treat an operation family
differently (leads, scallop overlap, holds), the one that generates cleaner on the same parts wins
([0013](decisions/0013-merge-with-vibe-kit.md)). It needs the support-bar, scallop and pyramid
parts with their cached `cam-export.zip` files (no Engine call).

1. Open two copies of a part in Fusion. In one, run the earlier importer's `loader.py` (from a
   `3452bba` checkout in a scratch worktree) through the kit: `camkit run --document '<handle>'`,
   which sends it to `kit_python` in write mode. In the other, apply the same plan with
   `apply_setup.py` (`--hold` for the pyramid, as its plan states it). Whether the old loader runs
   unchanged under `kit_python` is part of what is not yet known.
2. Per operation compare the generated state (`valid`, `empty`, warning text), machining time, feed
   and rapid distance (`kit_exec_toolpath_stats`), and gouges and uncut faces from `check_motion.py`.
3. Record the result per family in the decision record.
