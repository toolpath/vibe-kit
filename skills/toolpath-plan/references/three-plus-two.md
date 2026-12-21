# Producing 3+2 plans

`<kit>` in a command is the kit root's absolute path (see the skill).

Since Engine API 1.53.0 the planner plans 3+2 itself. A machine states how far it tilts its tool
(`machine.maxTiltDeg`), and each setup then machines, without regripping, the part's directions
within that tilt of its own. This file is the whole process, with what it cannot tell you.

The API marks all of it experimental: its fields "may change in breaking ways in a minor API
release", and what is planned for a tilting machine may change from one release to the next.

Worked on `cron.STEP` (24.75 × 13.9 × 43.8 mm) on Engine API 1.54.1, kernel 0.40.2, on 2026-12-21,
with the default stock and `syntheticVise`; the numbers below are from that part.

## What the API does

- `machine.maxTiltDeg`, 0 to 180 degrees, is how far the machine tilts its tool away from a
  setup's direction. Left out it is 0 and nothing changes. The kit's defaults leave it out.
- A setup on such a machine machines its own direction and each of the part's directions within
  that tilt of it, the tool held still at each tilt. It never machines the opposite direction: that
  is the side the part is held on.
- A setup still grips the part once: one fixture and one workholding for all its tilts.
- On a vacuum table nothing tilts, whatever `maxTiltDeg` says.

## Step 1: decide the tilt

Ask what the machine is and how far it tilts, or state what you assumed.

- The tilt matters only against the part's directions (`directions <part>` lists them). Cron's are
  the six axis directions, 90° apart, so a tilt of 45° reached none of them and the plan was
  identical to the one without it.
- The opposite side is never reached, so above 90° there may be nothing to gain: 180° planned the
  same as 90° on cron.
- 90° reaches five sides of a prismatic part from one setup: all but the side it is held on.

`python3 <kit>/engine/toolpath.py directions <part> --tilt DEG` analyzes the part for that tilt and
keeps it on the part (`--tilt 0` clears it). Its output adds `maxTiltDeg` and `tiltDirections`: the
directions such a machine tilts to beyond the part's own, whose features a plan can state (Step 4).
Plans do not need it; their tilt comes from their `machine`. On cron, at 45° and at 90°,
`tiltDirections` stayed empty and the features and `preparationId` did not change, although the
part lists 45° directions among those it found (`canAdd`).

A tilt to a direction the part does not list at all can be added first with `directions --add`
(see "A direction the part does not list" in `request-recipes.md`).

## Step 2: write the request

### One setup for the whole part

```json
{
  "machine": { "name": "Default machine", "maxRpm": 10000, "toolChangeSeconds": 0, "maxTiltDeg": 90 },
  "workholding": "syntheticVise",
  "planSpec": {
    "preparationId": "<part.json preparationId>",
    "setups": [ { "direction": {"x":0,"y":1,"z":0} } ],
    "additionalDirections": []
  }
}
```

- `machine` replaces the default whole, so give all its fields.
- The stated setup's direction is the one the tool comes from untilted: the side facing away from
  the one the part is held on. Here the part is held on its −Y side.
- `additionalDirections: []` lets the planner add no setup, so what this setup cannot reach is left
  rather than given a setup of its own.
- "Bottom" in `stock` follows the first setup, so the default stock puts its grip allowance on the
  held side.
- State it in a `planSpec`, not a `setupPlan`: only a `planSpec` can state a feature's direction.

### Let the planner choose the setups

Overrides with only the `machine`, `maxTiltDeg` in it, plan as usual with every setup able to
tilt. On cron this was run only at 45°, where it changed nothing; at another tilt, compare the
setup count with a run without it.

## Step 3: read the result

For a setup whose tool leaves its own direction, `summary` adds:

- `tilts`: each tool direction the setup uses, its own included, in the order it first uses it,
  with its actions and seconds;
- `reorientations`: how many times the tool direction changes from one action to the next.

An empty action counts among its direction's actions, but never as a re-orientation.

Every setup also shows `statedSetup` (the stated setup it came from, by index from 0),
`workholding`, `viseGrip` and, when there are any, `pinchPoints`.

Results on cron:

| Plan | Setups | Machining time | Untouched |
| --- | --- | --- | --- |
| Defaults: vise setups +Z, −Z, +X, −X, −Y | 5 | 489.6 s | none |
| Defaults with `maxTiltDeg: 45` | 5 | 489.6 s | none |
| One setup from +Y at 90° (above) | 1 | 353.9 s | 1115.3 mm² |
| The same at 180° | 1 | 353.9 s | 1115.3 mm² |
| One setup at 90°, the +X face stated from +X (Step 4) | 1 | 351.0 s | 924.1 mm² |

The one setup's `tilts` were −X (6 actions, 145.2 s), +Z (7, 82.7 s), +Y (17, 110.5 s) and +X (3,
15.5 s), with 10 re-orientations and 12 tool changes, as many as the five setups had. −Z was
within the tilt and was never used. It reached across the part with longer tools: flute lengths up
to 76.2 mm, and a 1.59 mm end mill 54 mm long, where the five setups' longest was 27 mm.

Its 1115.3 mm² untouched was three things, and an issue names only one of them:

- the held −Y face, 775 mm². It lies in the `OutOfPlay` issue's area, as one of the regions no
  feature holds (`unattributedRegionCount`), not as a feature of its own;
- an undercut T-slot no tool in the crib could cut (`ToolsRefused`, `DiameterTooSmall`, `owed`
  `Finish`), in the same issue;
