# Request recipes

`<kit>` in a command is the kit root's absolute path (see the skill).

Each recipe is an overrides file for `python3 <kit>/engine/toolpath.py plan <part> --overrides FILE`.
The file is merged over `engine/defaults.json` at the top level, so an object you include replaces
the default object whole: when you change `machine`, give all of its fields.

All lengths are millimetres. Directions are unit vectors in the part's coordinates, written
exactly as `part.json` `candidateDirections` serves them. A direction that is not in that list can
be added to the part first (see "A direction the part does not list"); any direction can be.

## Contents

- What the defaults are
- Machine
- Stock
- Workholding
- State the first setup (setupPlan)
- State setups and features by region (planSpec)
- Settings per setup
- Restating a plan with `spec`
- Limit the directions the planner may add
- Machine a face a particular way
- A direction the part does not list
- Leave regions alone (doneRegions)
- Real tools from a Fusion library
- 3+2 plans: a machine that tilts (pointer to `three-plus-two.md`)

## What the defaults are

A plan with no overrides is planned with `engine/defaults.json` as it is:

| Key | Value in the file |
| --- | --- |
| `material` | `Aluminum` |
| `machine` | `{"name": "Default machine", "maxRpm": 10000, "toolChangeSeconds": 0}` |
| `stock` | `{"mode": "automaticFlatBar"}`, no allowances stated, so the API's own apply |
| `workholding` | `syntheticVise` |
| `fallbackTools` | `true` |
| `toolCrib` | One implicit crib, "Default tools": Toolpath's own tools. Face mills; flat, bull-nose and ball end mills, inch, 0.794 to 12.7 mm; drills, inch from 0.343 mm and metric from 1 mm; chamfer mills and keyseat cutters, inch, from 0.794 mm; taps, inch and metric; corner rounding off. |

An object you give replaces the default one whole, so a `machine` with only `maxRpm` loses the
name and tool-change time.

## Machine

```json
{ "machine": { "name": "VF-2, 12k", "maxRpm": 12000, "toolChangeSeconds": 6 } }
```

`toolChangeSeconds` is accepted but not added to the reported time. Small tools are speed-limited,
so `maxRpm` changes time most on parts with tools under about 3 mm.

`maxTiltDeg` (0 to 180, experimental) is how far the machine tilts its tool, for 3+2. Leave it out
for a 3-axis machine; see "3+2 plans" before stating it.

## Stock

Automatic, with your own allowances (omitted figures keep their defaults):

```json
{ "stock": { "mode": "automaticFlatBar",
             "oversizeX": 1, "oversizeY": 1, "oversizeZTop": 1,
             "oversizeZBottom": 6.35, "snapX": 0, "snapY": 0, "snapZ": 0 } }
```

- `oversizeZBottom` is grip stock under the part along the first setup's direction. Default 6.35.
- `snap*` round the size up to an increment; 0 leaves it exact. Default 6.35.
- "Bottom" and "top" follow the first setup, so stating a different first setup moves the grip.

A block exactly where you say, in part coordinates (for matching stock a person already set up):

```json
{ "stock": { "mode": "placedBox",
             "frame": { "location": {"x":0,"y":0,"z":0}, "axis": {"x":0,"y":0,"z":1}, "refDirection": {"x":1,"y":0,"z":0} },
             "lower": {"x":29.875,"y":-7.6,"z":-18.8}, "upper": {"x":56.625,"y":7.3,"z":27.0} } }
```

The part must lie inside the block or the job fails.

## Workholding

```json
{ "workholding": "syntheticVise" }
```

`syntheticVise` (a vise synthesized for each setup), `vacuumTable`, or `thinAir` (nothing modelled).
Compare plans under the same workholding. `thinAir` plans are optimistic: nothing stops the planner
cutting where a fixture would be.

How far the vise's jaws reach up what they close on, in mm (experimental):

```json
{ "workholding": "syntheticVise", "viseGrip": { "min": 3, "max": 10 } }
```

The jaws start at `min` and are raised toward `max` until they stop just under the part where it
would stand beside them, never past half the material's height. Left out, it is 3 to 10 mm. A grip
without a vise is refused (`vise_grip_without_vise`), as is a `min` above `max`. `summary` shows
each setup's `workholding` and `viseGrip`, and a toolpath run saves each vise setup's fixture as
`fixture-setup-<idx>.glb` (part coordinates, mm); one that cannot be downloaded only prints a
warning.

## State the first setup (setupPlan)

```json
{ "setupPlan": { "setups": [ { "orientations": [
    { "direction": {"x":0,"y":1,"z":0}, "features": [] } ] } ] } }
```

