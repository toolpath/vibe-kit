# 0003. Per-user install with a private uv and Python and a prebuilt wheel

Status: Accepted. Open: macOS signing, Windows. Amended by [0014](0014-two-installs.md): users
install with the Claude Code plugin or the Fusion add-in folder; this ZIP stays for development.

## Context

A machinist has desktop Fusion and a coding agent. They do not have Python, uv, Git or Node. A
Python virtual environment holds absolute paths, so it cannot move. The kit must run offline after
setup, survive a failed upgrade and never touch customer jobs.

## Decision

- One ZIP per platform (`macos-arm64`, `windows-x64`). It holds a double-click setup launcher, the
  official uv binary, the project's lock inputs, skills and job template, the kit wheel, the
  assembled add-in and the licenses.
- uv is pinned (0.13.1) with per-platform SHA-256 digests in `packaging/uv-release.toml`. The file
  is not called `uv.toml` because uv would read that as its own configuration.
- Setup sets uv's Python, cache and environment folders under the kit root and uses managed
  CPython only. It runs `uv python install`, then `uv sync --locked --no-dev --no-install-project
--inexact`, then installs the prebuilt wheel with `uv pip install --offline --no-deps`. The
  wheel's digest in `bundle.json` is checked first.
- Releases install side by side in `releases/<version>/{project,venv,addin}`. One file,
  `active.json`, selects the version. The launcher reads only that file and runs the release's
  interpreter with `-I`. It needs no uv and no network.
- Setup is one transaction over the launcher target, the launcher, the add-in, the skills and
  `installed.json`. A journal and a backup let it roll back all four together. The previous release
  stays until a Fusion handshake from the new add-in confirms it (`camkit doctor`).
- Repair, upgrade and uninstall touch only files the kit recorded. Edited skills and added files
  stay. Workspaces are never touched.
- Setup prints every folder it will write, and where each choice came from, before writing. An
  upgrade reuses the add-in and skills folders the current install recorded. With `CAMKIT_HOME`
  set (a scratch root), setup refuses (`targets_required`) unless `--addins-dir`,
  `--claude-skills-dir` and `--codex-skills-dir` are all given, so a test install can't overwrite
  the user's real add-in and skills. A relative `CLAUDE_CONFIG_DIR` is refused.

## Consequences

- Deviation from the original plan, which used `uv sync --locked --no-dev --no-editable`. That
  command builds the kit at install time with a build backend fetched from a package index, and
  `uv.lock` does not hash build dependencies. The prebuilt wheel avoids both.
- `--inexact` exists because a failed rerun of the same version once uninstalled the kit (found in
  install acceptance, fixed).
- The first setup needs internet (about 25 MB of Python plus the locked packages).
- macOS: Gatekeeper rejects the unsigned `.command` (`spctl`). A Developer ID signed and notarized
  launcher is required before macOS counts as supported. README documents the manual workarounds.
- Windows launchers are built and unit tested but have never run on Windows.
- A real release must be built from a clean `cam-kit-v<version>` tag. `build_dist.py` refuses a
  dirty tree or a `--dev` add-in unless `--allow-dirty` is given.
