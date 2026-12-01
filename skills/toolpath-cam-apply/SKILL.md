---
name: toolpath-cam-apply
description: Apply and verify a Toolpath CAM Kit plan in the Autodesk Fusion document that is open now (every pass of the plan's CAM export becomes a native Fusion operation: preview, apply, generate and verify, recover a moved part, changed tool library or uncertain write). Use only when the user asks to put, load or apply a Toolpath plan into Fusion, or to check or repair the operations the kit created. Not for planning questions (use toolpath-cam-plan) or other CAD/CAM work.
---

# Toolpath CAM apply

Toolpath CAM Kit {{CAMKIT_VERSION}}. Run every kit command through the launcher exactly as written:
`{{CAMKIT}}`. Recipes are in this skill's `recipes/` folder; read one before running it and pass its
absolute path. This skill writes to the user's Fusion document: preview first, apply only what the
user approved, and never delete, rename or move their setups, operations or tools.

No typed tool for what the user asks (machines, posts, NC programs, templates, simulation, any
other Fusion API)? Use the companion `toolpath-fusion-python` skill, and
never tell the user it cannot be done before trying the API.

## 1. Pin the document and resume its job

1. Run `{{CAMKIT}} context --json` at the start of every request and use its `document` handle in
   every run: `{{CAMKIT}} run --document '<handle>' <recipe> [args]`. If the user named a part,
   confirm the open document is that part.
2. `stale_document`: another document became active; nothing was written. Rerun `context`, confirm
   the design with the user, and preview again. Never apply a preview to a different document.
3. `{{CAMKIT}} workspace --document '<handle>' --json`. `created: true` means no plan exists yet:
   plan first with the companion `toolpath-cam-plan` skill. Other error codes are in that skill's table.

## 2. Recorded plans and toolpaths only: apply never spends

Apply builds from the plan's **CAM export**, which exists only after a toolpath calculation. The apply
recipes reuse recorded Engine work and stop with `would_spend` (analysis or plan not recorded) or
`toolpaths_required` (toolpaths not calculated) before anything metered is sent: nothing was spent.
Then use `toolpath-cam-plan`: `plan_top_first.py`, then `calculate_toolpaths.py`, each run first
without `--go` to read its cost and again with `--go` after the user's go. Rerun the preview.
`--plan top-only|top-first|free` picks the recorded plan; `--library-id ID` reuses a plan made from
an earlier upload of the tool library.

## 3. Preview every pass

`{{CAMKIT}} run --document '<handle>' <skill>/recipes/apply_setup.py --dry-run` prints one preview
per Fusion setup (`--setup N` for the one holding plan setup N) and writes nothing. In a script:
`preview = job.preview(source, plan.setups[0], plan=plan)`.

| Preview part | Meaning |
| --- | --- |
| header, `setup` | Document, captured body and revision, plan id; the export setup's WCS (or the shop `[frame]` when it lies along the same axis, or a hold's frame) and the export's stock box, part mm, or "stock continued from setup N" for every setup after the first. |
| one row per pass | `name [kind] status (code) strategies action`. Status `ready`, `untested`, `blocked` or `unsupported`; `-> next query` when not ready. |
| operations | Strategy, native name, document tool `[index]` and description, selection (curves drawn in hidden helper geometry, hole points, sheet faces, part cylinders), prerequisites. `--values` prints every parameter with its origin `[export]` or `[override]`. |
| evidence | The action's maps: features, regions, faces and tool with confidence (`exact`, `high`, `medium`, `low`, `ambiguous`). |
| findings, notes | Machine-limit findings (block their pass; `not_checked` is not a pass); a 3+2 hold; continued stock; turning setups; an uncalculated export; maps unavailable. |

`preview.ready` holds the operations of passes whose whole chain passed; `preview.blocked` the rest;
`preview.pass_(signature | action id | name)` one pass. Show the user the passes, every blocked and
untested row, and get their go. `--passes KEY ...` applies a subset.

## 4. Pass codes: what to say and do next

