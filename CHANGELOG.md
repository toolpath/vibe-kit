# Changelog

## Unreleased: first public build

### New

- Works with three Fusion servers: Fusion's built-in MCP server, the Fusion-Essentials add-in, and
  a CAM Kit server. The kit finds whichever is running.
- `fusion_run.py` commands: `look`, `export-step`, `library`, `which`, `script`, `load`,
  `generate` and `wait`, beside `check`.
- Loading into your own assembly: a named part (or a copy of a part from a linked design), into
  named setups, with your stock and fixtures.
- Progress and logs: `progress.json` while a load runs, and `status-history.jsonl`,
  `transport-errors.jsonl` and `timings.jsonl` after.
- Codex install (`codex plugin add`).
- The agent may create and change Fusion operations directly, in place, and checks its own work.
- Plan summaries list long runs of back-to-back actions with one tool (`sameToolRuns`).
- The Toolpath Chat add-in for Fusion, as a preview (see the README).
- A document that already has setups or workholding: `look` says whose each setup is (`madeBy`),
  which way it faces, its stock and its fixtures, with a `camNote` on the person's own; a load's
  result carries `workholding` saying Toolpath did not consider them; and `fusion_run.py mark`
  (`loader.mark_made`) marks setups and operations the agent made so the next load replaces them,
  listing what goes with them; `mark --unmark` takes an agent's mark off.

### Changed

- Removed: the region overlay, colour by feature, and the feature-planning skill.
- The plugin's `fusion` entry is now a local helper (`fusion_mcp.py`) that reaches whichever Fusion
  server is running, in place of a fixed address.
- The gouge check runs as `python3 <kit>/verify_report.py out/<part>/run-N`, from your project.
- Operation counts in summaries leave out notes, suppressed operations and protected operations.
- The agent no longer warns about token usage while planning. When asked, it answers from the rules
  now in `skills/toolpath-plan/references/api-notes.md`: what uses a token and what does not.

### Fixed

- A reply from Fusion that never arrives no longer hangs `check`.
- Operations you made by hand in your own setups survive loading the plan into them again.
- Runs save their CAM export again (Engine API 1.53.0 changed how it is given). A plan with
  several planning jobs saves `cam-export-1.zip`, `cam-export-2.zip`, … instead of `cam-export.zip`.

### Known gaps

- The chat add-in is not packaged: it runs from a clone.
- A part moved since its STEP was exported is not refused; its toolpaths land in the wrong place.
- Not yet run in a live Fusion session: full loads through a CAM Kit server and Fusion-Essentials,
  and copying a part from a linked design, among others.
