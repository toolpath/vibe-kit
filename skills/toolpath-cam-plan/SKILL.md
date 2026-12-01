---
name: toolpath-cam-plan
description: Answer questions about the part open in Autodesk Fusion and plan its machining with the Toolpath CAM Kit (what is open, its features, top-only versus multi-setup plans, 3+2 or single-setup plans, shortfalls, toolpath calculation, which faces an action or operation machines). Use only when the user asks about a live Fusion part, a STEP file to analyze with the Toolpath Engine, or Toolpath CAM planning. Do not use for unrelated code, CAD or Toolpath work.
---

# Toolpath CAM plan

Toolpath CAM Kit {{CAMKIT_VERSION}}. Run every kit command through the launcher exactly as written:
`{{CAMKIT}}`. It works from any folder and needs no files in the user's project. Recipes are in this
skill's `recipes/` folder; read one before writing a script, and pass its absolute path.

No typed tool for what the user asks (machines, posts, NC programs, templates, simulation, any
other Fusion API)? Use the companion `toolpath-fusion-python` skill, and
never tell the user it cannot be done before trying the API.

## 1. Quick questions: read the live document

For "what's open?", "which body is selected?" or "does it have CAM?", run `{{CAMKIT}} context --json`.
It reads the active document, selection, eligible single-solid targets and the `document` handle.
It creates no workspace, calls no Engine and needs no API key. Answer from it and stop.
For tools and face counts, run `{{CAMKIT}} run <skill>/recipes/inspect_open_part.py --faces`
(also local and read-only). `{{CAMKIT}} doctor` checks the install, add-in and key without spending.

## 2. Planning: create or resume the job workspace

Planning needs a saved design. Run `{{CAMKIT}} workspace --document '<handle>' --json` with the
handle from `context`. It returns `workspace_id`, `path` and `created` (false = resumed: earlier
captures, analyses, plans and recipes are reused). The same design always resolves to the same
workspace, from any folder or agent; a copy or Save As gets its own. Re-run `context` at the start
of each request: the user may have switched documents.

## 3. Job scripts: write once, rerun from the saved path

Write ordinary Python against `from camkit import Workspace` and run it pinned to the document.
The script runs inside the workspace folder; stdout is the script's output.

```bash
{{CAMKIT}} run --document '<handle>' --save-as plan_top.py - <<'PY'
from camkit import Workspace
with Workspace.active() as job:
    source = job.capture_selected_component()
    print(source.summary())
PY
```

stderr shows `saved recipe: <path>`. Rerun with `{{CAMKIT}} run --document '<handle>' '<path>' [args]`
and give the user that path. An edited body is saved beside the old one, so every version reruns.
To start from a skill recipe: `{{CAMKIT}} run --document '<handle>' --save-as plan_top_first.py - [args] < <skill>/recipes/plan_top_first.py`.
In PowerShell, pipe a here-string instead: `@'...'@ | {{CAMKIT}} run --document '<handle>' --save-as plan_top.py -`.
STEP-only work runs without a document: `{{CAMKIT}} run <skill>/recipes/analyze_step.py part.step`.

Recipes: `inspect_open_part.py` (live, no Engine), `analyze_step.py` (STEP only), `plan_top_first.py`
(top-only plan, alternative, comparison), `list_features.py` (filter by type/diameter/direction),
`directions.py` (the directions a plan can state; `--add` adds one to the part),
`calculate_toolpaths.py` (the CAM export apply needs), `query_maps.py` (what a face, region,
feature, action, operation, tool or point maps to; unmetered), `colour_features.py` (the part's faces
coloured by feature type; writes to the design with `--go`). The recipes that can spend
(`plan_top_first.py`, `list_features.py`, `directions.py`, `analyze_step.py`,
`calculate_toolpaths.py`) spend only with `--go`: see §6.

## 4. Shop inputs: load them, ask for what is missing

Inputs live in `<workspace>/shop.toml`; the kit never creates it. Fields and units: `references/shop-inputs.md`.

