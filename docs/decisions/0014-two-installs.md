# 0014. Two installs, each complete on its own

Status: Accepted. Amends [0003](0003-per-user-install.md). Open: a first real release, Windows.

## Context

The kit must install and work through exactly two methods, and either one alone sets up
everything, with no other steps or dependencies:

1. `claude plugin install vibe-kit --marketplace toolpath/vibe-kit`
2. Adding the Fusion add-in from a local folder (later, the Fusion App Store)

The first use may download the kit's runtime by itself, and the user enters the API key once.
Both installs need built files that are not in git: the kit's wheel and the assembled add-in,
whose pinned upstream code never lives in git ([0002](0002-pinned-fusion-essentials-host.md)). A
Claude Code plugin's own folder moves on every update, so Fusion cannot be pointed at it.

## Decision

- One built tree, `packaging/build_dist.py --tree`, attached to a GitHub release as
  `vibe-kit-<version>.zip`. It is both the Claude Code plugin (manifests, `bin/camkit`, the
  skills) and, in its `ToolpathCAMKit/` folder, the folder Fusion is pointed at. No built files are
  committed.
- `main` carries `.claude-plugin/marketplace.json` with one plugin whose source is an `archive`:
  the release ZIP's URL and its SHA-256. The release job (`.github/workflows/release.yml`) opens a
  pull request that sets both for each release, so users only get a build `main` names.
- First use bootstraps the runtime with the pinned uv (digest-checked) in both paths through one
  implementation, `fusion-addin/ToolpathCAMKit/camkit_host/bootstrap.py`, which plans from
  `bootstrap_core.py`. The plugin's `bin/camkit` only fetches and checks uv, has it install the
  kit's Python and runs that script; the steps are the ZIP setup script's.
- The add-in asks before downloading anything ("Set up Toolpath CAM Kit?"), then shows progress
  and the result. A worker thread runs setup and hands each step to Fusion's main thread by a
  custom event.
- The plugin copies the add-in into Fusion's add-ins folder. The Fusion install uses its folder in
  place and never copies, rewrites or deletes it. A second copy of the add-in is not started, with a
  notice naming the first.
- Claude Code's skills come from the plugin when it is present: its setup writes none and removes
  unmodified ones an earlier setup wrote. The Fusion install writes them for Claude Code and Codex;
  either install writes them for Codex.
- The key is entered in Fusion (Set API key: the dialog passes it on standard input to the kit's
  own Python, `python -m camkit.auth set --stdin`) or by the user in their own terminal (`camkit
  auth set`, a hidden prompt). The `camkit` command has no way to take a key from a pipe. The agent
  never handles it.

## Consequences

- First use needs the internet once. Claude Code still asks the user to approve the first `camkit`
  command, as for any plugin command. A new add-in loads only at Fusion's next start (or when run
  from Scripts and Add-Ins). Neither can be removed from our side.
- When Fusion has never been started, the plugin's setup completes without the add-in, and
  `camkit repair` installs it after Fusion's first start.
- The repository must be public before anyone outside Toolpath can install the plugin.
- Unverified until a real release: that a GitHub release URL works as an archive source, and
  whether a ZIP install keeps the executable bit of `bin/camkit` (a session-start hook sets it).
- The release pull request does not start CI by itself, because it is opened with the workflow's
  default token.
- The ZIP setup script from [0003](0003-per-user-install.md) remains, for development.
- Not covered: App Store packaging and Autodesk's review, signing, runs on Windows (the `.cmd`
  scripts are written but have never run), a chat inside Fusion.
- Known limits: the Windows scripts have never run and their setup lock has no stale rule; whether
  Claude Code enforces the archive's SHA-256 is unverified until a real release; the session-start
  hook only runs at session start; an older plugin beside a newer kit uses the older plugin's
  skill text.
