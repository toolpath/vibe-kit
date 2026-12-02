# Working on the kit

The README is for people using the skills through an agent. This page is for people changing the
kit.

## Layout

| Path | What |
| --- | --- |
| `skills/` | The skills and their reference notes and recipes |
| `src/camkit/`, `pyproject.toml` | The `camkit` package and command: Engine client, CAM export reader, workspace, maps, verify, Fusion client, installer |
| `fusion-addin/ToolpathCAMKit/` | The Fusion add-in: entry point, manifest and `camkit_host/` (the kit's handlers, first-use setup and the setup dialogs) |
| `fusion-addin/stubs/adsk/` | Checked stubs of the Fusion API members the add-in uses |
| `packaging/` | `assemble_addin.py`, `build_dist.py`, `update_marketplace.py`, the pinned upstream (`upstream.toml`) and uv (`uv-release.toml`), the setup launchers, the Claude Code plugin's files (`plugin/`) |
| `.claude-plugin/marketplace.json` | The marketplace entry on `main`: the release ZIP's URL and SHA-256 ([0014](decisions/0014-two-installs.md)) |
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

pytest dumps every thread's stack when a test runs over 300 seconds (`faulthandler_timeout`), and
the CI job stops after 30 minutes. `Fusion.connect(..., read_timeout_s=...)` bounds the wait for a reply
to a call that names no timeout.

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

Afterwards put the release add-in back (run setup again from a release build: `repair` keeps
files it did not install) and restart Fusion. These tests replace vibe-kit's `fusion_tests/`, which
ran inside Fusion through its own runner.

## Build the plugin and add-in tree

Both installs ([0014](decisions/0014-two-installs.md)) start from one built tree. There is no
release yet, so it is built here:

```sh
uv run --locked python packaging/assemble_addin.py            # build/addin/ToolpathCAMKit
uv run --locked python packaging/build_dist.py --tree \
  --addin build/addin/ToolpathCAMKit --out dist                # dist/vibe-kit and its ZIP
uv run --locked python packaging/assemble_addin.py --dev --install   # dev add-in into Fusion
```

Add `--allow-dirty` to `build_dist.py` for a local build with uncommitted changes. `dist/` then
holds `vibe-kit/`, `vibe-kit-<version>.zip` (that folder, the release asset) and its `.sha256`.
`dist/vibe-kit/` is the Claude Code plugin and a marketplace of itself:

| Path | What |
| --- | --- |
| `.claude-plugin/plugin.json`, `marketplace.json` | The plugin `vibe-kit` at the kit's version; the marketplace's one entry is `./` |
| `hooks/hooks.json` | A session-start hook that marks `bin/camkit` executable |
| `bin/camkit`, `bin/camkit.cmd` | The agent's `camkit` while the plugin is enabled: runs the installed launcher, or sets the kit up first |
| `skills/` | The four skills, rendered for the plugin: plain `camkit`, recipe paths under `${CLAUDE_SKILL_DIR}` |
| `ToolpathCAMKit/` | The folder to point Fusion at: the assembled add-in plus `kit/` (`bundle.json`, the wheel, the locked project, licenses, and `uv-pin.<platform>` for `bin/camkit`) |

`--folder` instead of `--tree` writes only `dist/ToolpathCAMKit` and a ZIP of it, without the
`uv-pin` files.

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
  not a release. Each ZIP carries a `.sha256`.
- Before handing a ZIP out, check it with `shasum -c`, and scan its files and the wheel inside it
  for user paths, user names, API keys, `.env`, workspaces, SQLite files and bytecode. The pinned uv
  binary carries its own build paths; nothing else may.
- To raise a pin: change `packaging/upstream.toml` or `packaging/uv-release.toml`, recompute the
  digests, and rerun the live smoke on each supported OS. To raise the SDK, change
  `tool.uv.sources` and `uv.lock`, then redo decoding against a real response.
- A release needs the manifest `version`, `ADDIN_VERSION` in `camkit_host/constants.py`, the
  project version and `camkit.__version__` to agree. Setup and doctor compare them.

## How first use sets the kit up

Both installs run the same steps, written once in `camkit_host/bootstrap_core.py` (what to do, as
data) and `camkit_host/bootstrap.py` (doing it; standard library only). Setup downloads the pinned
uv and checks its digest, has uv install the kit's Python and the locked packages into
`<kit root>/releases/<version>/`, checks and installs the kit wheel, then runs
`python -m camkit.install setup`, which installs the `camkit` launcher, the add-in and the skills.
Command output goes to `<kit root>/runtime/bootstrap.log`.

- **The add-in** (`--mode addin`) runs it on a worker thread after the user answers Yes. Setup uses
  the add-in's folder in place (`--addin-in-place`), never copies or changes it, and writes the
  skills for Claude Code and Codex.
- **The plugin's `bin/camkit`** runs the installed launcher when the kit is set up at the plugin's
  version or newer. Otherwise it downloads uv with `curl` and checks its digest, has uv install the
  kit's Python, and runs `bootstrap.py --mode plugin` with it. Setup copies the add-in into Fusion's
  add-ins folder (`--addin-source`), writes no Claude Code skills (`--no-claude-skills`) and the
  Codex skills. If Fusion's add-ins folder does not exist yet, setup completes and `camkit repair`
  installs the add-in later. A lock, `<kit root>/setup.lock`, lets one call set up at a time.

`camkit repair`, `camkit install-skills` and `camkit uninstall` work on either install. The kit
root defaults to `~/Library/Application Support/Toolpath/CAMKit` on macOS and
`%LOCALAPPDATA%\Toolpath\CAMKit` on Windows; `CAMKIT_HOME` overrides it.

## Try both installs without touching your own setup

With `CAMKIT_HOME` set, setup refuses (`targets_required`) unless it is told every per-user folder
it would write, so a scratch run never writes the real add-in or skills. Both runs below download
uv, Python and the packages for real. Build the tree first, without `--dev`: a development add-in
can't be set up in place.

```sh
S=$(mktemp -d); mkdir -p "$S/addins" "$S/claude" "$S/codex"

# The plugin's first use: copies the add-in to $S/addins, Codex skills to $S/codex.
CAMKIT_HOME="$S/plugin-kit" CAMKIT_SETUP_ADDINS_DIR="$S/addins" \
  CAMKIT_SETUP_CODEX_SKILLS_DIR="$S/codex" dist/vibe-kit/bin/camkit doctor

# The add-in's first use, as a script: the folder in place, skills to $S/claude and $S/codex.
CAMKIT_HOME="$S/addin-kit" python3.13 -I dist/vibe-kit/ToolpathCAMKit/camkit_host/bootstrap.py \
  --folder dist/vibe-kit/ToolpathCAMKit --mode addin \
  --claude-skills-dir "$S/claude" --codex-skills-dir "$S/codex"
```

`bootstrap.py` runs with any Python 3.13, prints each step to stderr and exits 0 once the kit is
set up. `--root` defaults to `CAMKIT_HOME`; set `CAMKIT_HOME` rather than only `--root`, since
setup's own kit root comes from it. `--addins-dir` is the add-ins folder for `--mode plugin`. The
plugin's `bin/camkit` reads the folders from `CAMKIT_SETUP_ADDINS_DIR` and
`CAMKIT_SETUP_CODEX_SKILLS_DIR`; the add-ins folder must exist.

To try the real installs instead: `claude plugin install vibe-kit --marketplace
"$PWD/dist/vibe-kit"`, or in Fusion **Utilities > Scripts and Add-Ins > Add from device** and
`dist/vibe-kit/ToolpathCAMKit`. Those write your own add-in and skills folders.

## Release

1. Raise the version: the manifest `version`, `ADDIN_VERSION`, the project version and
   `camkit.__version__` (see above). Merge to `main`.
2. Push a `cam-kit-v<version>` tag. `.github/workflows/release.yml` runs the CI gate, assembles the
   add-in, runs `build_dist.py --tree`, and creates the GitHub release with `vibe-kit-<version>.zip`
   and its `.sha256`.
3. It then runs `packaging/update_marketplace.py` and opens a pull request (branch
   `release/marketplace-<version>`) that points `.claude-plugin/marketplace.json` at that ZIP and
   its SHA-256. Someone must merge it: until then, `--marketplace toolpath/vibe-kit` installs the
   previous release. The pull request is opened with the workflow's default token, so CI does not
   run on it by itself (CI can be started by hand on its branch). Check its URL and digest against
   the release's `.sha256` before merging.

No release has been made yet. The marketplace entry on this branch names a placeholder
(`cam-kit-v0.1.0`, an all-zero digest). Outside Toolpath, the plugin installs only once the
repository is public.

## The ZIP setup script (kept for development)

The earlier install, one ZIP per platform with a setup script ([0003](decisions/0003-per-user-install.md)),
still builds and works. Users install with the two methods above instead.

```sh
uv run --locked python packaging/build_dist.py --platform macos-arm64 \
  --addin build/addin/ToolpathCAMKit --out dist                # ZIP and .sha256
cd dist
shasum -a 256 -c toolpath-cam-kit-0.1.0-macos-arm64.zip.sha256
unzip toolpath-cam-kit-0.1.0-macos-arm64.zip
```

Use the version in `pyproject.toml` for `0.1.0`. The launcher, `Set up Toolpath CAM Kit.command`
(`.cmd` on Windows) in `Toolpath CAM Kit 0.1.0`, runs the same steps as first use above with the
add-in copied from the ZIP. It is not signed, so macOS blocks a double-click: right-click it and
choose **Open**, or choose **Open Anyway** in **System Settings > Privacy & Security**, or run it
from a terminal. Without a terminal it skips its pauses and the key prompt. Setup lists every
folder it will write. Rerunning a newer ZIP's launcher updates the kit and puts the skills where
the current install put them; `--claude-skills-dir` and `--codex-skills-dir` choose other folders.
A scratch run names every per-user folder:

```sh
CAMKIT_HOME=/tmp/kit "dist/Toolpath CAM Kit 0.1.0/Set up Toolpath CAM Kit.command" \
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

Where vibe-kit's earlier importer and the kit's executor treat an operation family differently
(leads, scallop overlap, holds), the one that generates cleaner on the same parts wins
([0013](decisions/0013-merge-with-vibe-kit.md)). No comparison has been run yet.
