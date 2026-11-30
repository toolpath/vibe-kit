# Producing 3+2 plans

The Engine API has no 3+2 process. Every setup is one direction with its own workholding, and the
planner cannot be told that several directions share one hold or where the part is gripped. A 3+2
plan is therefore produced by constraining an ordinary plan and then reading the result as holds.
This file is the whole process, with what it cannot tell you.

Worked on `cron.STEP` (25 × 14 × 44 mm) on 2026-11-30; the numbers below are from that part.

## The idea

A 3+2 hold grips the part once and reaches it from several directions by tilting. In plan terms:

- the **held side** is a direction the tool can never come from in that hold;
- every other direction the machine can tilt to is an **orientation** of the hold;
- one fixture serves all of them, so setups, tool changes and holding are counted per hold.

So: tell the planner which direction comes first, which directions it may add, and leave the held
side out.

## Step 1: decide the holds

Ask, or state your assumption, for each hold: which face is it held on, and which directions can
the machine reach from there? With the part held on its −Y side on a trunnion, the reachable
directions are +Y and the four sides (+X, −X, +Z, −Z); −Y is not.

Only the part's `candidateDirections` can be used (see `part.json`). Many parts serve just the six
axis directions, which limits tilts to 90°.

## Step 2: write the request

Two shapes have been used.

### A. One 3+2 hold for the whole part

```json
{
  "workholding": "thinAir",
  "stock": { "mode": "automaticFlatBar", "oversizeX": 1, "oversizeY": 1, "oversizeZTop": 1,
             "oversizeZBottom": 6.35, "snapX": 0, "snapY": 0, "snapZ": 0 },
  "planSpec": {
    "preparationId": "<part.json preparationId>",
    "setups": [ { "direction": {"x":0,"y":1,"z":0} } ],
    "additionalDirections": [ {"x":1,"y":0,"z":0}, {"x":-1,"y":0,"z":0},
                              {"x":0,"y":0,"z":1}, {"x":0,"y":0,"z":-1} ]
  }
}
```

- The first setup is the hold's primary direction.
- `additionalDirections` lists the tilts and leaves out the held side.
- `oversizeZBottom` puts grip material on the held side, because "bottom" follows the first setup.
  A single hold with nothing under the part has nothing to grip.

### B. A 3-axis first operation, then a 3+2 hold on the face it made

```json
{
  "workholding": "thinAir",
  "setupPlan": { "setups": [ { "orientations": [
      { "direction": {"x":0,"y":1,"z":0}, "features": [] } ] } ] }
}
```

State only the first operation's direction. Everything the planner adds after it is read as the
second hold, gripping the side the first operation machined.

### Why `thinAir`

`syntheticVise` builds a vise for every direction separately. For tilts inside one hold that is
wrong: it clamps across the part for each tilt and blocks faces a real 3+2 setup reaches. `thinAir`
models no fixture at all, which is wrong in the other direction (see the limits). There is no
setting that models one fixture for several directions.

## Step 3: read the result as holds

`summary` reports one "setup" per direction. Regroup them:

| Shape | Hold 1 | Hold 2 |
| --- | --- | --- |
| A | every setup in the plan | none |
| B | setup 1 | setups 2 onward |

Then report per hold: its orientations, operations and time; and for the whole plan: number of
holds, tool changes counted in action order within each hold (a change of orientation is not a
tool change), and what is left uncut.

Results on cron, same stock, for comparison:

| Plan | Holds | Machining time | Left uncut |
| --- | --- | --- | --- |
| Five vise setups | 5 | 382 s | 307 mm² |
| B: 3-axis, then 3+2 | 2 | 396 s | none reported |
| A: single 3+2 hold | 1 | 318 s | 117 mm² |

The gain from 3+2 on this part was holds, not time.

## Step 4: check the things the planner could not know

Do these every time, and say what you found.

1. **How is the held face machined?** Find its region and look at which operations cut it. In shape
   A the planner machined the held face as a wall from a side tilt, with a long thin end mill. That
   cut separates the part from the stock holding it. Either leave that face for a second operation
   or plan tabs; excluding it changes the time (318 s became about 212 s on cron).
2. **Is the first operation doing too much?** With no fixture modelled, the first direction takes on
   work a real clamp would block. In shape B the first operation was 231 s under `thinAir` against
   76 s with a vise. Treat a first-operation time under `thinAir` as optimistic.
3. **What is left uncut?** Use `untouchedRegions` in `summary`, then the `toolpath-verify` skill.
   Anything reachable only from the held side will be in this list; that is expected, and it is the
   work for the next hold or operation.
4. **Unusual tools.** One run chose a 50.8 mm keyseat cutter for an undercut on a 25 mm part.

## Refining a 3+2 plan

Everything in `request-recipes.md` still applies inside a hold. To have a face cut from a
particular tilt, add that direction as a second stated setup with the feature to machine:

```json
"setups": [
  { "direction": {"x":0,"y":1,"z":0} },
  { "direction": {"x":-1,"y":0,"z":0}, "features": [ { "regions": [38,41,42], "featureType": "wall" } ] }
]
```

On cron this replaced a 3D finishing pass on a small slanted face with a 4 s side-milling pass, at
the cost of the planner moving most side work to that tilt (37 s more overall) and one other wall
being left uncut. Check the whole plan after a change like this, not just the face you asked about.

## Loading a 3+2 plan into Fusion

The importer makes one Fusion setup per plan setup and has no support for several tool orientations
in one setup. A 3+2 plan therefore loads as separate setups, one per orientation, which is correct
for toolpaths but not for how the job would be run. Say so when handing over the document.

What the importer change would need, for whoever makes it: one Fusion setup per hold, and for each
operation in a tilted orientation `overrideToolView = true`, `view_orientation_mode = 'axesZX'`,
with `view_orientation_axisZ` and `view_orientation_axisX` selected along the plan setup's axes
(construction axes with the flip flags work for axis-aligned tilts), and heights restated along the
tool axis. Later orientations should cut from the stock the earlier ones leave.

## Limits to state in every 3+2 answer

- No fixture is modelled: nothing prevents cutting where the fixture is, and nothing confirms the
  part can be held where you assumed.
- The planner does not know the orientations share a hold, so it does not minimise re-orientations
  or tool changes across them.
- Only the part's candidate directions are available as tilts.
- Machining time per hold is the sum of its orientations; tilt and positioning time is not counted.