Stated setups come first, in order; the planner appends what else it needs. `features` is a list of
feature tags that setup must machine; empty means "use this direction, you choose what to cut".
A statement the planner cannot honour fails the job.

## State setups and features by region (planSpec)

`planSpec` replaces `setupPlan`; send one or the other. It needs the part's `preparationId` from
`part.json`.

```json
{ "planSpec": {
    "preparationId": "<part.json preparationId>",
    "setups": [
      { "direction": {"x":0,"y":1,"z":0} },
      { "direction": {"x":-1,"y":0,"z":0},
        "features": [ { "regions": [38,41,42], "featureType": "wall" } ] }
    ] } }
```

- Within a group of setups (see "Settings per setup"), a direction may be stated once: two entries
  of one group with the same direction fail the job (`refused_plan_spec: ... direction ... is
  stated already`). To require a feature from a direction that is already in the list, add
  `features` to that entry; do not add a second entry.
- A feature is named by its regions and, to restate one the part lists, its `featureType`.
  Regions of your own, without a type, are read as the narrowest feature they make; a part
  feature that holds one of them is planned as what is left of it (`trimmedFeatures` in the plan).
- A feature may state the `direction` its tool comes from (experimental). Left out, it is the
  setup's. Another direction needs a machine that tilts (`maxTiltDeg`) and is refused otherwise;
  see `three-plus-two.md`.
- A plan serves its own completed spec (`planSpec` in `plan.json`), which is what to edit to
  change it. `spec` shows it and makes the edits (next section).
- `exclusiveRegions` on a setup means no other setup may machine those regions. It does not make
  this setup machine them. Use it only after a run has shown the feature is machined; otherwise a
  refused feature leaves those faces uncut everywhere and no issue is raised.
- Region indices are only valid for the kernel version that produced them. A job under another
  version fails with `stale_regions`: analyze again and redo the mapping.

## Settings per setup

Each entry of `planSpec.setups` may state its own `machine`, `toolCrib`, `fallbackTools`,
`workholding`, `spoilboardHeight` and `viseGrip`, in the same shape as the request's (experimental).
A setting a setup leaves out is the request's.

```json
{ "planSpec": { "preparationId": "...",
    "setups": [
      { "direction": {"x":0,"y":0,"z":1} },
      { "direction": {"x":0,"y":0,"z":-1}, "workholding": "vacuumTable" } ] } }
```

- Consecutive setups whose settings match form a group. Groups are planned together, sharing the
  work, except where a change of `toolCrib`, `fallbackTools` or the machine's `maxRpm`, or a
  direction stated again, starts a new planning job. Machines that differ only in `name`,
  `toolChangeSeconds` or `maxTiltDeg` do not.
- Planning jobs run in order, each in full before the next: an earlier job machines everything it
  can reach. Each job has its own CAM export (`cam-export-1.zip`, `cam-export-2.zip`, …), and
  `fusion_run.py load` reads only `cam-export.zip`, so such a plan cannot be loaded with it.
- More than 16 planning jobs is refused (`too_many_setup_groups`). `spoilboardHeight` is refused
  on a setup not held on a vacuum table.
- A stated setup with nothing to machine is left out of the plan.
- `summary` shows each setup's `statedSetup` (its index in `planSpec.setups`), `workholding` and
  `viseGrip`. A plan of more than one group has no `setupPlan`; its `planSpec` restates it.

## Restating a plan with `spec`

`spec` edits a run's own completed spec the way the quoting planner does and writes the whole
request for you, so a feature change needs no hand-written JSON and no search for a part feature
that matches what the person picked.

```sh
python3 <kit>/engine/toolpath.py spec <part> [run-N]     # default: the latest run
```

