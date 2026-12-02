# Request recipes

How to change what a plan is asked for with the kit, and what was learned about each change
(Engine API 1.49.0, 2026-11-30). Every change is a new metered plan: change one input per run and
compare with `first.compare(other).summary()`. All lengths are mm; directions are part-space unit
vectors that must be candidate directions of the report (`report.direction_along(v)`). Any other
direction can be added to the part first (see "A direction the part does not list").

| To change | Where |
| --- | --- |
| Material | `material` in `shop.toml` |
| Spindle limit, tool-change time | `[machine]` `max_rpm`, `tool_change_seconds` |
| Stock size and grip | `[stock]` |
| Vise, vacuum table, or nothing | `workholding` |
| The first setup's direction; the planner adds the rest | `job.plan(..., start_directions=[d])` |
| Exactly these setups and no others | `job.plan(..., only_directions=[d1, d2])` |
| A setup in a direction the report does not list | `directions.py --add X Y Z`, then plan from that report |
| Real tools from a Fusion library | `[library]` (find it with `tool_libraries.py`) |

Fields and units: `shop-inputs.md`.

## Machine

`tool_change_seconds` is sent but not added to the reported time; add it yourself. Small tools are
speed-limited, so `max_rpm` changes time most on parts with tools under about 3 mm. It is not
applied to tools from a Fusion library: run the machine limit check (§7 of the skill).

## Stock

The kit sends the stock as a box placed in part space (`[stock]`). The part must lie inside it or
the job fails. Material under the part along the first setup's direction is what the vise grips.
The Engine's own automatic stock leaves 6.35 mm (1/4 in) there; with less, plans got worse (slower,
or an extra setup and uncut features). Ask the user for the box; never shrink it to save time.

## Workholding

`syntheticVise` (a vise synthesized for each setup), `vacuumTable` (with `spoilboard_height_mm`) or
`thinAir` (nothing modelled). Compare plans under the same workholding. `thinAir` plans are
optimistic: nothing stops the planner cutting where a fixture would be. These are planning
assumptions, not statements about the real fixture.

## Directions

- `start_directions` states the first setups, in order; the planner appends what else it needs from
  any candidate direction. `only_directions` states every setup and lets the planner add none.
  Omit both for a free plan. Never pass both.
- State a direction once. A statement the planner cannot honour fails the job (`job_failed`, for
  example `refused_plan_spec`).
- Region indices belong to one kernel version. A job under another fails with `stale_regions`:
  analyze again and redo any mapping.
- Anything reachable only from a direction you left out comes back as an issue or an untouched
  region.

## Machine a face a particular way

1. Find the face's region: `maps.face(n)` (with its confidence). Never assume region = face index.
2. List its features: `maps.region(r)`. Each is a reading of the face the planner can use (for
   example a wall from -X in place of a slanted face from +Y).
3. Plan with that reading's direction allowed (`start_directions`, or in `only_directions`), then
   check with `maps` whether the feature is machined and what else became unmachined or untouched.

Not every listed feature can be cut. A wall that meets another face in a sharp inside corner along
the tool axis cannot be finished with a round tool, and a wall the full depth of the part may be
beyond every tool in the crib. The plan leaves it unmachined without saying why. Try the opposite
direction, another reading of the same face, or a longer tool before calling it impossible.

## A direction the part does not list

`report.candidate_directions` are only the directions the analysis chose to look from. The Engine
plans from any direction once the part has been analyzed from it, with `recipes/directions.py` in
this skill's folder (give `camkit run` its full path):

```sh
camkit run --document HANDLE recipes/directions.py                 # candidates, added, can add
camkit run --document HANDLE recipes/directions.py --add 0 1 0     # dry run: what it costs
camkit run --document HANDLE recipes/directions.py --add 0 1 0 --go
```

`--add` takes any length (part space; `--world` for a Fusion world direction) and can be repeated.
With `--go` it analyzes the part again from those directions (metered, 1 analysis), prints the new
lists and says which became candidates. In a script it is
`job.engine.analyze(source.step, directions=[d])`. Then:

- The new analysis is now the part's current one: `job.engine.analyze(source.step)` without
  `directions` returns it (the newest recorded analysis that has every direction added to the part),
  and so does every recipe. `directions.py` without `--add` lists it. A direction already added, or
  within 0.1° of a candidate, is refused before spending ("already added to the part").
- Plans made before the add are not used again: plan again (`plan_report_changed`).
- Copy the direction from the candidates as served (`report.direction_along(v)`). One added as the
  opposite of an existing direction is stored as the exact opposite, and one whose analysis fails
  adds nothing.
- Read the features again before planning: the new direction brings features of its own, and the
  report's `preparationId` may change. `list_features.py`, `plan_top_first.py` and the other
  recipes read the new analysis.
- A face normal is the usual thing to add: "cut this face square on" is that face's normal, which
  Fusion gives for a picked face (world: `--world`). `query_maps.py --at X Y Z` gives the normal of
  the region at a point (part space; flat regions only, flatness near 1), but needs a recorded plan:
  before one exists, use the picked face's normal with `--world`.
- The part keeps an added direction for good (every later analysis and plan looks from it too),
  and takes at most 12. Add what the request needs, not every direction under "can add".

## Real tools from a Fusion library

`[library]` is the document's library (`source = "document"`, the default when the document has
tools; a part opened from STEP has none), a Fusion library by `url` (`tool_libraries.py` lists them),
or a library file by `path` (Fusion keeps local libraries as JSON, or export one with
`ToolLibrary.toJson()`). Apply copies the plan's tools into the open document by GUID; it changes no
tool already there. Pass the library whole and let the Engine choose tools and feeds; report
which tools the plan used. Map presets only when the user asks for the library's own cutting data:

```toml
[library.presets]
face = ["AluWrought_Face_Finish"]
adaptiveRough = ["AluWrought_Adaptive_Rough"]
drill = ["AluWrought_Drill"]
```

Each purpose takes up to 8 preset names, tried in order; read them out of the library, since they
differ by vendor. A purpose left out is priced from the material. The kit always sends
`fallbackTools=false`: only library tools are planned. A library the Engine has expired is uploaded
again on the next plan.

## Not in the kit yet

The Engine accepts these; the kit does not send them. Say so plainly rather than working around it.
What was learned about them (2026-11-30) is kept for when they are added:

- **A feature per stated setup** (`planSpec.setups[].features`, by regions and `featureType`). A
  pinned feature can come back unmachined with no reason given.
- **`exclusiveRegions`**: no other setup may machine those regions; it does not make this setup
  machine them. Use it only after a run has shown the feature is machined, or those faces are left
  uncut everywhere with no issue raised.
- **Directions the planner may add** as a list (`additionalDirections`). The kit sends only `[]`
  (`only_directions`) or no list (`start_directions`).
- **Automatic flat-bar stock** with oversize and snap; its grip (`oversizeZBottom`, default 6.35 mm)
  follows the first setup, so stating another first setup moves the grip.
- **Several libraries in one crib**, and the Engine's generated (`implicit`) tools.