| Code | Do this |
| --- | --- |
| `untested_strategy` | The kind translates but was never verified live (only facing, adaptive, floor, wall and drill were). Show its operations; build it only if the user accepts: `--allow-untested pocket_clearing` (`job.apply(preview, allow_untested=[...])`). |
| `unsupported_strategy` | No Fusion translation (trace, an unmapped tactic, turning): listed, never built; apply leaves a kit note in the setup saying so. The programmer does it by hand. |
| `missing_tool`, `tool_changed`, `library_changed` | `recover_changed_library.py`. Never swap in a similar tool. Fusion's own rewrites (tip diameter, grade, `f_n`) are tolerated. |
| `machine_limit`, `missing_spindle_speed` | The export's spindle exceeds `[machine].max_rpm`. Ask for an rpm within the cap: `--edit PASS:tool_spindleSpeed='8000 rpm'` (an override; its feeds were planned for the old spindle, say so). |
| `dependency_blocked` | An earlier pass on the same features is blocked (a finish whose rough is blocked). Never apply the finish alone. |
| `independence_unproven` | An earlier pass has unknown regions: `--assume-independent PASS` only when the programmer confirms it. |
| `source_changed` | The body or its placement changed since capture or planning: `recover_moved_occurrence.py`. |
| `unknown_setup`, `unknown_pass` | Use a setup index or pass key the preview printed. |
| `hold_invalid`, `hold_pass_clash` | A hold names a setup the plan has not, one twice, or setups that are not consecutive and ascending; or two held setups have a pass with one key: hold them separately. |
| any other code | Report the code and message; the plan skill's error table covers connection and Engine codes. |

## 5. Applying a 3+2 hold

A plan made for 3+2 has one plan setup per tilt (`toolpath-cam-plan`, `three-plus-two.md`). Use a
hold only when the user asked for 3+2 or one setup; without, each tilt is its own Fusion setup,
which is right for the toolpaths but not how a 3+2 job is run.

`apply_setup.py --hold 1,2,3,4:0,1,0` (`job.preview(source, plan.setups[1], plan=plan,
holds=[Hold((1, 2, 3, 4), Vec3(0, 1, 0))])`) makes plan setups 1 to 4 one Fusion setup named
`CAM Kit setup 1 <direction> 3+2 <plan>`, facing +Y. The direction is the way the setup faces, away
from the side the part is held on; ask, or say what you assumed. Leave it out to take the first
member's. A hold takes consecutive plan setups in ascending order, as tp-rs planned their stock
(`hold_invalid` otherwise).

- A hold's setups are consecutive and ascending in plan order (`1,2,3,4`, not `1,3` or `3,1`): the
  later setups continue from the stock the earlier ones left.
- Each tilted member's operations get a tool orientation of its own WCS (construction lines in the
  helper geometry), their heights WCS z there. Where Fusion refuses the orientation the operation is
  not made (`orientation_refused`, a kit note says so): built in the setup's orientation it would cut
  from the wrong side.