Without edits it prints the spec in a few lines: `preparationId`, `skippedRegions`, and `setups`,
numbered from 1 as a person counts them, each with its direction, `exclusiveRegions` and features
(`<type or custom> <regions>`, with `from <direction>` where a feature is machined from another
direction than its setup's). A run whose `plan.json` has no `planSpec` is refused.

Edits, any number in one command:

| Flag | What it does |
| --- | --- |
| `--feature SETUP R [R ...]` | One feature of exactly those regions, which that setup must machine ("group these", "make this one feature"). `SETUP` is a setup number from 1 ("from that side", "in setup 1"), or `auto` for the setup that already machines most of those regions; `auto` with no such setup is refused ("no setup machines any of those regions: name the setup"). Repeatable. The regions come off `skippedRegions`. |
| `--type TYPE` | The feature type every `--feature` in the command states, to restate a feature the part lists. Leave it out for regions of your own: the planner reads them as the narrowest type they make. |
| `--direction X Y Z` | The tool direction every `--feature` in the command is machined from, within its setup's tilt (`three-plus-two.md`). Refused without a `--feature`. |
| `--skip R [R ...]` | No setup machines these regions ("leave this alone"). |
| `--unskip R [R ...]` | Takes regions back off `skippedRegions`. |
| `--exclusive SETUP R [R ...]` | No other setup may machine these regions; `SETUP` as for `--feature`. It does not make that setup machine them. Repeatable. |
| `--add-setup X Y Z` | Appends a setup from that direction, numbered after the plan's own, so a `--feature` in the same command can name it. The direction must be one of the part's (`directions --add` first if the part does not list it). Repeatable. |

A region is stated once. A stated feature holding a region that `--feature` or `--skip` takes is
no longer stated; its other regions are left for the planner to read as what is left of it
(listed under `trimmedFeatures` in the plan). Everything else in the spec is kept as it is,
features' directions and setups' own settings among it.

With edits it prints one JSON object:

- `changes`: each edit in words, including any feature that is no longer stated.
- `overrides`: the file it wrote, `out/<part>/restate-run-N.json`: that run's request with the
  edited spec as its `planSpec` (any `setupPlan` or `doneRegions` dropped, everything else kept).
- `next`: `plan <part> --plan-only --overrides <that file>`.

Plan with that file. `spec <part>` on the new run shows which setup and feature the picked regions
are in now and what became of the features they came from; `summary` shows the rest. `--plan-only` gives the new plan in seconds; `toolpaths <part>`
calculates its toolpaths when the plan is wanted as it stands.

A job that fails with `refused_plan_spec ... reads as no feature` means those regions do not make a
feature from that setup's direction. The same edit is refused again; another setup, another
`--type`, or other regions may not be.

## Limit the directions the planner may add

```json
{ "planSpec": { "preparationId": "...",
    "setups": [ { "direction": {"x":0,"y":1,"z":0} } ],
    "additionalDirections": [ {"x":1,"y":0,"z":0}, {"x":-1,"y":0,"z":0}, {"x":0,"y":0,"z":1}, {"x":0,"y":0,"z":-1} ] } }
```

Omit `additionalDirections` for "any"; `[]` means "add no setups". Anything only reachable from an
excluded direction comes back in `issues` or as untouched regions.

## Machine a face a particular way

1. Find the region. From a face picked in Fusion, by its centroid in mm:
   `regions <part> --at X Y Z` lists the five regions whose centroids lie nearest, with their
   distance (needs `mesh <part>` to have run once). Without a position, by kind and area:
   `regions <part> --kind Plane --near-area <mm2>`.
2. List its features: `regions <part> --region N`. Pick the reading you want (for example
   `wall` from −X in place of `slanted_face` from +Y).
3. State a setup in that direction with that feature (planSpec above), without `exclusiveRegions`.
4. Plan, then check `summary`: is the feature machined, and did anything else become unmachined?
5. If the old reading is still being cut as well, add `exclusiveRegions` for that region and plan
   again.

Not every listed feature can be cut. A wall that meets another face in a sharp inside corner along
the tool axis cannot be finished with a round tool, and a wall the full depth of the part may be
beyond any tool in the crib. The plan will leave it unmachined without saying why. Try the opposite
direction, another reading of the same face, or a longer tool before concluding it is impossible.

## A direction the part does not list

`candidateDirections` are only the directions the first analysis chose to look from. Toolpath will
plan from any direction once the part has been analyzed from it:

```sh
python3 <kit>/engine/toolpath.py directions <part>                 # candidates, and others found on the part (canAdd)
python3 <kit>/engine/toolpath.py directions <part> --add 0 1 0     # add one (any length; repeat --add for more)
```

`--add` analyzes the part again, rewrites `part.json`, and prints the new lists. Then:

- Copy the direction from `candidates` as printed. One added as the opposite of an existing
  direction is stored as the exact opposite, and one whose analysis fails, or that lies within
  0.1° of a direction the part has, adds nothing.
- Read `preparationId` and the features again before writing a `planSpec`: the new direction
  brings features of its own (`regions <part> --region N` lists them per region).
- A face normal is the usual thing to add: "cut this face square on" is that face's normal, which
  Fusion gives for a picked face and `regions --at` gives for a region.
- The part keeps an added direction for good, and takes a limited number. Add what the request
  needs, not every direction in `canAdd`.

For a machine that tilts, `directions <part> --tilt DEG` (0 to 180; 0 clears it) analyzes the part
for that tilt and keeps it on the part. The output adds `maxTiltDeg` and `tiltDirections`, the
directions such a machine tilts to beyond the part's own, whose features a `planSpec` may state
with their `direction`. They do not count toward the added directions' limit, and plans do not
need them: a plan's tilt is its `machine`'s. See `three-plus-two.md`.

## Leave regions alone (doneRegions)

For surface that is already at its final size, or that the person does not want machined:

```json
{ "doneRegions": { "kernelVersion": "<part.json kernelVersion>", "regions": [0, 12] } }
```

- The regions are left out of the plan's toolpaths, machining time and `issues`. A feature whose
  regions are all done is not planned; one that is partly done is planned for the rest.
- It goes at the top level, alone or beside `setupPlan`. The API refuses it beside `planSpec`:
  there, state the same regions as the spec's `skippedRegions` (`spec <part> --skip R ...`, see
  "Restating a plan with `spec`").
  A feature a stated setup names is machined even if its regions are done.