| Step | Needs |
| --- | --- |
| Document question | nothing |
| Analysis | the captured source only |
| Plan | `material`, `stock`, `workholding`; `[library]` is optional (the crib defaults to the document's tool library) |
| Top-only or seeded plan | the above plus `[frame]` (its `z_axis` picks the setup direction) |

`job.shop_inputs(source).missing_for("constrained_plan")` lists what is missing. **Never invent stock, material, workholding or the setup
frame.** Ask the user, then write their values to `shop.toml` (show them the file). If they point at
an existing Fusion setup, read it: `measured = job.measure_setup(source, op_id)` (any operation id in
that setup) and `shop = job.shop_inputs(source, measured=measured)`; measured values fill only inputs
that the script and `shop.toml` leave unset. `remeasure_required` means the part changed or moved
since stock/frame were recorded: ask again for those fields only.

## 5. Analyze once, compare constrained plans

`plan_top_first.py` does all of this. In your own script:

```python
report = job.engine.analyze(source.step)  # reused if already run
top = report.direction_along(source.to_part_direction(shop.frame.z_axis))
first = job.plan(report, shop=shop, only_directions=[top])  # top setup only
print(first.shortfalls.summary(limit=10))
print(first.untouched_regions.summary(limit=10))
# Seed the top setup and let the planner add more:
alternative = job.plan(report, shop=shop, start_directions=[top])
print(first.compare(alternative).summary(limit=10))
```

- `only_directions` allows only the named setups; `start_directions` seeds them and lets the
  planner append more; omit both for an unrestricted plan. Never pass both.
- `direction_not_candidate`: the report lacks that direction. Offer to add it to the part
  (`directions.py --add`, metered; the part keeps it) and plan from the report that has it; never
  silently widen the request. See "A direction the part does not list" in `request-recipes.md`.
- A difference is attributed to a second setup only when the comparison says exactly one was appended.
- The crib is the `[library]` library, else the document's own; omit `crib=`. It is uploaded once
  per content. A changed library is a new crib, so the next `job.plan` is a new (metered) plan.
- Pass tool libraries whole and let the Engine choose the tools and work out feeds and speeds for
  the material. Do not filter a library or second-guess its picks; report which tools the plan used
  (`plan.tools.summary()`). Add `[library.presets]` only when the user asks for the library's own
  cutting data. The kit always sends `fallbackTools=false`, so the Engine never invents a tool.
- Change one input per run (one `shop.toml` field, one direction choice or one library) and compare.
  On the first day of using the Engine this way, three inputs changed at once made a plan worse and
  it took two more runs to find which one did it.
- Print only decision rows: `summary(limit=…)`, `shortfalls`, `compare(...).summary()`, filtered
  features. Never print raw payloads; look up items by id (`plan.actions[id]`, `report.feature(id)`).
- Machine, stock, workholding or direction changes, a face machined a particular way, and their
  caveats: `references/request-recipes.md`. For 3+2, 3+1, a single setup on a 5-axis machine or
  "hold it here and machine the rest", follow `references/three-plus-two.md`. When a result
  surprises you, read `references/api-notes.md` before reasoning about it.

### Read a plan in this order

1. **What it leaves.** `plan.shortfalls` (setup `unmachined` entries and plan issues),
   `plan.untouched_regions` (regions no action names) and, once toolpaths are calculated,
   `result.refused` and `result.empty` (§8). A plan can report no issue and still leave regions
   untouched, and a refused action is not an issue. A short time means nothing if material is left.
2. **Setups and directions** (`plan.setups.summary()`). Each setup is another workholding
   arrangement; on small parts that, not cycle time, drives cost. Report setups apart from time.
3. **Time**, after toolpaths: `result.summary()` (per setup, longest actions). Tool changes are not
   in it: add `plan.tool_changes` × `[machine].tool_change_seconds` yourself and say you did.

## 6. Metered calls: say before you spend

Run a spending recipe without `--go` first. It reuses recorded results, prints each status and stops
at the first metered step with a line `METERED next: <cost>. Nothing was spent.` Tell the user that cost;
rerun with `--go` only after they agree. A `would_spend` error from a reuse-only run means the same.

Every new `engine.analyze`, `job.plan` and `job.calculate_toolpaths` is a metered Engine job; datasheets, tool uploads and
reads of earlier results are not. In a workspace, identical inputs reuse the recorded result; a
changed shop input replans without analyzing again. `refresh=True` pays again. Standalone
`Engine.open()` (e.g. `analyze_step.py`) keeps results in memory, so each run pays. Before running,
tell the user what will be spent ("1 analysis, up to 2 plans") and whether results will be reused.
Do not loop or retry metered calls; a rerun of the same script reattaches to the recorded job.
Engine jobs can take minutes: give the run command a long timeout.
To check first without spending, `job.analysis_status(source)` and `job.plan_status(report, shop=shop,
only_directions=[top])` send no job (only the unmetered key check). Each returns a `CacheStatus`:
print `status.summary()`; `status.metered` is true when the real call may spend. `state` is `cached`,
`in_flight` (reattached, at most one spend), `would_spend`, `would_reuse_part_only` (analysis only),
`failed_previously` or `indeterminate` (both need `refresh=True`, which pays), or `identity_unknown`.
`job.plans().summary()` lists the plans this workspace already recorded (mode, setups, library id).
A script that must never spend opens `Workspace.active(reuse_only=True)`: any call that would queue
a metered job or upload raises `would_spend` before a request is sent.

## 7. Machine limit check

With `[machine].max_rpm` set, check every plan before handing it on:

```python
from camkit.workspace.checks import machine_limit_findings

cap = shop.machine.max_rpm if shop.machine else None
print(machine_limit_findings(first, cap).summary())
```

Each finding names the rule, the observed and allowed rpm, and blocks that action. Status
`not_checked` (no cap) is not a pass. Keep these findings separate from plan shortfalls and DFM.
The Engine does not apply the machine's rpm limit to tools from a Fusion library (their presets
run as written), so a plan can exceed the cap you stated; this check is how you find out.