- The setup's WCS comes from a body face or edge along each axis, else from helper construction
  lines (`orientation` in the setup's read-back says which).
- A setup applied without the hold, with another, or facing another way conflicts (`hold_changed`):
  apply with the holds used then, or delete that setup in Fusion and `--release-missing` first.

## 6. Overrides

`--edit PASS:name=value` (`preview.edit(pass, name=value)`) makes a new preview; `PASS` is a pass
signature, name or action id. Values: `true`/`false`, an integer, or an expression (`'2.5 mm'`,
`'3000 mm/min'`). The value is marked `[override]`, rechecked (machine limit, dependencies), and a
change to an export value is listed as a divergence. Only use values the user gave.

## 7. Apply, generate, fix, verify

`apply_setup.py` (no `--dry-run`) makes one owned setup per Fusion setup (`Fusion.prepare_setup`:
setup, hidden "Toolpath helper geometry", every selection drawn first) and each operation with
`Fusion.execute_operation`, then generates only those and reads back each path. One refused operation
never stops the others. An operation made on a later run (a pass refused before) goes before the
next pass of the plan already in the setup, not last; apply moves nothing else, and says when kit
operations are out of plan order in the CAM tree (`kit operations out of plan order`: the user
drags them back unless they ordered them so). Every setup after the first continues from the stock
the one before it left, as the Toolpath kernel's in-process stock does: applying it before that
setup is `blocked: previous_setup_missing`, and another setup in between in the CAM tree is refused
(`previous_setup_not_last`). Outcomes per operation:

| Outcome | Meaning |
| --- | --- |
| `applied` | Created, selected, stamped as kit-owned and read back. `note:` lines list writes the strategy lacks and disabled parameters that kept Fusion's own value. |
| `already_applied` | A rerun: nothing created, zero duplicates, also after the Engine re-minted the plan's action ids (`note: action id ... was updated`). |
| `blocked`, `failed` | Nothing written (`untested_strategy`, `dependency_blocked`, a host refusal such as `parameter_refused`: nothing of it is left), or written and kept (`readback_mismatch`). Nothing is deleted. |
| `failed` on an existing operation's edit | Fusion refused the edit, or it read back differently: the operation stays applied and is fine; `verify_job.py` shows `last kit edit <code>` with the expected and observed values, and the next apply tries the edit again. Never ask the user to delete it for this. |
| `indeterminate` | The write may or may not have happened (`host_timeout`): the next apply resolves it from the markers; `candidates` go to `recover_uncertain_write.py`. Never retry blindly. |
| `conflict: manual_edit` | The user edited a kit operation; kept. To change specific parameters anyway, `--edit` them: apply writes only those (`applied: authorized_edit`) and keeps the other hand edits. |
| `conflict: proposal_changed`, `kept_after_mismatch` | The export changed the strategy, tool or selection of an owned operation, or an earlier write read back wrong: show it; the user deletes it in Fusion, then `recover_uncertain_write.py --release-missing`. |
| `conflict: different_plan` | Another plan owns this setup: keep it, or `--additional-setup` (both stay). |
| `conflict: legacy_setup` | A setup from the kit's retired drill/pocket path: the user deletes it, then `--release-missing`. |
| `conflict: hold_changed` | The plan setup was applied in another grouping (see section 5). |
| `conflict: setup_changed` | The setup was applied from another proposal (WCS, stock or name, for example after a frame change): the user deletes it, then `--release-missing`. |
| `conflict: stock_chain_broken`, `later_setup_exists` | A continued setup no longer follows the setup it continues from in the CAM tree, or no longer continues its stock; or an earlier setup would be made after a later one. The user deletes the setups from there on, `--release-missing`, and applies them in order. |

Kit notes: a pass with no operation (unsupported, or failed in the Toolpath kernel) and an operation Fusion refused
each get a Manual NC comment in the setup, "`<pass> (note)`", saying why. It posts as a comment, so a
machinist sees the gap. Notes are kit-owned and replaced on every apply: a pass that applies loses its
note. Report each one as a Toolpath-side gap or a refused operation, not as an import error.

Generation reports `valid`, `empty` (not a success), `stale`, `invalid`, `no_toolpath`, `suppressed`,
`generating`, `missing` or `timeout` (a rerun polls, never relaunches) per operation, with Fusion's
warning text: a warning is not an error (an adaptive's "Top height is below the stock ...",
because the kernel's heights assume the faced stock). Report every warning. An empty adaptive or
pocket rough in a setup that continues stock is reported as most likely cleared by an earlier
setup: confirm it with `check_motion.py` and say so. The first setup's empty rough stays a failure.
`verify_job.py` is read-only: owned operations, edits since apply, path states, unfinished edits,
copies and kit notes. It checks the kit's records, not the motion: for gouges, uncut surface and how far Fusion's motion strays from
the plan's, use the `toolpath-cam-verify` skill (`check_motion.py`) once the paths are generated.

An adaptive or pocket rough in a setup after the first that comes back `empty` is most likely stock
an earlier setup already cleared (Fusion's continued stock): the result says "empty on continued
stock", with Toolpath's own cutting length for it, and it is not counted as a failure. Check it with
`check_motion.py` (no uncut region named for it confirms it); a long Toolpath cut means the two stock
models disagree. Do not report it as a translation failure. An empty rough in the first setup (box
stock) stays a failure.

### Fix what Fusion flags, one round

After generating, `apply_setup.py` takes every operation that came back empty or warned and writes
the known fix for its message (`job.fix_flagged(report, preview)`; `--no-fix` skips it). Each fix is
a preview override applied through the edit path, then the operation generates once more; where the
message stays, the values it had are written back and it is reported `reverted`. An edit is per
pass: its other operations take the fix too and are listed `also_changed`.

| Fusion says | Fix |
| --- | --- |
| "A contour was not machined because the given lead parameters would cause a collision", or a 2D contour with no toolpath | `entry_distance` 0 mm, `entry_radius` 0.1 mm, `entry_verticalRadius` 0 mm, `exit_sameAsEntry` true |
| Lead-out dropped | `exit_sameAsEntry` false, `doLeadOut` false |
| "Boundary Overlap is not allowed to use with shaft/holder" (scallop) | `boundaryOverlap` 0 mm (the translation sets it already) |
| "Some contours were not machined" | No known fix: smaller leads and no leads both leave it empty. Reported. |
| "Top height is below the stock in the cutting area" | No known fix: the pass starts below the stock top (the kernel's heights assume the faced stock). Reported; check its path is not empty. |

- Never on an undercut: its run-on takes the disc clear of the groove.
- A fix edits every operation of its pass. Report every change with its old and new value, and say
  the changed operations are not simulated: short leads put the tool almost on the contour; a
  scallop with no overlap can stop short at its boundary.
- A message not in the table: read that operation's parameters with a read-only
  `toolpath-fusion-python` call and try one change at most, through `preview.edit` and apply. If it
  works, say what it was so it can be added to `camkit.workspace.fixes`.

## 8. Save the document

Apply does not save. Tell the user to save the design in Fusion. If they ask you to, save it with
`job.fusion.call("doc_save", {"description": "..."}, document=job.document)` (a new version).
If Fusion closed without saving, the next apply reports `owned_operation_missing` (or
`owned_setup_missing`) and `verify_job.py` lists them as `missing`. Once the user confirms,
`recover_uncertain_write.py --release-missing` (`job.release_missing()`) releases only records whose
object is verifiably gone; the next apply recreates each exactly once. Nothing in Fusion is deleted.

## 9. Recovery recipes

- `recover_moved_occurrence.py`: re-captures, shows which kit edits and shop inputs the move made
  stale, measures an existing setup (`--measure-op`) and re-previews (`--setup`).
- `recover_changed_library.py --library-id ID`: diffs each plan tool's identity against the uploaded
  snapshot. Using a new library needs a new plan and toolpaths (metered).
- `recover_uncertain_write.py`: lists unresolved edits and their candidates (no writes); then
  `--adopt MUTATION_ID NATIVE_ID` (the next apply stamps and verifies it) or `--release MUTATION_ID`
  only after the user confirms. In a script: `job.reconcile(result, pass_key, adopt=id)`. An adopted
  setup is checked against the preview (WCS, stock, model) before it is stamped and its helper
  geometry made; if it differs it stays `indeterminate: adopted_differs` with the delta: the user
  corrects it in Fusion and applies again, or renames or deletes it, then `--release`.

## 10. Report honestly

- Coverage: every pass of every setup, in plan order, as applied, already applied, blocked or
  unsupported (code), untested and not allowed, or not requested, with its path state and warnings.
- A valid path shows only that Fusion generated a toolpath: no simulation, collision or fixture
  check, or programmer review. An empty path is not a success. "setup has no machine selected, not
  ready to post" means exactly that.
- Operations carrying another workspace's markers (a copied design) are the user's, not this job's.
- Say which values were overrides or fixes (old and new), which kinds were untested, and that the
  document needs saving.
- Fusion computed its own toolpaths from the plan's parameters: they resemble Toolpath's, not
  identical, and Fusion's machining time differs. Quote Toolpath's time.
- Nothing was simulated or posted for a machine and no fixture is modelled. Never call the document
  ready to run: it is a programmed draft for a programmer to review. For a gouge and coverage check of
  what Fusion generated, use the `toolpath-cam-verify` skill.

## Hazards that cost a part or a Fusion session

- Never build tool JSON by hand: a tool with no feeds-and-speeds preset crashed Fusion's parser
  twice. Apply uses the shop library's own entries.
- Match tools and operations by identifier or exact text: a description with punctuation stripped
  turned "1.5mm" into "15mm" and put a 15 mm drill on a 1.5 mm hole.
- Never infer which side of a contour to cut from toolpath points: the export winds walls with the
  metal on the left and the translation keeps it. A script that guessed cut through the part.
- Floor curves are an outer travel limit and keep-out islands, not the floor's outline: as a pocket
  outline they gave empty operations or passes ten times too long.
