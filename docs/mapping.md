# Toolpath and Fusion mapping

What each side calls an object, how the kit joins them today, and where it cannot. "Forward" means
Toolpath to Fusion. "Reverse" means Fusion to Toolpath.

[Implemented](#implemented) describes the code. The maps (`job.maps`) are the client-side,
interim form of [0009](decisions/0009-forward-reverse-maps-and-engine-requests.md).
[Engine fields requested](#engine-fields-requested) lists what would make them exact.

**Short answer.** The public API does not carry a face identity. The kit matches regions to Fusion
faces by geometry, builds native operations from the plan's CAM export, and joins everything else
by ids it records itself. Every join carries evidence and a confidence.

## Implemented

### What each side carries

Toolpath (Engine API 1.49.0, SDK 0.26.0):

| Structure       | Identity                                                            | Geometry it carries                                                                                                     | Notes                                                                        |
| --------------- | ------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------- |
| Part report     | `partId`, `reportId`, `preparationId`, `kernelVersion`, `bodyIndex` | `regions[]`, `features[]`, candidate directions, bounding box, analysis mesh URLs                                       | `preparationId` fixes the region numbering.                                  |
| Region          | `idx` (valid in one `preparationId`)                                | `shapeKind`, `area`, `splitOrigin`, a triangle range in the analysis mesh (the kit keeps it)                            | `splitOrigin` groups regions from one face. It is a label, not a face index. |
| Feature         | `featureId` (this report), `featureTag` (hex, plans use it)         | `regionIdxs[]`, `featureType`, `machiningDirection`                                                                     | Tags are stable within one kernel version only.                              |
| Datasheet       | `featureId`                                                         | Z bounds, floor and wall flags, `facts` per type, contours in the feature's tool frame, hole mouth center in part space | The kit's geometry source. No face ids.                                      |
| Plan            | `planId`                                                            | Setups (direction, actions, unmachined tags), tools by `key`, trimmed features, issues                                  | Action ids and tool keys are plan-scoped.                                    |
| Plan action     | `actionId`, `idx`                                                   | `intent` (coarse), `featureTags[]`, `toolKey`, spindle, cutting feed, stepdown, stepover                                | No regions, depths, allowances, passes or strategy.                          |
| Trimmed feature | `featureTag`                                                        | `regionIdxs[]`, `fromFeatureTag`                                                                                        | No `featureId`, so no datasheet.                                             |
| Plan issue      | `kind`                                                              | Aggregate `area` and `regionCount`                                                                                      | No region ids.                                                               |
| Plan tool       | `key` (this plan)                                                   | `source`: Fusion library id, entry index, optional GUID, or synthesized; assembly                                       | Synthesized tools have no GUID or holder.                                    |
| CAM export      | per plan, after a toolpath calculation                              | Per pass: tactic, drive and boundary curves, heights, stocks, feeds, leads, links, machined-face sheets                 | Experimental format. No `actionId`. Null when a path tilts the tool.         |

Fusion (host protocol 1.0):

| Identity                                                             | Stability                                                                                | Use                                   |
| -------------------------------------------------------------------- | ---------------------------------------------------------------------------------------- | ------------------------------------- |
| `DataFile.id`                                                        | Per design lineage                                                                       | Workspace identity                    |
| Body `revisionId`                                                    | Changes on body edits                                                                    | Guards capture, face reads and writes |
| Face index in `body.faces`                                           | One revision                                                                             | The face reference                    |
| Nearest face to a point (`kit_probe`)                                | One revision                                                                             | Region to face matching               |
| `tempId`                                                             | One call                                                                                 | Adjacency inside a face read          |
| Occurrence path                                                      | Design path                                                                              | Target and selection scope            |
| `Operation.operationId`                                              | Per document                                                                             | Read-back and ownership               |
| Attributes `toolpath.camkit/{workspace_id, logical_id, mutation_id}` | Saved in the document                                                                    | Operation to pass, then to its action |
| Tool `guid`, entry SHA-256                                           | GUID is stable. Fusion rewrites some fields (tip diameter, grade, preset feeds) on save. | Tool binding                          |

Entity tokens are not used.

### The joins

| Join                        | Forward                                                                   | Reverse                           | How                                                                                                                                               |
| --------------------------- | ------------------------------------------------------------------------- | --------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------- |
| Region to faces             | `maps.region(i)`                                                          | `maps.face(i)`                    | Geometric: probe points on each region's mesh triangles, at most `high`. See below.                                                               |
| Feature to faces            | `maps.feature(tag)`                                                       | `maps.face(i)`                    | Composed from region to faces. The hole and pocket binders (below) add `datasheet_binding` evidence; trimmed features use the plan's region list. |
| Action to regions and faces | union of its features' regions (`medium`), plus sheet matches (`high`)    | `maps.face(i)`                    | The Engine's own region set for an action is not exposed. Whole-part actions without tags have no regions.                                        |
| Action to operation         | every pass of the CAM export with a translation                           | `maps.operation(id)`              | Marker and mutation record (`exact`); an unmarked operation by tool and strategy (`low`). Table below.                                            |
| Setup to Fusion setup       | The export setup's WCS (or the shop frame along the same axis) and stock  | `logical_id` `<plan>/setup/<idx>` | From the CAM export.                                                                                                                              |
| Plan tool to Fusion tool    | `source` to the captured library snapshot entry to the live document tool | `maps.tool(guid)`                 | By GUID and identity fields (`exact`).                                                                                                            |
| Report to plan              | `preparationId` and kernel version must match                             | none                              | Else `kernel_mismatch`; an unverified region space is a preview note. A plan response carries no report id.                                                        |

**Region to faces** (`camkit.maps.regions`). The kit downloads the report's analysis mesh
(unmetered, cached by digest), samples up to 24 area-weighted points per region, asks the add-in for
the nearest face of each (`kit_probe`, Fusion's `measureMinimumDistance`) and takes the vote. It
checks `shapeKind` against the surface type, summed area per face (2 %), one face per
`splitOrigin`, and faces split into several regions. Without `kit_probe` it falls back to analytic
surfaces, capped at `medium`. `exact` is reserved for an Engine face id.

**Feature to faces, holes** (`bind_holes.py`). Evidence for the maps only. The face set is cylinders whose axis is parallel to
the machining direction (0.1 degrees) and passes through the datasheet's mouth center, with radius
within 0.01 mm, and which together span the feature's depth. End topology is checked: a through
hole needs a proven second opening, a blind hole a floor. Several faces may form one hole (split
cylinders). Counterbores and other coaxial steps, and threaded holes, are `unsupported`. More
candidate surface than one hole can hold is `ambiguous`. Hole feature types other than
`through_hole` and `blind_hole` have no profile.

**Feature to faces, pockets** (`bind_pockets.py`). Evidence for the maps only. The floor is the planar face matching the
datasheet contour at the floor's Z, compared in the tool frame with analytic arcs and lines (or
sampling with at most 0.002 mm chord error). The walls are the faces across the floor's edges.
Islands, open and filleted pockets, non-planar floors and unsupported curves are refused with a
reason.

**Action to operation** ([0011](decisions/0011-broad-native-apply.md)). The source is the plan's
CAM export (after a toolpath calculation), not the public action: every pass states its tactic,
curves, heights, stocks and feeds. `camkit.cam_export.translate` makes each pass one or more Fusion
operation specs and the executor builds them (`kit_exec_prepare`, `kit_exec_operation`). Export
passes join to plan actions by setup, order, tool key and feature tags (`join_plan`). Drawn
boundary polylines are refitted to lines and arcs within a quarter of the pass's arc fit (mapping
rules 3); the chains a tool machines are drawn as tp-rs gave them.

| Pass kind (Toolpath tactic)                                                                                                                           | Fusion strategy                                                                              | Evidence                                   |
| -------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------- | ------------------------------------------ |
| `facing`, `adaptive`, `floor`, `wall`, `drill`                                                                                                     | `face`, `adaptive`, `flat`, `contour2d`, `drill`                                             | live (test plate): built and generated valid  |
| `pocket_clearing`, `corner_round`, `helix`, `hole_wall`, `annular_floor`, `chamfer`, `undercut`, `surface`, `spiral`, `slot`, `tap`, `thread_mill` | `pocket_clearing`, `contour2d`, `scallop`/`geodesic`, `spiral`, `slot`, `drill`, `thread`    | untested: built only with `allow_untested` |
| trace, unknown tactics, turning                                                                                                                    | none                                                                                         | `unsupported_strategy`, listed             |
| a pass of a held plan setup (`holds=`)                                                                                                             | the same strategy, in the hold's Fusion setup with `overrideToolView` on the setup's own WCS | live (scratch plate, host path)            |

Every value comes from the export (origin `export`) or a preview override (`override`); the tool
preset comes from `[library.presets]` per purpose. A spindle above the shop's `max_rpm` blocks the
pass (`machine_limit`), because the Engine can return a speed above the limit it was given (15000 rpm
against 8000, observed). A native operation is keyed by its pass (kind, ordinal among the setup's
passes of that kind, tool key, feature tags, operation number), not by the action id, which the
Engine re-mints when toolpaths are calculated; the record keeps the current action id.

**Plan tool to Fusion tool.** The plan's `source` names a library id and entry. The kit resolves
that to the entry in the library snapshot it uploaded (same digest), then to the live document
tool, comparing GUID, type, description, unit, vendor and product ids, cutting geometry, holder and
tool number. Fusion's own rewrites are ignored. Outcomes are `missing_tool` (synthesized, no live
match, unknown preset), `tool_changed` and `library_changed`. A native operation is created only
after the host confirms the document entry's SHA-256.

