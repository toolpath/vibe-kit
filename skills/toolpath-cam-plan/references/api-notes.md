# Engine API notes

Behaviour observed on Engine API 1.49.0 with kernel 0.36.0 (2026-11-30), on ten test parts. Plans,
toolpaths and the CAM export are experimental and may change in any release. When something here
stops matching, trust the API's own `/v1/openapi.json` and update this file with the date.

## How the API works

- Compute calls return a job id; the kit waits for the job on its event stream. There are no
  webhooks.
- Results expire: retention is 15 days, and download URLs last about 15 minutes. The kit keeps the
  CAM export in the workspace once it has read it.
- The rate limit is 100 requests per minute per key by default.
- Metered: analysis (with its datasheets), plans and toolpath calculations. Every new plan is
  billed; reading datasheets and earlier results is not (§6 of the skill).

## What a plan does and does not tell you

| You might assume | What happens |
| --- | --- |
| No issues means everything is machined | A feature pinned to a setup can be left unmachined with no issue, and regions can be named by no action at all. Read `plan.untouched_regions`. |
| `unmachined` in a setup means the face is left | It is that setup's view. A later setup may machine the same regions. |
| A refused pass shows in the issues | It does not. It is in `result.refused` after toolpaths. On 1.49.0 the reason was only in the CAM export's `job.json`; if `refused_reason` is empty, read the export. |
| Machining time includes tool changes | It does not, whatever `[machine].tool_change_seconds` says. Add `plan.tool_changes` × seconds yourself. |
| `max_rpm` limits every tool | Not tools from a Fusion library: their presets run as written, so a plan can run at 20,000 rpm on a machine stated as 12,000. Run the machine limit check. |
| Every action cuts something | Some have no cutting move (`result.empty`). |
| The same tool appears once | Tools that differ only in stickout, or by rounding in the last decimal place, are listed separately and count as tool changes. |
| Less grip stock gives a better plan | It made plans worse: halving the material under the part slowed one part and gave another an extra setup and four uncut features. |
| Material is a grade | It is a class: `Aluminum`, `LowCarbonSteel` or `StainlessSteel`. |

## Identifiers

- A feature tag is hex. The API serves it without leading zeros; the CAM export pads it to 16
  characters. Compare them as numbers if you join them yourself; prefer `job.maps(...)`.
- Region indices and the `preparationId` belong to one kernel version.
- Setups have no names. Refer to them by index and direction.

## Planner tendencies worth checking

Tendencies seen across the ten parts, not rules. Check them in the numbers before repeating them.

- Floors are often finished with a bull-nose tool that has a large corner radius. The flat on such a
  tool is small, so the pass is long and mostly not cutting. On two parts this was a quarter of the
  machining time.
- Close to half of all path length can be non-cutting moves.
- Fillets and small slanted faces are often finished with a long 3D pass from above when the same
  faces are listed as a wall from another direction. Testing the wall is worth a plan, but the
  planner does not always accept it.
- Narrow slots can be left uncut with nothing reported. One part had a 1.6 mm slot whose two walls
  no tool went near.
- Chamfer passes are sometimes refused because the tool's shaft would touch material that earlier
  passes left.

## The CAM export

The export holds `job.json`, `part.step`, a STEP sheet per action that has surfaces, and a binary
toolpath per action. Do not translate it into CAM operations yourself: apply uses the kit's
translation. If you need to read it, use `job.cam_export(plan)`:

- Toolpath points and hole positions are in part coordinates. A point is the tool tip.
- Heights are measured along the setup direction from the part's origin.
- 2D curves are in the setup's own frame.
- Walls are wound with the metal on the left. Curves on a floor are an outer travel limit plus
  keep-out islands, not the floor's outline.
