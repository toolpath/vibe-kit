---
name: toolpath-cam-plan
description: Answer questions about the part open in Autodesk Fusion and plan its machining with the Toolpath CAM Kit (what is open, its features, part size, tool libraries, top-only versus multi-setup plans, 3+2 or single-setup plans, shortfalls, toolpath calculation, which faces an action or operation machines). Start here for "plan this part with Toolpath and load it into Fusion, then check it" - this skill holds the whole order and hands on to toolpath-cam-apply and toolpath-cam-verify. Use only when the user asks about a live Fusion part, a STEP file to analyze with the Toolpath Engine, or Toolpath CAM planning. Do not use for unrelated code, CAD or Toolpath work.
---

# Toolpath CAM plan

Toolpath CAM Kit {{CAMKIT_VERSION}}. Run every kit command through the launcher exactly as written:
`{{CAMKIT}}`. It works from any folder and needs no files in the user's project. Recipes are in this
skill's folder (`{{CAMKIT_SKILL_DIR}}` below), under `recipes/`; read one before writing a script, and pass its
absolute path. The companion skills `toolpath-cam-apply` and `toolpath-cam-verify` are installed
next to this skill's folder.

No typed tool for what the user asks (machines, posts, NC programs, templates, simulation, any
other Fusion API)? Use the companion `toolpath-fusion-python` skill, and
never tell the user it cannot be done before trying the API.

## The whole job, in order

For "plan this part and load it into Fusion, then check it". Every recipe runs as
`{{CAMKIT}} run --document '<handle>' {{CAMKIT_SKILL_DIR}}/recipes/<name>.py [flags]`.

1. `context --json`, then `workspace --document '<handle>' --json` (§1, §2). Planning needs a saved
   design: a STEP file opens unsaved, so ask the user to save it to a project first.
2. Shop inputs (§4): `part_box.py` for the part's size and placement, `tool_libraries.py` to find a
   library. Ask the user for material, workholding, stock, setup frame and library; write `shop.toml`.
3. `plan_top_first.py`: run without `--go`, tell the user the cost, rerun with `--go` after their go
   (§6). It records one or two plans and prints each plan's id.
4. Show the plans and ask which one the user approves (§5). Pass `--plan <id>` to every later recipe.
5. `calculate_toolpaths.py --plan <id>`: the same two runs. Apply needs these toolpaths.
6. `toolpath-cam-apply`: `apply_setup.py --plan <id>` previews and writes nothing; after the user's go
   on the preview, the same command with `--write` builds and generates the operations in Fusion.
7. "Check it": `toolpath-cam-verify` (`check_motion.py --plan <id>`) checks gouges and uncut surface.
   The apply skill's `verify_job.py` only reads the kit's own records back.
8. Tell the user to save the design in Fusion. The kit never saves.

The user's go is needed for: the shop values, each `--go` (spends Engine jobs), `--write` (changes
the Fusion document), an untested pass kind, and saving. A request that states them in advance is
that go (§6).

## 1. Quick questions: read the live document

For "what's open?", "which body is selected?" or "does it have CAM?", run `{{CAMKIT}} context --json`.
It reads the active document, selection, eligible single-solid targets and the `document` handle.
It creates no workspace, calls no Engine and needs no API key. Answer from it and stop.
For tools and face counts, run `{{CAMKIT}} run {{CAMKIT_SKILL_DIR}}/recipes/inspect_open_part.py --faces`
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
To start from a skill recipe: `{{CAMKIT}} run --document '<handle>' --save-as plan_top_first.py - [args] < {{CAMKIT_SKILL_DIR}}/recipes/plan_top_first.py`.
In PowerShell, pipe a here-string instead: `@'...'@ | {{CAMKIT}} run --document '<handle>' --save-as plan_top.py -`.
STEP-only work runs without a document: `{{CAMKIT}} run {{CAMKIT_SKILL_DIR}}/recipes/analyze_step.py part.step`.

