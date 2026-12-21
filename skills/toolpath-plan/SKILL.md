---
name: toolpath-plan
description: Plan how to machine a part with the Toolpath Engine API and iterate on that plan. Use this whenever someone has a STEP file or CAD part and wants a machining plan, cycle time, setup count, tool list, or a quote basis from Toolpath, or wants to change an existing Toolpath plan (different machine, stock, workholding, tool library, a forced or forbidden setup direction, "machine this face from that side"), and for any 3+2, 3+1 or 5-axis positional request, such as a machine that tilts its tool, a single-setup plan or "hold this face and machine the rest". Also use it to compare two plans or to find out why a face is not machined.
---

# Planning a part with Toolpath

Toolpath analyzes a part (regions, features, candidate directions) and plans it: setups, operations,
tools, toolpaths and machining time. Planning takes seconds, so the way to answer "what if" is to
plan again with one thing changed and compare, not to reason about what the planner would do.

Everything here goes through one command-line tool, `engine/toolpath.py`, in the kit root. It
needs Python 3.9+ and nothing else.

**The kit root** is `${CLAUDE_PLUGIN_ROOT}` when the kit is installed as a Claude Code plugin. If
that text shows here unexpanded (Codex, or a plain clone), the kit root is two folders above this
file (the folder that holds `loader.py`). `<kit>` below stands for its absolute path. Results go to `./out` in the directory you run from, so run
from the person's project, or pass `--out <dir>`; an installed kit's own folder is a cache and not
a place for results.

## Setup

```sh
export TOOLPATH_API_KEY=tp_...            # or TOOLPATH_API_KEY_FILE=/path/to/file
export TOOLPATH_API_URL=https://api.toolpath.com   # the default; set it for another environment
```

Keys come from the Toolpath Portal, and only an organization admin can create one. Never write a
key into a file, a command you echo back, or your reply.

## The loop

```sh
python3 <kit>/engine/toolpath.py analyze part.step            # once per part
python3 <kit>/engine/toolpath.py plan part                    # run-1, with engine/defaults.json
python3 <kit>/engine/toolpath.py summary part                 # read the plan
python3 <kit>/engine/toolpath.py plan part --overrides change.json   # run-2: one thing changed
python3 <kit>/engine/toolpath.py plan part --plan-only               # the plan alone: no toolpaths, no times
python3 <kit>/engine/toolpath.py toolpaths part                      # ...then its toolpaths, into the same run
python3 <kit>/engine/toolpath.py diff part run-1 run-2        # what moved
```

When the part is open in Fusion and there is no STEP file to hand,
`python3 <kit>/fusion_run.py export-step <path>.step` writes one in Fusion's world coordinates (add
`--part "Occurrence:1/Body"` to pick a body in an assembly; `python3 <kit>/fusion_run.py look` lists them).
The path is yours to choose: somewhere in the person's project (the chat panel's working folder
keeps them in `step/`). If the person has the file already, its path will do.

Each plan is saved under `out/<part>/run-N/` with the request that produced it, so runs are the
history. Planning again never re-uploads or re-analyzes. Do not bring up token usage unless the
person asks; planning is ordinary work here, not something to warn about or seek permission for.
When they do ask, answer from "Token usage" in `references/api-notes.md`, and from nothing else.

Change one input per run. On the first day of using this, three inputs were changed at once, the
plan got worse, and it took two more runs to find which one did it.

`plan` plans and calculates toolpaths in one job. `--plan-only` stops at the plan: setups,
directions, features, tools and issues, in seconds, with no machining time and nothing to load
into Fusion yet. Use it when the person wants to see or shape how the part will be machined
before committing, then `toolpaths` to calculate that
plan as it stands. `summary` says which kind a run is (`toolpaths`).

## Reading a plan

`summary` prints one JSON object. What to look at, in this order:

1. **`refusedCount`, `issues`, `unmachined`, `untouchedRegions`, `emptyActions`.** A short machining
   time means nothing if material is left. A plan can report no issues and still leave faces uncut;
   `untouchedRegions` is computed from which regions any operation touches, and it is the honest
   number. For proof against the geometry, use the `toolpath-verify` skill.
2. **`setupCount` and the setup directions.** Each setup is another workholding arrangement. On
   small parts that, not cycle time, drives cost. Report setups and holding separately from time.
3. **`machiningSeconds`, `toolChanges`, `longestActions`.** Tool-change time is not included in the
   machining time even when the request states it, so add `toolChanges × seconds per change`
   yourself and say that you did. On a machine that tilts, a setup also lists its `tilts` and
   `reorientations`, which `toolChanges` does not count.

`sameToolRuns`, when present, lists long runs of back-to-back actions with one tool; such a run can
often be one or two Fusion operations (a 3D Adaptive rough and a Flat or contour finish): use your
judgement on whether to say so, offer it, or do it.

## Changing a plan