- A done region on the top of a direction turns off facing from that direction.
- The stock is unchanged, so `summary` still counts the done regions in `untouchedRegions`. Say
  which untouched regions were left on purpose.
- The API marks this experimental. `kernelVersion` is required, and a job under another version
  fails with `stale_regions`: analyze again and state the regions afresh.

## Real tools from a Fusion library

Fusion keeps local libraries as JSON under
`~/Library/Application Support/Autodesk/CAM360/libraries/Local/`. For any library Fusion shows,
cloud ones included, with Fusion open, write it out by name or address (it prints the tool count
and the file):

```sh
python3 <kit>/fusion_run.py library "Kennametal Milling (Metric)" --out "Kennametal Milling (Metric).json"
```

Upload each:

```sh
python3 <kit>/engine/toolpath.py library "Kennametal Milling (Metric).json"   # prints toolLibraryId
```

The default is to pass each library whole and let the Engine choose tools and work out feeds and
speeds for the material:

```json
{ "fallbackTools": false,
  "toolCrib": [ { "kind": "fusion", "name": "Kennametal milling", "toolLibraryId": "<id>" },
                { "kind": "fusion", "name": "Kennametal drills", "toolLibraryId": "<id>" } ] }
```

Do not read through the library, filter it, or second-guess the tools and feeds the Engine picked;
report which tools the plan used. Map presets only when the person asks for the library's own
cutting data:

```json
{ "fallbackTools": false,
  "toolCrib": [
    { "kind": "fusion", "name": "Kennametal milling", "toolLibraryId": "<id>",
      "presets": { "face": ["AluWrought_Face_Finish"], "faceRough": ["AluWrought_Face_Rough"],
                   "wallFinish": ["AluWrought_Wall_Finish"], "floorFinish": ["AluWrought_Floor_Finish"],
                   "surface": ["AluWrought_Surface"], "holeFinish": ["AluWrought_Bore_Finish"],
                   "holeRough": ["AluWrought_Bore_Rough"], "traditionalRough": ["AluWrought_Traditional_Rough"],
                   "adaptiveRough": ["AluWrought_Adaptive_Rough"], "slot": ["AluWrought_Slot"],
                   "chamfer": ["AluWrought_Chamfer"] } },
    { "kind": "fusion", "name": "Kennametal drills", "toolLibraryId": "<id>",
      "presets": { "drill": ["AluWrought_Drill"] } } ] }
```

- `presets` maps each purpose to preset names in the library, tried in order. Read the names out of
  the library file; they differ by vendor. A purpose left out is priced from the material instead.
- `fallbackTools: false` means only library tools. With `true`, Toolpath invents tools the library
  lacks; check which operations used them.
- Since Engine API 1.51.0, library tools are held under the machine's `maxRpm` (15,000 where the
  request states none) and a feed ceiling of 7,620 mm/min, a faster preset brought down in speed
  and feed together. Presets used to run as written. This is from the release notes, which mark it
  experimental, and has not been observed with the kit; report the highest spindle speed the plan
  uses next to its time.
- A library expires unless a plan uses it; upload again if a job says it is missing.

## 3+2 plans

A machine that tilts its tool (`machine.maxTiltDeg`, experimental) lets one setup machine the part
from several directions. Deciding the tilt, the request for a single setup, reading `tilts` and
`reorientations`, stating a face's direction, the held face, loading into Fusion and the limits to
state are in `three-plus-two.md`. Read that file before producing one.