## 8. Toolpaths and maps

Apply needs the plan's CAM export (every pass: tactic, curves, heights, stocks, feeds), served only
after a toolpath calculation. `job.cam_export(plan)` reads an already calculated one (unmetered) or
returns None; `job.engine.toolpaths_status(plan)` says whether calculating would spend. Then, with
the user's go, `job.calculate_toolpaths(plan)` (metered once; reused after) or
`calculate_toolpaths.py --go`. Nothing else calculates implicitly. The Engine gives the plan's
actions new ids on a calculation; read actions from the plan you have, never from old ids.
Once calculated, `result = job.engine.toolpaths(plan)` is an unmetered read: `result.summary()`,
`result.refused`, `result.empty` (actions with no cutting move), `result.longest()`,
`result.setup_times_s()` and `result.machining_time_s`. `calculate_toolpaths.py` prints them.

`maps = job.maps(report, plan, source=source)` (unmetered, cached) joins Toolpath and Fusion both
ways. Ask it instead of deriving joins: `maps.face(10)`, `maps.region(3)`, `maps.feature(tag)`,
`maps.action(id)`, `maps.operation(native_id)`, `maps.tool(key_or_guid)`, each a view with
`.summary()`, `.of_kind("face")` and `.ids("face", floor="high")`; `maps.summary()` and
`maps.missing` say what was absent (no export, no CAM tree, no probe) and what that costs.

| Confidence | Meaning |
| --- | --- |
| `exact` | Ids the Engine or the kit stated (an ownership marker, a mutation record). |
| `high` | Geometry agrees with every check (probe, sheet match). |
| `medium` | Approximate: an action's regions are its features' regions; an operation re-matched by setup, tool and strategy. |
| `low`, `ambiguous`, `none` | A hint; several candidates (ask the user or check geometry); not found. |

Never assume region index = face index (a test plate numbers them in reverse). `stale_map` means
capture or analyze again, not retry. `maps.region(n)` lists every feature on a region: each is a
reading of that face the planner can use (a wall from -X, an open pocket floor from +Y), so it is
the menu of what can be asked for. When two regions fit the face the user means, say so and ask.