Recipes: `inspect_open_part.py` (live, no Engine), `part_box.py` (the part's size and placement),
`tool_libraries.py` (Fusion's tool libraries; read one), `analyze_step.py` (STEP only),
`plan_top_first.py` (top-only plan, alternative, comparison), `list_features.py` (filter by
type/diameter/direction), `directions.py` (the directions a plan can state; `--add` adds one to the
part), `calculate_toolpaths.py` (the CAM export apply needs), `query_maps.py` (what a face, region,
feature, action, operation, tool or point maps to; unmetered), `colour_features.py` (the part's faces
coloured by feature type; writes to the design with `--write`). `--go` means spend and nothing
else: only `plan_top_first.py`, `list_features.py`, `directions.py`, `analyze_step.py` and
`calculate_toolpaths.py` have it (§6). Writes to Fusion use `--write` (here and in the apply skill).

## 4. Shop inputs: load them, ask for what is missing

Inputs live in `<workspace>/shop.toml` (the workspace `path`); the kit never creates it, so a fresh
workspace has none. Fields, units and a starter file: `references/shop-inputs.md`.

| Step | Needs |
| --- | --- |
| Document question | nothing |
| Analysis | the captured source only |
| Plan | `material`, `stock`, `workholding` and a tool library |
| Top-only or seeded plan | the above plus `[frame]` (its `z_axis` picks the setup direction) |

**Never invent stock, material, workholding, the setup frame or the library.** Ask the user, then
write their values to `shop.toml` and show them the file. `job.shop_inputs(source).missing_for("constrained_plan")`
lists what is missing; `plan_top_first.py` stops before any Engine call while something is.

- **Size and placement.** `{{CAMKIT}} run --document '<handle>' {{CAMKIT_SKILL_DIR}}/recipes/part_box.py` prints
  the body's box in part mm (the frame `[stock]` is written in) and in world mm (the frame `[frame]`
  is written in), the Engine's box once the analysis is recorded, and `Capture.summary()` also
  prints the part-to-world placement. It is free and gives facts only. Show the numbers and ask for
  the stock (margins, grip under the part, bar size) and the setup frame (the way the top setup
  faces, normally +Z, and its origin, normally the stock top). Never choose margins yourself.
- **Tool library.** A part opened from STEP has no tools in its document, so `[library]` is needed:
  without it the plan stops with `choose_library` before anything is spent. Only when
  `inspect_open_part.py` shows tools in the document can `[library]` be left out. Find libraries
  with `{{CAMKIT_SKILL_DIR}}/recipes/tool_libraries.py` (`--find TEXT` matches a name or URL; `--location
  local|cloud|hub|fusion`), read one with `--url URL` (tool count, number, type, diameter), show the
  user and ask which. Then write `[library]` with `source = "fusion_library"` and its `url`.
  `plan_top_first.py` reads the library first and prints `tool library: <name>, N tool(s)`.
- **Starting the file.** Write `shop.toml` from the starter in `references/shop-inputs.md`, or copy
  the annotated example `<kit root>/releases/{{CAMKIT_VERSION}}/project/job-template/shop.example.toml`
  (the kit root is two folders above the launcher, `{{CAMKIT_PATH}}`) and replace every value.
  Never leave an example value in.

If the user points at an existing Fusion setup, read it: `measured = job.measure_setup(source, op_id)`
(any operation id in that setup) and `shop = job.shop_inputs(source, measured=measured)`; measured
values fill only inputs that the script and `shop.toml` leave unset. `remeasure_required` means the
part changed or moved since stock/frame were recorded: ask again for those fields only.

## 5. Analyze once, compare constrained plans

`plan_top_first.py` does all of this. In your own script:

```python
report = job.engine.analyze(source.step)  # current analysis, reused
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
  (`directions.py --add`, metered; the part keeps it); never silently widen the request. After an
  add every recipe reads the new analysis, but plans made before it are not used again: plan again
  (`plan_report_changed`). See "A direction the part does not list" in `request-recipes.md`.
- A difference is attributed to a second setup only when the comparison says exactly one was appended.
- The crib is the `[library]` library, else the document's own; omit `crib=`. It is read and
  checked before any spend (`job.check_crib(shop)`) and uploaded once per content. A changed
  library is a new crib, so the next `job.plan` is a new (metered) plan.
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

### Which plan goes on

`plan_top_first.py` records a top-only plan and, when it leaves anything, a top-first one, and prints
`next steps use: --plan <id>` under each. Read both (below), say which you would pick and why, and
**ask the user which they approve**. Pass that id to `calculate_toolpaths.py`, `apply_setup.py`,
`check_motion.py`, `query_maps.py`, `colour_features.py` and the recover recipes. `--plan` takes the
full id, a unique prefix of 8 or more characters, or `top-only`, `top-first`, `free` to state that
request again from the current shop inputs. Without `--plan` the part's one recorded plan is used;
with several the recipe stops with `choose_plan` and lists them. When only one plan was recorded
(the top-only plan left nothing), say so and use it. Never pick one by default. If the
user handed the choice to you, take the one that leaves least, then fewer setups, and say so.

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
at the first metered step with a line `METERED next: <cost>. Nothing was spent.` Tell the user that
cost; rerun with `--go` only after they agree. A `would_spend` error from a reuse-only run means the
same. The cost is a count of Engine jobs ("1 analysis, 1 plan, plus 1 more"). Do not quote a price
or credits: the kit does not know them. A usage limit shows up as 402 (`PaymentError`).

A request can give the go in advance: "you may spend up to 1 analysis, 2 plans and 1 toolpath
calculation". That is the go for steps inside the limit; still run without `--go` first, report the
cost, then spend, and report what was spent. Anything beyond it (a third plan, a new analysis after
a direction add, a changed library) needs a new go. With no stated limit and nobody to answer, stop
at the first `METERED next:` line and report it.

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
plan on the part, each face in its feature type's colour (`--write` writes appearances to the
design, `--clear` removes them); run it without `--write` first (it prints the legend, including
faces left alone or partly uncut) and tell the user it modifies the document. Both recipes need a
recorded plan: pass `--plan <id>`.

## 9. Errors

Scripts and `--json` commands report a stable `code` (and `choices` when there is a choice to make).

| Code | Do this |
| --- | --- |
| `fusion_unavailable` | Ask the user to start Fusion and the Toolpath CAM Kit add-in (`{{CAMKIT}} fusion start`); run `doctor`. |
| `choose_instance` | Show the `choices`; ask which; rerun with `context --instance <uuid> --json`. |
| `no_active_design` | Ask the user to open (or switch to) the design. |
| `save_required` | Ask once to save the design in Fusion (a STEP file opens unsaved: File > Save, into a project); local reads still work meanwhile. |
| `stale_document` | Another document is active. Rerun `context`, confirm the design with the user. |
| `choose_target` / `unknown_target` | Show the eligible targets; ask the user to select one in Fusion. |
| `missing_shop_input(s)`, `remeasure_required`, `invalid_shop_inputs` | Ask for the named fields; fix `shop.toml` by field path. |
| `choose_library`, `empty_tool_library`, `library_unreadable`, `library_not_found`, `invalid_crib` | Nothing was spent. The document has no usable tools or the named library cannot be used: `choose_library` lists Fusion's libraries (location, name, url). Ask which, check it with `tool_libraries.py --url`, and set `[library]`. |
| `choose_plan`, `no_recorded_plan`, `unknown_plan` | Several plans are recorded, none is, or the id is unknown: show the listed plans and ask which; pass `--plan <id>`. Plan first when none is recorded. |
| `plan_report_changed` | The plan was made before a direction was added to the part. Plan again (metered; ask). |
| `missing_api_key` | Never read, ask for or store the key yourself: the user sets it in Fusion (Toolpath CAM Kit > Set API key) or with `{{CAMKIT}} auth set` in their own terminal (private prompt), or sets `TOOLPATH_API_KEY` for an unattended run. |
| 401 (`AuthError`) | Key invalid, revoked or expired: same as above. |
| 402 (`PaymentError`) | Credits, quota or spend limit: tell the user; do not retry. |
| 403 (`AccessError`) | The key lacks access (analysis and planning need DFM access): report the route. |
| `job_wait_interrupted`, `timeout`, `transport` | Rerun the same script: it reattaches without paying again. |
| `job_failed`, `indeterminate` | Report it with ids; start a new attempt only if the user asks. |
| `would_spend`, `toolpaths_required` | Nothing was spent. Say what the step costs; with the user's go rerun with `--go` (`calculate_toolpaths.py --go` for the toolpaths). |
| `direction_not_candidate`, `plan_widened` | Offer a new analysis with `directions=[...]` (metered); never widen silently. |
| `non_unit_direction`, `too_many_directions` | Normalize the direction; a part takes at most 12 added. Add only what the request needs. |
| `kernel_mismatch`, `preparation_unavailable` | Plan and report disagree: replanning is metered; ask. |
| `stale_map`, `report_mismatch` | The body or report changed: capture or analyze again, not retry. |
| `terminal_required` | `auth set` needs the user's own terminal; without one the key comes from `TOOLPATH_API_KEY`. |
| `loopback_denied`, `filesystem_denied` | See below. |
| any other code | Report the code and message; don't guess a workaround. |

## 10. Permissions

The kit needs localhost access (the Fusion add-in) and the kit folder. If the agent's sandbox denies
either, name the denied resource from the error and request it through the client's normal
permission prompt. Never edit permission settings, sandbox configuration or agent config files.
Don't try to get the answer another way (screenshots, window titles, other tools): stop and report.

An unattended run has nobody to approve a prompt. It needs permission to run the launcher (`context`,
`workspace`, `run`, `doctor`, `api`), to read this skill's folder (recipes and references; read access is
enough for the skill folders) and to write `shop.toml` in the workspace folder
(`<kit root>/workspaces`); both are outside the agent's own working folder. A command piped into
another tool or with a `VAR=...;` prefix may be denied where the launcher alone is allowed: run the
launcher on its own. If a command or write is still denied, stop and tell the user which one, so
they can allow it and rerun.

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

This skill writes to Fusion only through `colour_features.py --write` (and `--clear`), and only after
the user agreed. When the user accepts a plan, take it into Fusion with the companion
`toolpath-cam-apply` skill (every pass previewed, applied, generated and verified). For example,
preview without writing, with the `toolpath-cam-apply` skill's `recipes/apply_setup.py` (its folder
is next to this skill's): `{{CAMKIT}} run --document '<handle>' {{CAMKIT_SKILL_DIR}}/../toolpath-cam-apply/recipes/apply_setup.py --plan <id>`.