An overrides file is a JSON object merged over `engine/defaults.json` at the top level. The
defaults are Aluminum, a 10,000 rpm machine with no tool-change time, a synthetic vise per setup,
Toolpath's own tools, and automatic flat-bar stock; the exact values are in
`references/request-recipes.md`, "What the defaults are". The full set of recipes, with the exact
JSON for each, is in that file. Read it before writing an overrides file. In brief:

| To change | Field |
| --- | --- |
| Spindle limit, tool-change time, tilt for 3+2 | `machine` |
| Stock size or grip allowance | `stock` |
| Vise, vacuum table, or nothing (the API has no custom workholding: a plan never accounts for fixtures in the person's Fusion document); how high the vise grips | `workholding`, `viseGrip` |
| The first setup's direction, or features it must machine | `setupPlan` or `planSpec` |
| The direction a feature is machined from, on a machine that tilts | `planSpec.setups[].features[].direction` |
| A machine, tools or workholding for one setup only | `planSpec.setups[]` |
| Which directions the planner may add | `planSpec.additionalDirections` |
| Real tools from a Fusion library | `toolCrib` after `library` upload |

To change the features of a plan already made (group regions into one feature, machine them from
another setup, skip them, reserve them, add a setup), `python3 <kit>/engine/toolpath.py spec <part>`
edits the run's own spec and writes the overrides file; every flag, what it prints, and what a
refusal means are in `references/request-recipes.md`, "Restating a plan with `spec`".

## Order of operations

The API cannot be told which operation runs last. When the person wants an order Toolpath does not
give (a part-off last, say), planning again does not change that: plan once with the feature
included, load it, and move the operations in Fusion (`operation.moveAfter(other)`; see the
`toolpath-fusion` skill, `references/fusion-operations.md`). Say which ones were moved.

## 3+2 and other multi-axis requests

When someone asks for a 3+2 plan, a single-setup plan on a 5-axis machine, or "hold it here and
machine the rest", read `references/three-plus-two.md` and follow it. The planner does 3+2 itself
when the machine states how far it tilts (`machine.maxTiltDeg`); that file covers choosing the
tilt, the request for a single setup, reading `tilts` and what is left, stating a face's direction,
the held face, loading into Fusion, and the limits that belong in every 3+2 answer.

## "This face" requests

People point at geometry; the API speaks in region indices. To map a face to Toolpath:

```sh
python3 <kit>/engine/toolpath.py regions part --at 12.5 -48.6 11.6           # by the face's centroid, mm
python3 <kit>/engine/toolpath.py regions part --kind Plane --near-area 264   # candidates by area
python3 <kit>/engine/toolpath.py regions part --region 15                    # every feature on it
```

With the face's centroid (Fusion gives it; mm, part coordinates), `--at` lists the five regions
whose centroids lie nearest, each with its distance, centroid, normal and box. It needs the mesh:
run `mesh part` once. A distance near zero with the right kind and area is the face. One CAD face
can be split into several regions, whose centroids then sit apart from the face's: check the boxes.
Without a position, match on kind and area and treat a match as a candidate, not a fact: symmetric
parts have faces of equal area. If two regions fit, say so and ask,
or check which features make sense for the request. The feature list for a region shows every way
the planner can read that face (a wall from −X, the floor of an open pocket from +Y, and so on),
and that list is the menu of what can be asked for.

## Things that are true and not obvious

Read `references/api-notes.md` when a result surprises you. The ones that bite most often:

- **Less grip stock makes plans worse, not better.** The default leaves 1/4 in under the part for
  the vise. Halving it slowed one part and gave another an extra setup and four uncut features.
- **A feature you pin can come back unmachined with no reason given**, and if you also reserved
  its regions for that setup, nothing else cuts them. State the feature first, confirm it is
  machined, and only then reserve regions.
- **Tools from a Fusion library are held under the machine's rpm limit since Engine API 1.51.0**,
  by its release notes, which mark this experimental; before, their presets ran as written, at
  20,000 rpm on a machine stated as 12,000. Report the highest spindle speed a plan uses next to
  its time.
- **3+2 is experimental and leaves things unsaid.** The time counts no tilting, re-orientations
  are not tool changes, and a face the setup could reach can be left with no issue raised.
- **The API has no custom workholding.** A plan is made with a synthetic vise, a vacuum table or
  nothing, and never accounts for fixtures in the person's Fusion document.
- **Material is a class** (`Aluminum`, `LowCarbonSteel`, `StainlessSteel`), not a grade.

## Reporting to the person

Lead with what they asked. Then, without being asked, say what is left uncut, how many setups, and
anything in the result you did not verify. Give times as the plan's machining time plus tool
changes, and name the inputs you chose for them (machine, stock, workholding, tools) the first time.

## Next

- To load a plan into Fusion: the `toolpath-fusion` skill.
- To check a plan for gouges and uncut surface: the `toolpath-verify` skill.
