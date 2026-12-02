---
name: toolpath-cam-verify
description: Check, verify or test the motion of a Toolpath CAM Kit plan, and of the Fusion operations the kit applied from it, against the part (gouges, uncut or left-at-stock surface, shank, holder and rapid contact, and how far Fusion's posted motion strays from the plan's). Use when the user asks to check or verify a kit plan or the Fusion operations loaded from it, or whether they gouge, leave material, collide with the part or differ from each other (for example "plan it, load it, then check it"). Not for planning (toolpath-cam-plan) or applying (toolpath-cam-apply).
---

# Toolpath CAM verify

Toolpath CAM Kit {{CAMKIT_VERSION}}. Run every kit command through the launcher exactly as written:
`{{CAMKIT}}`. The recipe is in this skill's `recipes/` folder; read it before running it and pass its
absolute path.

A plan with no issues, and a Fusion operation that generates without a warning, have each been seen
to leave material or cut into the part. This check sweeps each tool along its motion and measures it
against the part's analysis mesh.

## 1. Run it

1. `{{CAMKIT}} context --json`, then `{{CAMKIT}} workspace --document '<handle>' --json`. The plan
   and its toolpaths must be recorded (see `toolpath-cam-plan` §6 and §8). The check never spends:
   it stops with `toolpaths_required` until `calculate_toolpaths.py --go` has run.
2. `{{CAMKIT}} run --document '<handle>' {{CAMKIT_SKILL_DIR}}/recipes/check_motion.py --plan <id>`, with the id
   of the plan the toolpaths were calculated and applied from (`{{CAMKIT_SKILL_DIR}}` is this skill's folder).
   Without `--plan` the one recorded plan is used; with several it stops with `choose_plan` and
   lists them: ask which. `top-only`, `top-first` and `free` also work. In a script:
   `job.check_motion(report, plan)`.
3. It checks Toolpath's own motion (the CAM export) and, for every operation this workspace applied
   from the plan, the motion Fusion posts (generic FANUC post, files in the workspace artifacts; the
   document is not changed). `--toolpath-only` skips Fusion. A part takes seconds to a minute; give
   the command a long timeout anyway. Run it after `apply_setup.py --write` so the Fusion side has
   operations to check; if none were applied, the report lists them as not checked: say so.

## 2. What it checks

- **Gouge**: the tool went past the operation's stock to leave by more than 0.05 mm (`error` when it
  is into the part itself, `warning` when only into the pass's own stock). Measured two ways: the
  surface inside the tool, and the tool's tip and lowest rim inside the part; the finding says which.
- **Uncut**: no cutting move came within 0.08 mm of the stock to leave. When an operation with no
  toolpath machines that region, the finding names it.
- **Left at stock**: only passes that leave stock reached the surface; no finishing pass did.
- **Shank, holder and rapid contact**: the shank or holder inside the part on a fed move, or any
  part of the tool inside it on a rapid.
- **No motion**: an action or posted operation with no cutting move.
- **Deviation**: per pass, how far Fusion's fed motion strays from Toolpath's (p50, p95, max); they
  agree at p95 within 0.1 mm.

## 3. Reading the report

- Each finding has a `severity` (`error`, `warning`, `info`), a `source` (`toolpath` or `fusion`)
  and an `origin`: `plan` when Toolpath's own motion shows it, `import` when only Fusion's does or
  Fusion's is worse by more than the tolerance or over a clearly larger area. A plan problem is the
  Engine's; an import problem is the Fusion operation differing from the plan.
- Findings carry the region's Fusion faces and features (from the maps); use them to say where.
- `expected unmachined` lists regions the plan itself leaves: `stated` (its issues, setups'
  `unmachined`, skipped regions, bare stock faces) or `inferred` (an issue's unattributed regions
  matched by count and area). `measured machined` there means the plan said so but the check found
  it cut: say both. A region uncut that the plan says nothing about is the important case: the plan
  looks complete and is not.
- `not checked` is never dropped: unmatched or unposted operations, unmodelled tools (taps, thread
  mills), regions with no triangles. Fusion coverage is not judged when any Fusion operation is
  missing; report those operations as the finding.
- Read `confidence` and every `caveat` (sampling spacing, assumed shanks, tools with no holder).

## 4. Judging a finding before you report it

- **Do not wave a small reading away as mesh error.** Mesh error is a few thousandths of a
  millimetre (on the test plate the analysis mesh sat within 0.006 mm of Fusion's faces), far below any finding
  listed. A steady reading near 0.127 mm is roughing stock.
- **A gouge just over 0.05 mm on a cone or other curved face**, over a fraction of a square
  millimetre, may be the mesh's chords. Report it as marginal and say so; do not drop it.
- **A reading of 2.000 mm means 2 mm or more**: distances are measured that far only.
- **Tiny areas on large faces** (1 mm² of a 300 mm² face) are usually edges and corners a round tool
  cannot reach. Mention them once, grouped. Areas under 1 mm² are counted, not listed.
- **No gouges means none more than 0.05 mm past the stock to leave**, and nothing smaller than the
  sampling spacing in the caveats.

## 5. What it does not check

Quote `not_verified` from the report with every result, clean or not. Today it says:

- Fixtures, vise, clamps and the table: no workholding is modelled, so no tool, holder or spindle
  collision with them (holder-to-fixture included) is checked.
- Machine kinematics: travel limits, rotary reach and the machine's own collisions; motion is
  checked in part coordinates only.
- Stock removal: no in-process stock is simulated. A tool, holder or rapid running into material an
  earlier pass left, or into the initial stock, is not caught; everything is checked against the
  finished part.
- Cutting conditions: feeds, speeds, engagement, deflection and breakage.
- Threads: taps and thread mills are not modelled.
- Posted output for a real machine: posting used Fusion's generic Fanuc post with no machine
  definition.

Also: holders are checked only where the export states holder segments, and a shank the export does
not state is taken at the cutter's diameter (both said in the caveats).

## 6. Reporting

Count and worst case first ("0 gouges; 2 regions uncut that the plan does not mention, the walls of
a 1.6 mm slot"), then expected unmachined, then not checked, then what it does not check. The
report's own words: "Evidence about gouges, coverage and tool contact with the finished part only:
never a claim that the program is collision-free or ready to run." Never call a plan safe, ready
or collision-free on the strength of this check.

## 7. When a check looks wrong

A wrong checker is worse than none. If a result contradicts what you can see, test it against a
case with a known answer before believing or dismissing it: the kit's tests do this with a box
(a wall pass run 1 mm into one face reads as a 1 mm gouge on that face and nowhere else) and with a recorded test
plan and Fusion posts.
