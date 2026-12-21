# Engine API notes

Behaviour observed on Engine API 1.49.0 with kernel 0.36.0 (2026-11-30). Plans, toolpaths and the
CAM export are experimental and may change in any release; when something here stops matching,
trust the API's own `/v1/openapi.json` and update this file.

## How the API works

- Compute calls return a job id. The runner waits for the job; there are no webhooks.
- Results expire: retention is 15 days, and download URLs last about 15 minutes. The runner saves
  everything at once for that reason.
- The rate limit is 100 requests per minute per key by default.

## Token usage

For when the person asks; do not raise it yourself. Toolpath counts usage in tokens of two kinds,
DFM and Quoting, against the organization's plan. Read from the Engine API's code on 2026-12-18; the
counts below are its settings then and may change.

- **Uses a DFM token:** analyzing a part, changing its features, measuring feature datasheets, and
  planning.
- **Uses a Quoting token:** calculating toolpaths.
- **Uses no token:** uploading a file or part, reading or downloading any result, listing, waiting
  on a job, and anything to do with tool libraries or holders.
- **One token covers a part for a while.** After a part's first DFM token, the next 19 DFM calls on
  that part within 7 days use no further token; planning it again with other inputs is among them.
  After its first Quoting token, the next 4 toolpath calculations on it within 7 days use none. Once
  the count or the 7 days run out, the next call uses a token and covers the part afresh.
- **Cover follows the part, not the file.** Uploading the same STEP again makes a new part, which
  uses its own tokens. Planning again through the runner stays on the part already uploaded.
- **Nothing done, nothing used.** A request refused before its job starts, and a job that fails, use
  no token. Sending a request again with the same Idempotency-Key, as the runner does on a retry,
  uses none.
- **How much is used or left** is on the Usage page of the Toolpath Portal. The API does not report
  it, so never state a count, a balance or a price; point the person there.

## What a plan does and does not tell you

| You might assume | What happens |
| --- | --- |
| No `issues` means everything is machined | A feature pinned to a setup can be left unmachined with no issue. Regions can also be touched by no operation at all. Check `untouchedRegions`. |
| `unmachined` in a setup means the face is left | It is that setup's view. A later setup may machine the same regions. |
| A refused pass shows in `issues` | It shows as `refusedCount`. The reason is only in the CAM export (`job.json`), on the action. |
| Machining time includes tool changes | It does not, whatever `toolChangeSeconds` says. |
| `maxRpm` limits every tool | Not tools from a Fusion library. |
| Every action cuts something | Some actions have no cutting moves (`emptyActions`). |
| The same tool appears once | Tools that differ only in stickout, or by rounding in the last decimal place, are listed separately and count as tool changes. |

## Identifiers

- A feature tag is hex. The API serves it without leading zeros; the CAM export pads it to 16
  characters. Normalise before joining. The runner does.
- Region indices and the `preparationId` belong to one kernel version.
- Setups have no names. Refer to them by index and direction.

## Planner tendencies worth checking

These are tendencies seen across ten test parts, not rules. Check them in the numbers before
repeating them to anyone.

- Floors are often finished with a bull-nose tool that has a large corner radius. The flat on such
  a tool is small, so the pass is long and mostly not cutting. On two parts this was a quarter of
  the machining time.
- Close to half of all path length can be non-cutting moves.
- Fillets and small slanted faces are often finished with a long 3D pass from above when the same
  faces are listed as a wall from another direction. It is worth testing the wall, but the planner
  does not always accept it.
- Narrow slots can be left uncut with nothing reported. One part had a 1.6 mm slot whose two walls
  no tool went near.
- Chamfer passes are sometimes refused because the tool's shaft would touch material that earlier
  passes left.

## The CAM export

`cam-export.zip` holds `job.json`, `part.step`, a STEP sheet per action that has surfaces, and a
binary toolpath per action. Do not translate it into CAM operations yourself; the `toolpath-fusion`
skill uses a maintained importer. A plan with several planning jobs gives `cam-export-1.zip`,
`cam-export-2.zip`, … instead, one per job. If you need to read it:

- Toolpath points and hole positions are in part coordinates. A point is the tool tip.
- Heights are measured along the setup direction from the part's origin.
- 2D curves are in the setup's own frame.
- Walls are wound with the metal on the left. Curves on a floor are an outer travel limit plus
  keep-out islands, not the floor's outline.
