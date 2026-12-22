# Changelog

## Unreleased: first public build

### New

- Spotting, drilling, tapping and direct countersinking can use each selected
  hole bottom. Internal thread milling can share one offset from the selected
  cylinders. Helical bores, hole finishes, corner rounds, per-wall contours and
  annular floors can follow different heights. Fusion divides each wall depth
  evenly within the exported maximum stepdown. Chamfers explicitly
  follow their selected edges.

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
- 3+2 plans from Toolpath's own planner, which plans them since Engine API 1.53.0 (experimental):
  a machine's `maxTiltDeg`, `directions --tilt`, and `spec --direction` to say which tilt a face is
  machined from. `skills/toolpath-plan/references/three-plus-two.md` is rewritten around it.
- Plan summaries show each setup's tilts and re-orientations on a machine that tilts, its
  workholding and vise grip, and any pinch points; issues show the passes their features are owed
  (`owed`) and how many of their regions no feature holds (`unattributedRegionCount`).
- A toolpath run saves each vise setup's fixture as `fixture-setup-<idx>.glb`; one that cannot be
  downloaded only prints a warning.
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
- `fusion_run.py load --hold` and the loader's `holds` are removed. A 3+2 setup now comes from
  the plan itself and loads as one Fusion setup, each pass whose tool frame differs from its
  setup's frame with a tool orientation from that tool frame; grouping plan setups into one
  Fusion setup after planning is no longer needed.
- The gouge check takes each operation's tool axis from its tool frame.
- The skills describe Engine API 1.54.1 (kernel 0.40.2): settings per setup, the vise grip, and
  tools from a Fusion library held under the machine's spindle limit, among other changes.
- The agent no longer warns about token usage while planning. When asked, it answers from the rules
  now in `skills/toolpath-plan/references/api-notes.md`: what uses a token and what does not.

### Fixed

- Thread-milling leads stay at the programmed thread ends. A helical lead could dip below a blind hole’s floor.

- A reply from Fusion that never arrives no longer hangs `check`.
- Operations you made by hand in your own setups survive loading the plan into them again.
- Runs save their CAM export again (Engine API 1.53.0 changed how it is given). A plan with
  several planning jobs saves `cam-export-1.zip`, `cam-export-2.zip`, … instead of `cam-export.zip`.

### Known gaps

- The chat add-in is not packaged: it runs from a clone.
- A part moved since its STEP was exported is not refused; its toolpaths land in the wrong place.
- A plan of several planning jobs (`cam-export-1.zip`, …) cannot be loaded with
  `fusion_run.py load`, which reads `cam-export.zip`.
- Not yet run in a live Fusion session: full loads through a CAM Kit server and Fusion-Essentials,
  and copying a part from a linked design, among others.
