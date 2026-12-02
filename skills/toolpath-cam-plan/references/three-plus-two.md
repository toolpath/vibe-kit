# Producing 3+2 plans

The Engine API has no 3+2 process. Every setup is one direction with its own workholding, and the
planner cannot be told that several directions share one hold or where the part is gripped. A 3+2
plan is made by constraining an ordinary plan and reading the result as holds. This file is the
whole process, with what it cannot tell you. Worked on a 25 × 14 × 44 mm test part on 2026-11-30
(Engine API 1.49.0); the numbers below are from that part.

## The idea

A 3+2 hold grips the part once and reaches it from several directions by tilting. In plan terms:

- the **held side** is a direction the tool can never come from in that hold;
- every other direction the machine can tilt to is an **orientation** of the hold;
- one fixture serves all of them, so setups, tool changes and holding are counted per hold.

So tell the planner which direction comes first, which it may use, and leave the held side out.

## Step 1: decide the holds

Ask, or state your assumption, for each hold: which face is it held on, and which directions can the
machine reach from there? Held on its -Y side on a trunnion, the part is reachable from +Y and the
four sides (+X, -X, +Z, -Z); -Y is not. A tilt must be one of the report's candidate directions
(`report.candidate_directions`), but any direction can be made one: `directions.py --add X Y Z`
adds it to the part (see "A direction the part does not list" in `request-recipes.md`), and the
plan is then made from that report (plans made before an add are not used again: plan again). Add
the tilts the hold needs, such as a face's normal, or the hold's own direction for a zero-tilt cut.

## Step 2: write the request

In `shop.toml`, set `workholding = "thinAir"` (see below) and a `[stock]` box with grip material on
the held side. Then one of two shapes:

**A. One 3+2 hold for the whole part.** `job.plan(report, shop=shop, only_directions=[primary,
*tilts])`: the hold's primary direction first, then the tilts, the held side left out. The kit
states every listed direction as a setup in that order. The run on 2026-11-30 stated only the
primary and let the planner add tilts from the list (`additionalDirections`, not in the kit yet);
whether stating every tilt changes the result was not measured.

**B. A 3-axis first operation, then a 3+2 hold on the face it made.**
`job.plan(report, shop=shop, start_directions=[first])`: everything the planner adds after the
first setup is read as the second hold, gripping the side the first operation machined.

**Why `thinAir`.** `syntheticVise` builds a vise for every direction separately. Inside one hold
that is wrong: it clamps across the part for each tilt and blocks faces a real 3+2 setup reaches.
`thinAir` models no fixture at all, which is wrong the other way (see the limits). No setting models
one fixture for several directions.

## Step 3: read the result as holds

`plan.setups.summary()` lists one setup per direction. Regroup them:

| Shape | Hold 1 | Hold 2 |
| --- | --- | --- |
| A | every setup | none |
| B | setup 0 | setups 1 onward |

Report per hold its orientations, actions and time (`result.setup_times_s()` summed over its
setups, after toolpaths), and for the whole plan: the number of holds, tool changes counted in
action order within each hold (a change of orientation is not a tool change, so `plan.tool_changes`
over-counts here), and what is left.

Results on the test part, same stock:

| Plan | Holds | Machining time | Left uncut |
| --- | --- | --- | --- |
| Five vise setups | 5 | 382 s | 307 mm² |
| B: 3-axis, then 3+2 | 2 | 396 s | none reported |
| A: single 3+2 hold | 1 | 318 s | 117 mm² |

The gain from 3+2 on this part was holds, not time.

## Step 4: check what the planner could not know

Do these every time, and say what you found.

1. **How is the held face machined?** Find its region (`maps.face(n)`) and the actions on it
   (`maps.region(r)`). In shape A the planner machined the held face as a wall from a side tilt
   with a long thin end mill: a cut that separates the part from the stock holding it. Either leave
   that face for a second operation or plan tabs; excluding it changed the time (318 s became about
   212 s).
2. **Is the first operation doing too much?** With no fixture modelled, the first direction takes
   on work a real clamp would block. In shape B the first operation took 231 s under `thinAir`
   against 76 s with a vise. Treat a first-operation time under `thinAir` as optimistic.
3. **What is left?** `plan.untouched_regions` and the shortfalls. Anything reachable only from the
   held side is expected here: it is the work for the next hold or operation.
4. **Unusual tools.** `plan.tools.summary()`. One run chose a 50.8 mm keyseat cutter for an undercut
   on a 25 mm part.

## Refining a 3+2 plan

Everything in `request-recipes.md` still applies inside a hold. Asking for a face to be cut from a
particular tilt needs a feature stated per setup, which the kit does not send yet. When it was tried
through the API, a 3D finishing pass on a small slanted face became a 4 s side-milling pass, but the
planner moved most side work to that tilt (37 s more overall) and left another wall uncut. Check
the whole plan after a change like this, not just the face you asked about.

## Taking a 3+2 plan into Fusion

By default apply makes one Fusion setup per plan setup. To make a hold one Fusion setup with a tool
orientation per tilt, name the plan setups it holds (`toolpath-cam-apply`, "Applying a 3+2 hold"):
`apply_setup.py --hold 1,2,3,4:0,1,0`, or `job.preview(..., holds=[Hold((1, 2, 3, 4), Vec3(0, 1,
0))])`.

- The setups are plan setup indices (from 0), consecutive and ascending (`0,1` or `2,3,4`, not
  `0,3` or `3,1`). The direction is the way the Fusion setup
  faces: the side opposite the one the part is held on. It need not be a plan direction; leave it
  out to use the first member's.
- Plan setups no hold names stay their own Fusion setups.
- A plan made by script (shape A or B) is calculated, applied and checked by its id, printed by
  `print(plan.plan_id)` or `job.plans().summary()`: `calculate_toolpaths.py --plan <id>`,
  `apply_setup.py --plan <id> --hold ...`, `check_motion.py --plan <id>`. `top-only`, `top-first`
  and `free` do not name a script's own direction list; use its id.
- Each operation from a tilt gets a tool orientation along its own plan setup's WCS, with its
  heights as WCS z in that frame. Where Fusion refuses the orientation, the operation is not made
  (`orientation_refused`): built in the setup's orientation it would cut from the wrong side.

On a pyramid test part, the hold's nine operations generated with the same feed distance,
rapid distance and time as when each tilt was its own setup. Not yet checked: tool orientations on
strategies other than facing, scallop and 2D contour.

## Limits to state in every 3+2 answer

- No fixture is modelled: nothing prevents cutting where the fixture is, and nothing confirms the
  part can be held where you assumed.
- The planner does not know the orientations share a hold, so it does not minimise re-orientations
  or tool changes across them.
- A tilt outside the report's candidate directions has to be added to the part first.
- Machining time per hold is the sum of its orientations; tilt and positioning time is not counted.