### Observed facts

- STEP face order equalled Fusion's `body.faces` order on every recorded capture (21 of 21 on the
  fixture plate by surface type, origin, axis and radius). That is one geometry, not a guarantee.
  The kit does not rely on it.
- Region indices do not equal Fusion face indices. On the fixture plate region `i` was Fusion face
  `20 - i` for all 21 regions (probe, all `high`): the Engine numbered the faces in reverse.
- The STEP export declares an inch length unit in its units context, while the capture record's
  export settings say `mm`. The Engine reads the file correctly. The recorded label is wrong.
- Two exports of an unchanged body differ in a header timestamp and product id, so the file hash is
  not an identity. The kit reuses the archived export for an unchanged revision and placement.
- Setting a face's appearance (an override) left the body's `revisionId` unchanged, on a Part-intent
  root body and on an occurrence's native face; `Appearance.deleteMe` removed unused design
  appearances; the kit's write receipt does not show appearance changes (Fusion 2706.1.17, scratch
  documents, 2026-12-01). Colouring therefore does not make maps stale.

### Maps

`job.maps(report, plan, source=source)` builds `PartMaps` (`camkit.maps`) for one plan on one
captured body. It is unmetered: it reads the recorded report and plan, the analysis mesh, an already
calculated CAM export (never calculating one), the document's tools and CAM tree, and probes the
body. The result is cached in the workspace `maps` table, keyed by its inputs.

