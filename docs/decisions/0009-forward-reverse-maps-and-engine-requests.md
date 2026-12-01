# 0009. Forward and reverse maps, and Engine change requests

Status: Accepted (interim). Built client-side as `camkit.maps` (`job.maps`); the Engine requests
stay open.

## Context

The kit joins Toolpath and Fusion structures one case at a time (holes, pockets, actions, tools).
When this was proposed it had no region to face map, no query from a Fusion face back to a
feature or action, and no record of how sure each join was. See [mapping](../mapping.md) for the inventory.

## Decision

Add one map layer. Every join returns evidence and a confidence:

- region to faces and face to regions;
- feature to faces and face to features;
- action to operation and operation to action, with whether the action's regions are exact;
- setup to Fusion setup;
- plan tool to library entry and Fusion tool back to plan tool keys;
- support geometry per action (sheets, toolpath, stock after, heights).

Until the Engine says it, compute region to faces on the client: download the analysis mesh, take
each region's triangle range, probe sample points against Fusion faces, vote, and check shape kind
and summed area per `splitOrigin`.

Ask the Engine for fields, in this order of value:

1. `Region.sourceFace`: the region's source face position in the uploaded solid and the file's
   entity id, nullable, with the import route that produced it.
2. `PlanAction.regionIdxs`: the regions an action machines.
3. Region ids on `plan.issues`.
4. A documented, versioned CAM export, obtainable without recalculating toolpaths
   ([0008](0008-cam-export-and-translation-port.md)).
5. Feature tags that stay stable across kernel versions and region renumbering.

## Consequences

- As built (`camkit.maps`, pure, plus `Workspace.maps` for reading and caching): the scale is
  `exact`, `high`, `medium`, `low`, `ambiguous`, `none`. `exact` is reserved for ids; geometry
  reaches `high` at most. The `Region` record keeps its triangle range; the mesh is cached by
  digest in the workspace `maps` table.
- The host point query exists (`kit_probe`, Fusion's minimum-distance measure), so freeform faces
  are matched too. Without it the kit falls back to analytic surfaces, capped at `medium`.
- Interim parts: region to face is geometric, an action's regions are its features' regions
  (`medium`), and export passes join actions by setup, order, tool and tags. Live on the fixture
  plate every region matched one face at `high`.
- With `Region.sourceFace` the region join becomes exact and the geometric path a cross-check.
- The requests change the Engine, not this repository. They are tracked outside it; more were
  added since (stable action ids, export action ids and sheet region ids, the plan's report id,
  content digests).
