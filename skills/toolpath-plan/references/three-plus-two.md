# Producing 3+2 plans

`<kit>` in a command is the kit root's absolute path (see the skill).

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

A tilt must be one of the part's `candidateDirections` (see `part.json`), but any direction can be
made one: `python3 <kit>/engine/toolpath.py directions <part> --add X Y Z` adds it to the part (see
"A direction the part does not list" in `request-recipes.md`). Add the tilts the hold needs, such
as a face's normal, or the hold's own direction for a zero-tilt cut.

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
   cut separates the part from the stock holding it, which is wanted only when the person asked
   for a part-off. Otherwise leave that face for a second operation or plan tabs; excluding it
   changes the time (318 s became about 212 s on cron). When a part-off is wanted last, see "Order
   of operations" in the skill.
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

By default the importer makes one Fusion setup per plan setup. To load a hold as one Fusion setup
with a tool orientation per tilt, tell the loader which plan setups share a hold (see the
`toolpath-fusion` skill, "Loading a 3+2 hold"):

```python
holds=[{"setups": [1, 2, 3, 4], "direction": [0, 1, 0]}]
```

or, with `fusion_run.py load`, `--hold 1,2,3,4:0,1,0` (repeat `--hold` for each hold).

- `setups` are the plan's setup indices (from 0) that belong to the hold, in order.
- `direction` is the way the Fusion setup faces: the side opposite the one the part is held on. It
  need not be one of the plan's directions. Leave it out to use the first member's direction.
- Plan setups not named in any hold stay as their own Fusion setups.

Each operation from a tilt gets a tool orientation along its own plan direction, with its heights
kept as absolute values in that tilt's frame. On the pyramid test part, the hold's nine operations
generated with the same feed distance, rapid distance and time as when each tilt was its own
setup.

Limits: a hold cannot be combined with loading into a person's existing setups. Not yet checked:
whether roughing in a later tilt accounts for the material earlier tilts in the same hold removed,
and tool orientations on strategies other than facing, scallop and 2D contour.

## Limits to state in every 3+2 answer

- No fixture is modelled: nothing prevents cutting where the fixture is, and nothing confirms the
  part can be held where you assumed.
- The planner does not know the orientations share a hold, so it does not minimise re-orientations
  or tool changes across them.
- A tilt outside the part's candidate directions has to be added to the part first.
- Machining time per hold is the sum of its orientations; tilt and positioning time is not counted.
