# Overview

## What it is

The CAM Kit lets the Claude Code or Codex session on a computer work with the part open in Autodesk
Fusion. It has four parts:

- a Python client for the Toolpath Engine (analysis, feature datasheets, CAM plans, toolpath
  calculation and the plan's CAM export);
- a Python client for Fusion, backed by a small add-in that runs inside Fusion;
- a per-design workspace that joins the two: it translates each pass of the plan's CAM export into
  a native Fusion operation, previews it, writes it, generates it and reads it back;
- maps (`job.maps`) that answer which Fusion faces, operations and tools belong to which Engine
  regions, features, actions and tools, each with a confidence.

Four agent skills teach the agent to use it: `toolpath-cam-plan`, `toolpath-cam-apply`,
`toolpath-cam-verify` (checks the motion against the part) and `toolpath-fusion-python`, which
reaches the rest of Fusion through its Python API with preflight checks, receipts and a call
ledger ([0012](decisions/0012-flexible-fusion-python.md)). The kit never starts a model. A person can run
the same scripts by hand.

## Who it is for

A machinist or programmer with desktop Fusion (Manufacture, milling) and a local coding agent, who
wants to ask questions about the open part, compare a top-only plan with a multi-setup plan, and
put the plan into Fusion as editable setups and operations.

It is not a post processor, a simulator or a machine controller. It does not check collisions or
fixturing. Every generated operation needs review in Fusion.

## The customer flow

1. Install with `claude plugin install vibe-kit --marketplace toolpath/vibe-kit`, or add the
   release's `ToolpathCAMKit` folder in Fusion ([0014](decisions/0014-two-installs.md)). The first
   use (the agent's first `camkit` call, or Yes to the add-in's prompt) downloads the kit's own
   Python and packages and installs the kit, the Fusion add-in and four agent skills for the
   current user.
2. Quit and reopen Fusion. The add-in starts with Fusion.
3. Open a part and save it. A STEP file opens as an unsaved design; planning needs a saved one.
4. Ask the agent from any folder, for example "What part do I have open?". The agent runs
   `camkit context --json`. This is local, free and writes nothing.
5. For planning, the agent resolves the design's workspace and asks for missing shop inputs
   (material, stock, workholding, setup frame, tool library). It reads the part's size with
   `part_box.py` and lists Fusion's libraries with `tool_libraries.py`; a part opened from STEP has
   no tools, so a library is always needed. The answers go in `shop.toml`.
6. The agent runs `plan_top_first.py`. Without `--go` it reuses recorded results and stops at the
   first metered step, saying what it costs (a count of Engine jobs, not a price). With the user's
   go it reruns with `--go`: one analysis, a top-only plan and, when that has shortfalls or
   untouched regions, a plan that may add setups, plus the comparison. The user picks a plan; its
   id goes to every later recipe as `--plan`.
7. Apply needs the plan's CAM export, which exists only after a toolpath calculation (metered).
   The agent runs `calculate_toolpaths.py --plan <id>`, then `--go` once the user agrees.
8. The agent shows a preview (`apply_setup.py --plan <id>`): one row per pass with its status
   (`ready`, `untested`, `blocked`, `unsupported`), every parameter and its origin, the tool, the
   selection, the maps evidence and the tools it will add to the document. Nothing is written yet.
9. On approval (`--write`) the kit adds the plan's tools to the document, creates an owned setup and
   the operations in Fusion, generates their toolpaths and reads each one back.
10. The agent checks the motion against the part (`check_motion.py --plan <id>`).
11. The user reviews in Fusion and saves. Rerunning the recipe creates nothing twice.

## What works today and what does not

Evidence levels:

- **Fixture**: unit tests with synthetic or recorded data. No Fusion, no Engine, no network.
- **Live**: observed on one macOS Apple Silicon workstation, Fusion 2706.1.17 (public channel), the
  production Engine (OpenAPI 1.49.0, SDK 0.26.0, kernel 0.36.0), on one synthetic fixture plate.
  One person, one machine.
- **Pilot**: a customer's real part. None has been run.

| Capability                                                                                                                      | Status                                                         | Evidence                                                    |
| ------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------- | ----------------------------------------------------------- |
| Read the open document, selection and eligible single-solid targets                                                             | Works                                                          | Live and fixture                                            |
| One workspace per saved design, resumed from any folder or agent                                                                | Works                                                          | Live and fixture                                            |
| Capture a component as STEP and reuse it for an unchanged revision                                                              | Works                                                          | Live and fixture                                            |
| Analyze, read datasheets, plan top-only and seeded, compare plans                                                               | Works                                                          | Live and fixture                                            |
| Metered work claimed before it is sent, replay without paying twice                                                             | Works                                                          | Live and fixture                                            |
| Calculate a plan's toolpaths and read its CAM export                                                                            | Works                                                          | Live (one plan) and fixture                                 |
| Build passes natively: facing, adaptive, floor, wall, drill                                                                     | Works: 7 of 7 passes of one plan built and generated `valid`   | Live (one plate) and fixture                                |
| Other milling pass kinds (pocket clearing, helix, chamfer, slot, thread, surface and others)                                    | Translated, built only with `--allow-untested KIND`            | Fixture only                                                |
| 3+2 holds: plan setups in one Fusion setup, each tilted one's operations in a tool orientation of its own WCS                   | Works on the host path                                         | Live (scratch plate) and fixture                            |
| Each later setup continues the stock the one before left; kit notes for passes with no operation                                | Works                                                          | Live (scratch plate) and fixture                            |
| One round of known fixes for what Fusion flags after generation (short leads, lead-out, scallop overlap)                        | Built, never met live                                          | Fixture only                                                |
| Turning                                                                                                                         | Translated and typed, not wired. Never built.                  | Fixture only                                                |
| Trace and unknown tactics                                                                                                       | Not supported. Listed as `unsupported_strategy`, never built.  |                                                             |
| Check the plan's and Fusion's motion against the part (gouges, uncut, holder and rapid contact)                                 | Works                                                          | Fixture; not yet run live end to end                        |
| Find regions by position, colour faces by the feature type the plan machines                                                    | Works                                                          | Live (colouring, scratch document) and fixture              |
| Anything else through Fusion's Python API (`kit_python`): machines, NC programs and posts, templates, folders, stock, libraries | Works, with preflight, receipts and ledger; 8 cookbook recipes | Live (one scratch plate) and fixture                        |
| Machine-limit check on spindle speed before apply                                                                               | Works                                                          | Live and fixture                                            |
| Maps: region to face, feature, action, operation and tool links, both ways, with confidence                                     | Works (interim: region to face is geometric)                   | Live (one plate) and fixture                                |
| Rerun creates zero duplicates, also after the Engine re-mints action ids                                                        | Works                                                          | Live (rerun, also after save and reopen), fixture (re-mint) |
| A hand edit is kept and reported. An authorized `--edit` writes only the named values.                                          | Works                                                          | Fixture                                                     |
| A tab switch during an apply stops the write                                                                                    | Works                                                          | Fixture; live before 0011                                   |
| Recovery after a timeout or killed process (candidates, adopt, release)                                                         | Works                                                          | Fixture only                                                |
| Same-name copy gets its own workspace and copied markers are treated as unowned                                                 | Works                                                          | Fixture; live before 0011                                   |
| Generate and read back the toolpath state and Fusion's warnings                                                                 | Works. A valid path is not a simulation.                       | Live                                                        |
| Install from the ZIP setup script, offline launcher, doctor, repair, upgrade, rollback, uninstall, reinstall on macOS arm64      | Works                                                          | Live                                                        |
| Install with the Claude Code plugin or from the Fusion add-in folder, first-use setup                                           | Both first-use paths ran for real against scratch folders on macOS on 2026-12-02 (plugin path 29 s, add-in path as a script 21 s, 311 MB on disk). Not yet run inside a live Fusion or from a real release. | Live (scratch folders); fixture                             |
| Skill discovery in Claude Code and Codex                                                                                        | Works with a permission grant in each                          | Live                                                        |
| macOS without a Gatekeeper workaround (ZIP setup script)                                                                        | Not yet. The `.command` is unsigned.                           | Live (spctl rejects it)                                     |
| Windows x64                                                                                                                     | Built, never run on Windows                                    | Fixture only                                                |
| Customer pilot on a real part                                                                                                   | Not done                                                       |                                                             |
| Assemblies, multi-solid designs, a machine-specific post, machine control, collision or fixture checks                          | Out of scope                                                   |                                                             |
| Other CAM hosts                                                                                                                 | Not started                                                    |                                                             |

The public plan describes each action by intent, tool and feeds only. Apply therefore builds from
the plan's CAM export, which states every pass's tactic, curves, heights, stocks and feeds. See
[0011](decisions/0011-broad-native-apply.md) and [mapping](mapping.md).

## Known limitations

- **Holds and 3+2.** The CAM export is null for a tilted path, so Toolpath plans each direction as
  its own setup. A hold puts those setups in one Fusion setup with a tool orientation each; where
  Fusion refuses one, that operation is not made and a kit note says so. Run live on the host path
  only, not yet through apply on a real multi-setup plan.
- **Turning.** The translation is ported and typed but not wired: the reader names lathe setups
  only, and they are listed as `unsupported_strategy`.
- **Untested pass kinds.** Only facing, adaptive, floor, wall and drill were built and generated
  live, all on one plate. Pocket clearing, corner round, helix, hole wall, annular floor, chamfer,
  undercut, surface (Fusion scallop or geodesic), spiral, slot, tap and thread milling translate but
  have never run in Fusion. Open chains and sheet-based selections are fixture only.
- **No collision or fixture checks.** Workholding modes (`thinAir`, `syntheticVise`,
  `vacuumTable`) are Engine planning assumptions. Nothing checks the vise, clamps or holder against
  the part.
- **No machine.** The kit's setup has no machine selected, so it is not ready to post. Summaries
  say so.
- **Heights.** Heights are written as WCS z from the export. The Toolpath kernel assumes the faced
  stock, so Fusion's adaptive warns "Top height is below the stock in the cutting area" when the
  setup's stock is taller (observed on the plate). The path still generates. Leads stay at Fusion's
  defaults unless Fusion flags them (then the known fix is written once). The kernel's `LeaveOut`
  shaft-and-holder mode has no match in Fusion's adaptive.
- **Action ids.** Calculating toolpaths gives the plan's actions new ids. The kit keys its
  operations by pass, so reruns stay idempotent, but older markers re-match at `medium`. A stable
  id is an open Engine request.
- **Region to face.** The Engine does not say which face a region came from. The maps match
  regions to faces by geometry (probe points, at most `high`), and an action's regions are its
  features' regions (`medium`). Both are interim until the Engine adds the fields.
- **Tools.** Every tool must come from a library: the document's, or a Fusion library whose tools
  apply copies into the document by GUID. A tool the Engine synthesized is `missing_tool`. Adding
  tools and Manufacture data to a design opened from STEP, and the part-size read of
  `part_box.py`, have not yet run end to end in Fusion.
- **Sheets.** Sheet bodies are imported only when a setup is prepared. A sheet-based pass applied
  later into an existing setup is refused `selection_failed`; rebuild the setup.
- **Cost.** Apply needs one metered toolpath calculation per plan. Whether recalculating an
  unchanged plan bills a full calculation is not documented.
- **Scope.** One saved, single-solid component on a three-axis mill. macOS arm64 tested; Windows
  built but never run.

## Pins

| Item                     | Version                                           |
| ------------------------ | ------------------------------------------------- |
| Fusion (tested)          | 2706.1.17, embedded Python 3.14.7                 |
| Kit runtime              | CPython 3.13.16, uv 0.13.1                        |
| Engine SDK               | `toolpath` 0.26.0                                 |
| Engine API read          | OpenAPI 1.49.0, kernel 0.36.0                     |
| numpy, scipy             | 2.5.5, 1.18.1 (locked; checked by setup)          |
| Fusion-Essentials        | commit `586b34dc32a5ba0a1f49926a2616a10a09bc3f0a` |
| Kit, add-in and protocol | 0.1.0, add-in 0.1.0, protocol 1.0                 |
| Workspace state schema   | 7                                                 |

## Documentation

- [Architecture](architecture.md): layers, process boundaries, patterns, data flow, state,
  identities, security, error codes.
- [Mapping](mapping.md): how Toolpath and Fusion objects are joined, the maps and the gaps.
- [Decisions](decisions/README.md): why it is built this way.
- [Agent guide](agent-guide.md): how an agent should use the kit.
- [Development](development.md): layout, checks, rebuilding, working with live Fusion.
