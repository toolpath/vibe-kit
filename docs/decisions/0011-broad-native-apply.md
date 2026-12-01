# 0011. Build every CAM-export pass natively, keyed by pass

Status: Accepted

## Context

Apply built native operations only for drill, spot drill and 2D pocket/adaptive roughs, from the
public plan action plus shop policy and exemplar operations. Every other pass was reported, not
built. The public action lacks what a Fusion operation needs (tactic, curves, heights, stocks,
leads, cycles); the CAM export ([0008](0008-cam-export-and-translation-port.md)) states all of it,
and the kit's executor (`kit_exec_*`) builds any translated pass, proven live on plate A (7 of 7
passes generated valid).

Calculating a plan's toolpaths (the only way to get the export) re-mints the plan's action ids
(plate A: AdaptiveRough `0da4ed2a` became `46f397af`). Operations keyed by
`<plan>/setup/<idx>/<action id>` then no longer join their action, and a rerun would build them
again.

## Decision

- **Source.** The plan's CAM export is what apply builds. `job.preview` reads an already
  calculated export (unmetered) and otherwise stops with `toolpaths_required` ("needs a toolpath
  calculation: metered"). Only the explicit `job.calculate_toolpaths(plan)` spends (receipts,
  `reuse_only` honored). Export passes join plan actions by setup, order, tool key and tags.
- **Preview.** One `PassPreview` per pass: maps evidence of its action, its operation specs
  (strategy, every parameter with origin `export` or `override`, selection, the tool bound through
  the library snapshot, GUID and drift-tolerant identity), prerequisites (an earlier pass on the
  same features or regions), machine-limit findings (separate from DFM and kernel issues) and a
  status: `ready`, `untested`, `blocked` or `unsupported`. `ready` holds only whole chains.
- **Untested vs unsupported.** `untested_strategy`: a translation exists but the kind was never
  built and generated live (all but facing, adaptive, floor, wall, drill); apply builds it only
  for kinds in `allow_untested`. `unsupported_strategy`: no translation (trace, unknown tactics,
  turning; 3+2 holds are not grouped, see the update below): listed, never built.
- **Apply.** Setup by `Fusion.prepare_setup` (owned setup, hidden helper geometry, selections drawn
  first), each operation by `Fusion.execute_operation` (create, select, stamp, read back in one
  host call). One refusal never stops the rest; a dependent of a failed pass is blocked. Mutation
  rows are written `pending` before sending; timeouts are `indeterminate` and resolved from
  markers or listed candidates, never retried. A disabled parameter that keeps Fusion's own value
  is a note, not a failure. Read-back and the proposal digest name the tool by GUID and snapshot
  identity, not its JSON digest, which Fusion rewrites on save and reopen (found live). A kept,
  hand-edited rough still lets its finishing passes apply.
- **Identity.** A native operation's logical identity is (workspace, capture target, plan, setup
  index, pass key). The pass key is `<kind>.<ordinal among the setup's passes of that kind>.<tool
key>.<sorted feature tags>#<operation number>`; the plan's action id is a mutable attribute of the
  record, updated when a rerun re-matches it. The plan id stays in the key: re-minting keeps it,
  and a different plan still needs the deliberate `additional_setup`. Schema 6 migrates existing
  rows in one transaction: their key becomes `action:<id>` (no pass key equals it) and their action
  id is kept; a setup of the retired path blocks apply (`legacy_setup`).
- **Removed.** The drill/spot/pocket/adaptive strategy profiles, exemplar operations
  (`[operations.<profile>]` in `shop.toml`, the saved profiles), the per-action translation and the
  policy arguments: the export states allowances, stock to leave, heights and cycles. The hole and
  pocket binders remain as evidence for the maps only. The `exemplar_profiles` table is kept
  unused rather than dropped.

## Consequences

- Any milling plan's passes reach Fusion, at the cost of one metered toolpath calculation per plan.
- Reruns are idempotent across re-minted action ids; maps link operations to actions through the
  record's current action id (`exact`).
- The pass key depends on the export's kinds, order and tags. A replan that reorders passes of one
  kind is a different plan anyway. An open Engine request (stable action ids) remains the root fix; export actions
  carrying the action id would make the join exact.
- Sheets are imported only when the setup is prepared; a sheet-based pass applied later into an
  existing setup is refused `selection_failed` and needs the setup rebuilt.
- Heights are written as WCS z from the export (the Toolpath kernel assumes the faced stock, so Fusion's
  adaptive may warn that the top height is below the stock); leads stay at Fusion defaults.

## Update 2026-12-01 ([0013](0013-merge-with-vibe-kit.md))

- 3+2 holds are grouped (`holds=`): plan setups go into one Fusion setup, each tilted one's
  operations with a tool orientation of its own WCS. Turning stays `unsupported_strategy`.