- Views, both directions: `maps.face(i)`, `maps.region(i)`, `maps.feature(tag)`,
  `maps.action(id)`, `maps.operation(id)`, `maps.setup(idx)`, `maps.tool(key_or_guid)`. Each has
  `summary()`, `of_kind(kind)` and `ids(kind, floor=...)`. Unknown ids and ambiguity never raise:
  every candidate is returned.
- Confidence: `exact` (ids the Engine or the kit stated), `high` (geometry agrees with every check),
  `medium` (approximate, such as an action's regions), `low` (a hint, such as the same tool),
  `ambiguous` (several candidates), `none`.
- `maps.missing` names absent inputs (no export, no CAM tree, no probe) and what that costs.
- `maps.support` holds each action's support geometry in Fusion world mm: machined-face sheets,
  tactic curves, hole lines, the setup WCS, the stock box and the tool axis.
- A changed body revision, capture or report raises `stale_map`: capture or analyze again.
- Position: `nearest_regions(mesh, report.regions, point)` (`camkit.maps.placement`) ranks regions
  by exact distance from a part point to their mesh triangles, with the centroid distance beside it,
  and `region_geometries` gives each region's area, centroid, mean normal, flatness and box. A ring
  or split face has its centroid off the surface, so ranking by centroid alone would miss it.
  `query_maps.py --at X Y Z` takes Fusion world mm.
- Colour by feature: `plan_feature_colours(maps, plan, faces)` (`camkit.maps.colours`) gives each
  face the feature type of the last action that machines its regions (at `high` or better). A face
  whose regions differ takes its largest machined region's and is counted mixed. The
  `colour_features.py` recipe writes it through `job.fusion_python(mode="write")` as appearances
  named `Toolpath feature: <type>`; `--clear` removes them.
- Motion check: `job.check_motion(report, plan)` checks the plan's CAM export motion and, for the
  operations the workspace applied, Fusion's posted motion against the analysis mesh. Each finding
  names its regions' faces and features from the maps.
- Feature tags: the CAM export writes 16 hex digits, the API drops leading zeros. The export reader
  stores the API's form, so export, plan and report join on one tag.

### Gaps

| Gap                                                     | Effect                                                                                                                          |
| ------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------- |
| No face identity on regions                             | Region to face is geometric (at most `high`). Freeform faces depend on the probe.                                               |
| The CAM export exists only after a toolpath calculation | Apply needs one metered calculation per plan ([0011](decisions/0011-broad-native-apply.md)); it re-mints the action ids.        |
| Region to feature is many to many                       | A region can belong to several features. A Fusion face can be several regions.                                                  |
| Action regions are the union of feature regions         | The Engine's own region set for an action is not exposed (`medium`). Blends and folded features are lost.                       |
| Export passes carry no action id                        | Passes join plan actions by setup, order, tool key and tags.                                                                    |
| Stale identity                                          | Feature tags change with kernel version and renumbering. A face index holds for one revision only. Plan tool keys are per plan. |
| Plan issues carry no region ids                         | The kit compares aggregates only.                                                                                               |
| No setup id from the Engine                             | The CAM export states each setup's WCS and stock; setups join by position.                                                      |
| The Engine does not report which preset an action used  | `[library.presets]` in `shop.toml` picks it.                                                                                    |
| A plan read by id does not name its report              | The caller passes the report; the maps refuse a plan read against another one (`report_mismatch`).                              |

## Engine fields requested

These change the Engine, not this repository. Until then the interim column is what the kit does.

| Field                                                                                                     | Why                                                                                 | Interim                                            |
| --------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------- | -------------------------------------------------- |
| `Region.sourceFace`: the region's source face in the uploaded solid, its file entity id, the import route | Exact region to face                                                                | Probe matching (`high` at best)                    |
| `PlanAction.regionIdxs`: the regions an action machines                                                   | Exact action to region and face                                                     | Union of feature regions (`medium`), sheet matches |
| Region ids on `plan.issues`                                                                               | Say which surfaces are unseen, out of play or incomplete                            | Aggregate counts                                   |
| A documented, versioned CAM export, obtainable without recalculating toolpaths                            | Apply's source of truth ([0008](decisions/0008-cam-export-and-translation-port.md)) | One calculation per plan                           |
| Feature tags stable across kernel versions and renumbering                                                | Joins break when tags change                                                        | Re-resolve geometrically                           |
| Export actions carry the plan's `actionId`; stable action ids for a plan's life                           | Exact pass to action join; no re-minting                                            | Join by setup, order, tool and tags; key by pass   |
| Export sheets state their region indices; export tools state their library origin                         | Sheet to region, and a self-contained export                                        | Geometric sheet matching; the plan's tool `source` |
| `PlanResponse.reportId`; content digests beside presigned URLs                                            | Staleness checks and caching without downloading                                    | The caller passes the report; download and hash    |