- a +X face of 191.2 mm², which the planner read as a wall from +Y and left. It is in
  `unmachined` and `untouchedRegions`, and in no issue.

So, every time:

1. **Read what is left from `untouchedRegions` and `unmachined`, not from `issues` alone.** Then
   use the `toolpath-verify` skill. Anything the setup could reach but left is the work for Step 4.
2. **Say that the held face is not machined** (see "The held face" below).
3. **Give `reorientations` beside `toolChanges`.** The planner does not minimise them, and
   `toolChanges` does not count them.
4. **Look at the tools.** A single setup reaches from further away, with longer tools. `plan.json`
   marks a tool beyond the crib's own limits with `outsideCrib` and the reasons; on cron, the
   76.2 mm and the 54 mm tools were (`LengthOverDiameterTooHigh`).

## Step 4: a face the setup left

State the face's feature with the direction to machine it from. Find the region and its features
as in "Machine a face a particular way" (`request-recipes.md`), then:

```sh
python3 <kit>/engine/toolpath.py spec <part> --feature 1 29 --type face --direction 1 0 0
```

- `--direction` is the tool direction of every feature `--feature` states in that command. It must
  be within the setup's tilt of its direction, and not the opposite.
- `spec <part>` shows such a feature with "from +X". Restating keeps every other feature's
  direction and every setup's own settings.

On cron, the +X face stated as a `face` from +X (in an overrides file holding that one feature;
`spec` writes the same statement into the run's whole completed spec) was accepted: the face was
cut, the time went to 351.0 s and the untouched area to 924.1 mm². Other work moved with it: +Z
went from 82.7 to 59.2 s and +Y from 110.5 to 126.5 s. Check the whole plan after a change like
this, not just the face you asked about.

A direction the setup does not reach fails the job. Stating the held face from −Y gave:

```
refused_plan_spec: 1 statement of the plan spec refused: setup 0: feature 0 is machined from
direction [0, -1, 0], which is not one its setup, along [0, 1, 0], machines: beyond the
`maxTiltDeg` of the machine the setup runs on, or on a vacuum table, which does not tilt
```

## The held face: a second setup

The plan does not machine the face the part is held on, and nothing in the request makes it cut
that face as a part-off. A finished part needs a second setup from the held side, gripping faces
the first one made. State it after the first:

```json
"setups": [
  { "direction": {"x":0,"y":1,"z":0} },
  { "direction": {"x":0,"y":-1,"z":0},
    "machine": { "name": "Default machine", "maxRpm": 10000, "toolChangeSeconds": 0 } }
]
```

- The second setup's own `machine`, without `maxTiltDeg`, keeps it to its own direction. Setups
  whose machines differ only in tilt are planned together, as one planning job, so the run still
  has one `cam-export.zip` (see "Settings per setup" in `request-recipes.md`).
- Without its own `machine` it takes the request's and tilts too, and the planner shares the side
  work between the two setups.

This shape was not run on cron. Read its result as in Step 3.

## Loading into Fusion

Load it as any plan: `python3 <kit>/fusion_run.py load RUN`, or step 1 of the `toolpath-fusion`
skill. What Fusion gets:

- one Fusion setup per plan setup, along the setup's direction;
- for each pass whose tool frame differs from its setup's frame (in direction, origin or x axis),
  operations with a tool orientation from that tool frame and their heights as z in that frame;
  the other passes as in any plan;
- in `import.json`, a `tool_direction` on each such pass's row, a failed one's too, and a note on
  each operation made with a tool orientation. A note that says "not set" means Fusion refused
  part of the tool orientation.

On cron the single-setup plan loaded as one Fusion setup, "1 +Y", of 34 operations, 16 of them with
a tool orientation (7 along +Z, 6 along −X, 3 along +X), every orientation parameter accepted.
Generating left 6 of the 34 with warnings, mostly "Top height is below the stock" and three with an
empty toolpath, the kind an ordinary 3-axis load of this part shows. The tilted operations posted
with `G68.2` work planes. The `toolpath-verify` check found no gouge in Toolpath's motion. Fusion's
motion gouged on two wall-finishing operations, both tilted (+X and −X), by up to 0.79 mm; the wall
finishes along the setup's axis reached at most 0.06 mm. An ordinary 3-axis load of the part gouges
on its ±X wall finishes too, by 0.40 to 0.56 mm, in some of the same regions, with no gouge in
Toolpath's motion. Whether tilt adds to it is not known.

Loading into the person's own setups (`--setups`) takes tilted passes too. The kit's unit tests
cover that; it has not been run in Fusion.

## Limits to state in every 3+2 answer

- It is experimental: the fields, and what is planned for a tilting machine, may change in a minor
  API release.
- The machining time counts no tilting or positioning, and no tool changes.
- Re-orientations are not minimised, and `toolChanges` does not count them.
- A face the setup could reach can be left with no issue raised. Report what is left from
  `untouchedRegions` and `unmachined`.
- The held face is not machined; a finished part needs a second setup.
- `tiltDirections` and `pinchPoints` were empty on cron; what they give on other parts is unchecked.
- Not on a vacuum table: a setup held on one machines along its own direction alone.
- The fixture: on cron the toolpaths stayed about 1.2 mm clear of the vise jaws at tilt, matching
  the export's fixture clearance of 1.27 mm. That is the tool's tip and flutes; holders are not
  checked against the fixture.
- The tilt is one number. Machine kinematics and axis limits are not modelled, so nothing confirms
  the machine can reach a tilt where the plan uses it.
