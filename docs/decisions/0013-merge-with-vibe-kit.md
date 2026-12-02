# 0013. Merge with vibe-kit

Status: Accepted

## Context

Two kits did the same job: the CAM Kit (the `camkit` package, its own Fusion add-in and installer)
and vibe-kit (skills over Fusion's built-in MCP server, a standard-library Engine runner, an
importer copied from f360-experiments and run inside Fusion, run folders on disk). Both ported the
same f360-experiments translation, and each had fixes the other lacked. One repository, this one,
now holds the kit.

## Decision

The CAM Kit's architecture and standards win; vibe-kit's content is kept where it is better,
rewritten to those standards. Where both had the same operation family, the one that generates
cleaner on the same parts wins.

| Area | Kept | Why |
| --- | --- | --- |
| Fusion connection | The kit's add-in and `camkit` ([0001](0001-external-python-and-loopback-addin.md)) | Typed calls, document guards and receipts; no MCP setup per client |
| Agent interface and install | `camkit` plus skills, the per-user installer ([0003](0003-per-user-install.md), [0007](0007-skills-as-agent-interface.md)) | Works for Claude Code and Codex alike; no plugin (a plugin returns in [0014](0014-two-installs.md), built from the kit) |
| Engine calls | The SDK with receipts and replay | Metered work is never paid twice |
| Apply | The executor, ownership and re-apply ([0006](0006-receipts-idempotency-ownership.md), [0011](0011-broad-native-apply.md)) | Reruns create nothing twice; hand edits are kept |
| Translation | Vibe-kit's: holds and tool orientation, continued stock, not-made notes, no scallop boundary overlap, polyline refit, the post-generation fix table, turning (not wired) | Their newer fixes from real parts |
| Verify and maps | The kit's checks, with vibe-kit's empty-operation naming, small left-at-stock counts, Fusion held against Toolpath by depth, depth into the part and area, region placement and colour by feature | Same checks; theirs added cases |
| Plan | The kit's plan commands, with vibe-kit's metrics (untouched regions, tool changes, refused, empty and longest actions) | Better summaries for the user |
| Skill knowledge | Vibe-kit's API notes, request recipes, 3+2 process, Fusion hazards and messages, judging rules | Learned on real parts |
| Tests | Vibe-kit's unit tests as pytest; 13 live tests in `tests/live/` for capture and the holds, not-made, sketch, setup and tool-library cases of its 48 in-Fusion cases | One runner, one gate |
| README | Vibe-kit's getting-started style | Plainer for users |

Dropped: Fusion's built-in MCP server and `.mcp.json`, `loader.py`, the Claude plugin (a plugin returns in [0014](0014-two-installs.md), built from the kit), the raw HTTP
Engine runner, `fallbackTools: true` (the kit asks for tools instead of inventing them), and run
folders (results are recorded per workspace). The merge also dropped:

- CLD import: loading Toolpath's own toolpaths into Fusion as protected operations.
- Tools the Engine makes up when the library lacks one, and the implicit default tool set.
- Automatic stock: the kit takes a placed box from `shop.toml`.
- Planning from a STEP file with Fusion closed: `analyze_step.py` analyzes only; a plan needs a
  saved Fusion design.
- Two groups of the in-Fusion tests: STEP writing (18 cases: moved, nested and hidden occurrences;
  direct, part and assembly designs) and the source guard (10 cases), because the kit keys a body
  by its revision and placement instead of a STEP fingerprint.

## Consequences

- One gate (ruff, mypy strict, pytest) covers everything; nothing is excluded.
- Users install from the release download and get the add-in and all four skills; no Fusion
  preference or MCP registration is needed.
- Porting `fusion_tests/` found that a chain drawing Fusion refused left an empty sketch, so the
  operation was built on nothing. Fixed in the add-in.
- Unverified: the "cleaner on the same parts" comparison for leads, scallop overlap and holds
  needs the support-bar, scallop and pyramid parts with their cached exports (see
  [development](../development.md#comparing-translations-on-the-same-parts)). Until then those
  choices rest on vibe-kit's recorded runs. Turning is ported but not wired.