When the user points at a place rather than a face, `query_maps.py --at X Y Z` (Fusion world mm)
lists the five nearest regions by surface distance, each with its box, faces and features. A split
CAD face is several regions: check the boxes before naming one. `colour_features.py` shows the
plan on the part, each face in its feature type's colour (`--go` writes appearances to the design,
`--clear` removes them); run it without `--go` first and tell the user it modifies the document.

## 9. Errors

Scripts and `--json` commands report a stable `code` (and `choices` when there is a choice to make).

| Code | Do this |
| --- | --- |
| `fusion_unavailable` | Ask the user to start Fusion and the Toolpath CAM Kit add-in; run `doctor`. |
| `choose_instance` | Show the `choices`; ask which; rerun with `context --instance <uuid> --json`. |
| `no_active_design` | Ask the user to open (or switch to) the design. |
| `save_required` | Ask once to save the design in Fusion; local reads still work meanwhile. |
| `stale_document` | Another document is active. Rerun `context`, confirm the design with the user. |
| `choose_target` / `unknown_target` | Show the eligible targets; ask the user to select one in Fusion. |
| `missing_shop_input(s)`, `remeasure_required`, `invalid_shop_inputs` | Ask for the named fields; fix `shop.toml` by field path. |
| `missing_api_key` | Ask the user to run `{{CAMKIT}} auth set` in their own terminal (private prompt) or set `TOOLPATH_API_KEY`. Never ask for the key in chat. |
| 401 (`AuthError`) | Key invalid, revoked or expired: same as above. |
| 402 (`PaymentError`) | Credits, quota or spend limit: tell the user; do not retry. |
| 403 (`AccessError`) | The key lacks access (analysis and planning need DFM access): report the route. |
| `job_wait_interrupted`, `timeout`, `transport` | Rerun the same script: it reattaches without paying again. |
| `job_failed`, `indeterminate` | Report it with ids; start a new attempt only if the user asks. |
| `would_spend`, `toolpaths_required` | Nothing was spent. Say what the step costs; with the user's go rerun with `--go`. |
| `direction_not_candidate`, `plan_widened` | Offer a new analysis with `directions=[...]` (metered); never widen silently. |
| `non_unit_direction`, `too_many_directions` | Normalize the direction; a part takes at most 12 added. Add only what the request needs. |
| `kernel_mismatch`, `preparation_unavailable` | Plan and report disagree: replanning is metered; ask. |
| `stale_map`, `report_mismatch` | The body or report changed: capture or analyze again, not retry. |
| `terminal_required` | `auth set` needs the user's own terminal. |
| `loopback_denied`, `filesystem_denied` | See below. |
| any other code | Report the code and message; don't guess a workaround. |

## 10. Permissions

The kit needs localhost access (the Fusion add-in) and the kit folder. If the agent's sandbox denies
either, name the denied resource from the error and request it through the client's normal
permission prompt. Never edit permission settings, sandbox configuration or agent config files.
Don't try to get the answer another way (screenshots, window titles, other tools): stop and report.

## 11. Report honestly

- A plan is not a generated Fusion operation, and a generated path is not physical verification.
  Say which of the three you have (here: a plan only).
- Lead with what the user asked. Then, unasked, say what is left (shortfalls, untouched regions,
  refused and empty actions), how many setups, and what you did not verify. Give time as the
  Engine's machining time plus tool changes, and name the inputs behind it (machine, stock,
  workholding, library) the first time.
- Report every shortfall, untouched region, unmachined feature, unresolved tag and machine-limit
  finding. Never hide or round away an issue, and never present unknown attribution as a cut
  surface: an action naming a region's feature does not prove the region is cut.
- Workholding modes (`thinAir`, `syntheticVise`, `vacuumTable`) are Engine planning assumptions.
  Make no claim about collisions or fixture clearance from them.

This skill writes to Fusion only through `colour_features.py --go` (and `--clear`), and only after
the user agreed. When the user accepts a plan, take it into Fusion with the companion
`toolpath-cam-apply` skill (every pass previewed, applied, generated and verified). For
example, preview without writing: `{{CAMKIT}} run --document '<handle>' <skills>/toolpath-cam-apply/recipes/apply_setup.py --dry-run`.
