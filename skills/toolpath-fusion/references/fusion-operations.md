# Creating and changing CAM operations in Fusion

`<kit>` in a command is the kit root's absolute path (see the skill).

For a script that adds, edits or removes operations the person asked for. Loading a Toolpath plan
is not this: that goes through the loader (see the skill). Every name below was seen working in the
importer (`tp_import/fusion.py`, `tp_import/operations.py`), in a Fusion document it made, or in a
script that ran in a chat session (Fusion 2706, document in mm). Anything else is marked
**unverified**: read it back before relying on it.

## Contents

- Shape of a script that adds operations
- Worked example: 3D Adaptive rough and Flat finish with one tool
- Strategy identifiers
- Bottoms at different heights
- Parameters that matter (adaptive, flat, both)
- Finding what is not listed
- Changing, moving, suppressing and deleting operations
- Checking the work

## Shape of a script that adds operations

1. Get CAM and the setup by its exact name. The new operation is appended at the end of that
   setup (`setup.operations.add`).
2. Take the tool from an operation that already uses it: `ref.tool`. Find it by
   `op.parameters.itemByName('tool_number').expression == '2'`, or by
   `json.loads(op.tool.toJson())['post-process']['number']`, or `op.tool.description`. Never write
   tool JSON by hand (`fusion-mcp.md`: an empty preset list crashed Fusion).
3. `i = setup.operations.createInput('<strategy>')`, `i.tool = ref.tool`, `i.displayName = '...'`.
4. Set parameters on the input by name, as expression strings: `i.parameters.itemByName(n).expression = e`.
5. `op = setup.operations.add(i)`; then selections and anything to set after them.
6. Feeds and speeds: `i.tool = ref.tool` leaves `tool_spindleSpeed`, `tool_feedCutting` and
   `tool_rampAngle` at 0 (seen: the operation then has no toolpath and its error reads
   "No-Engagement Feedrate must be positive and non-zero!" and "Ramping Angle (deg) must be positive
   and non-zero!"). Copy them from an operation using the same tool, of the same strategy where
   there is one (feeds differ by strategy: on one tool, adaptive 2217.85, flat 1666.87, 2D contour
   1214.44 mm/min). The importer instead gives the input a preset: `i.toolPreset = p` with
   `p = i.tool.presets.add()` and these parameters set on it (`fusion.preset`); whether a tool read
   from an operation still carries a preset is **unverified**.
7. Start generation and return (below). Never wait in the script.

What a script creates carries no mark of the kit's, so a later load of a plan treats it as the
person's and leaves it beside the new plan. `python3 <kit>/fusion_run.py mark --setup NAME` or
`--operation SETUP OP` marks setups and operations, and the next load replaces them; a marked
setup goes whole, with every operation in it (`mark` lists those without the mark as
`goesWith`). `mark --unmark` takes an agent's mark off again.

Expressions: lengths with their unit (`'0.1 mm'`); booleans `'true'`/`'false'`; choices quoted
inside the string (`"'from stock top'"`); formulas over other parameters (`'tool_diameter * 0.4'`;
Fusion separates function arguments with `;`: `'Math.min(tool_fluteLength * 0.75; tool_diameter * 2.5)'`).
A length without a unit is read in the document's units (**unverified**); always give one.
`p.value.value` is the evaluated value, in cm for lengths (the importer divides by 0.1).

## Worked example: 3D Adaptive rough and Flat finish with one tool

What finally worked in the session, written to add to the existing setup. Run it as one script;
then delete the operations they replace (see Deleting) and check (see Checking).

```python
import adsk.core, adsk.cam

SETUP = '1 +Z'        # the setup the operations belong to, by exact name
TOOL_NUMBER = '2'     # the tool's number as operations show it (tool_number)
FEEDS = ('tool_spindleSpeed', 'tool_feedCutting', 'tool_feedPlunge', 'tool_rampAngle')

def run(_context):
    app = adsk.core.Application.get()
    cam = adsk.cam.CAM.cast(app.activeDocument.products.itemByProductType('CAMProductType'))
    setup = next(s for s in cam.setups if s.name == SETUP)
    using = [o for o in setup.allOperations
             if o.parameters.itemByName('tool_number').expression == TOOL_NUMBER]

    def ref(strategy):  # same tool, same strategy where there is one, for its feeds
        return next((o for o in using if o.strategy == strategy), using[0])

    made = adsk.core.ObjectCollection.create()

    # 3D Adaptive Clearing over the whole setup stock
    i = setup.operations.createInput('adaptive')
    i.tool = ref('adaptive').tool
    i.displayName = 'T2 | Whole-rail Adaptive'
    for n, e in [
        ('defineStockBy', "'setupStockSilhouette'"),  # UI "Stock bounding box"; the input's default is 'rest'
        ('useStockToLeave', 'true'),                  # without it the two below do nothing
        ('stockToLeave', '0 mm'),                     # radial
        ('verticalStockToLeave', '0.1 mm'),           # axial, left on the flats for the finish
    ]:
        i.parameters.itemByName(n).expression = e
    op = setup.operations.add(i)
    for n in FEEDS:
        op.parameters.itemByName(n).expression = ref('adaptive').parameters.itemByName(n).expression
    made.add(op)

    # 3D Flat finishing every flat area, leaving nothing
    i = setup.operations.createInput('flat')
    i.tool = ref('flat').tool
    i.displayName = 'T2 | Flat finish'
    i.parameters.itemByName('useStockToLeave').expression = 'false'  # stockToLeave (0.1mm default) ignored
    op = setup.operations.add(i)
    for n in FEEDS:
        op.parameters.itemByName(n).expression = ref('flat').parameters.itemByName(n).expression
    made.add(op)

    cam.generateToolpath(made)   # starts generating and returns
    print([o.name for o in made])
```

Heights it got from Fusion's defaults, read back from the document (stock top z 19.05, part
bottom z 0, grip stock down to z −6.35): adaptive `topHeight_mode` `'from stock top'` with
`topHeight_offset` `verticalStockToLeave` (19.15), `bottomHeight_mode` `'from surface bottom'` with
offset `verticalStockToLeave` (0.1, above the grip stock); flat top `'from stock top'` + `0mm`,
bottom `'from surface bottom'` + `0mm`. No machining boundary (`boundaryMode` `'none'`). The
shaft and holder check was off (`useShaftAndHolder` `false`); the importer turns it on wherever
the plan states a collision check (see the table).

## Strategy identifiers

| Identifier | Fusion UI name | Used for (by the importer unless noted) |
| --- | --- | --- |
| `face` | Face | Facing the stock top; `stockContours` bounds it |
| `adaptive` | Adaptive Clearing (3D) | Roughing, constant engagement; whole-part rough in the session |
| `pocket_clearing` | Pocket Clearing (3D) | Offset roughing |
| `flat` | Flat (3D) | Flat floors; every flat area when unbounded |
| `contour2d` | 2D Contour | Walls, hole walls, annular floors, chamfers, helix roughing of holes |
| `slot` | Slot (2D) | Slots down their center line |
| `scallop` | Scallop (3D) | Surface finishing |
| `geodesic` | Geodesic | Surface finishing |
| `spiral` | Spiral (3D) | Spiral finishing about centers |
| `drill` | Drill | Drill and tap cycles |
| `thread` | Thread | Thread milling |
| `manual` | Manual NC | The importer's notes (`manualType` `'comment'`) |

UI names other than "Adaptive Clearing" and "Flat" are **unverified** readings of the identifiers.
`setup.operations.compatibleStrategies` exists (seen in `dir`); its use is **unverified**.

## Bottoms at different heights

In a 2D Contour, **Selected contour(s)** (`bottomHeight_mode` = `'from contour'`)
uses each chain's Z. **Selection** (`'from point'`) uses one reference for the whole
operation. For a drill with sketch points at the intended stops, **Hole bottom**
(`'from hole bottom'`) follows each point. Set the mode and offset after applying the selection. Check the motion at each selection.
The operation's minimum Z alone cannot distinguish correct depths from every cut
going to the deepest bottom. Thread milling uses a shared lower-rim offset only
when all selected cylinders agree, with `useHelicalLeads = false` to stay at the
programmed ends. A stepped per-wall contour uses zero finishing stepdowns so
Fusion divides each depth independently.

## Parameters that matter

Defaults are those the session's `createInput` gave. "Imp." is what the importer sets.

Both adaptive and flat:

| Name | Example | Meaning and gotchas |
| --- | --- | --- |
| `useStockToLeave` | `'true'` | Enables the two below. Flat's default is `false`: stock values are ignored until it is true. |
| `stockToLeave` | `'0 mm'` | Radial stock to leave. Flat default `0.1mm`, adaptive `0.5mm`. |
| `verticalStockToLeave` | `'0.1 mm'` | Axial. Default expression `stockToLeave`: set it, or it follows the radial value. |
| `topHeight_mode`, `bottomHeight_mode` | `"'from stock top'"` | Modes seen: `'from stock top'`, `'from stock bottom'`, `'from surface top'`, `'from surface bottom'`, `'from point'` (needs `<height>_ref` selected), `'from wcs'`, `'from contour'` or `'from hole bottom'` for selected bottoms. Defaults: top from stock top, bottom from surface bottom. |
| `topHeight_offset`, `bottomHeight_offset` | `'0 mm'` | Offset from the mode's reference. Adaptive's defaults are `verticalStockToLeave`. |
| `topHeight_value`, `bottomHeight_value` | (read) | The resulting WCS z in mm as expression; read them back to check heights. Same pattern for `clearanceHeight_*`, `retractHeight_*`, `feedHeight_*`. |
| `boundaryMode` | `"'none'"` | `'none'`, `'selection'` (curves in `machiningBoundarySel`), `'silhouette'`. |
| `boundaryContainment` | `"'inside'"` | `'inside'`, `'outside'`, `'center'`: where the tool stays relative to the boundary. |
| `boundaryOffset` | `'0 mm'` | Extra offset; negative moves inward. |
| `machiningBoundarySel` | selection | Set through `p.value.getCurveSelections()`, `createNewChainSelection()` (or `createNewFaceContourSelection()`), `inputGeometry = [...]`, `p.value.applyCurveSelections(c)` (`fusion.select`). Set `boundaryMode` etc. after the selection: the importer does, as a selection resets some of them. |
| `useShaftAndHolder`, `shaftAndHolderMode` | `'true'`, `"'non trimmed'"` | Default off. Imp. turns it on wherever the plan states a collision check for the pass (with `useShaft`, `shaftClearance`, `useHolder`, `holderClearance`), on any strategy that has it: `'trimmed'` where the plan leaves a colliding move out, `'non trimmed'` where it lifts the tool clear. That `'trimmed'` cuts the toolpath where it would collide and `'non trimmed'` lifts is the importer's reading (it cleared the holder out of one part's adaptive and scallop); Fusion documents neither: **unverified**. Check `getChoices()` first; not every strategy offers both. |
| `tolerance` | `'0.1mm'` | Adaptive default 0.1mm, flat 0.01mm. |
| `rampAngle` | `'tool_rampAngle'` | Follows the tool's `tool_rampAngle`; 0 there gives the ramping-angle error. |

Adaptive (`adaptive`):

| Name | Example | Meaning and gotchas |
| --- | --- | --- |
| `defineStockBy` | `"'setupStockSilhouette'"` | Choices (title: value): Silhouette `'modelExtent'`, Stock bounding box `'setupStockSilhouette'`, Selection `'stockContours'`, Remaining stock `'rest'` (the default, rest machining from previous operations). |
| `useRestMachining` | `"defineStockBy == 'rest'"` | Derived on adaptive: change `defineStockBy`, not this. On flat it is a plain `'false'`. `restMaterialSource` `'previousOperations'`. |
| `optimalLoad` | `'tool_diameter * 0.4'` | Engagement (stepover). Imp. gives mm. `loadDeviation` caps how far over. |
| `maximumStepdown` | `'Math.min(tool_fluteLength * 0.75; tool_diameter * 2.5)'` | Largest step down. |
| `fineStepdown`, `minimumStepdown` | `'Math.min(tool_diameter * 0.5; maximumStepdown * 0.1)'` | Intermediate slices on slopes and flats. |
| `flatAreaMachining` | `'true'` | Cuts flat areas between levels; with axial stock it leaves that much on them. |
| `ignoreStockLessThan` | `'0.3 mm'` | Imp. note: Fusion refuses half the cut height or more. |
| `leadRadius`, `verticalLeadRadius` | `'tool_diameter * 0.1'` | Imp. sets 0. |
| `rampType`, `helicalRampDiameter`, `minimumRampDiameter`, `rampClearanceHeight` | `"'helix'"` | Imp. note: the default minimum ramp diameter (half the tool) leaves pockets uncut that a smaller helix enters. |
| `retractionPolicy` | `"'full'"` | Imp. sets `'full'`. |

Flat (`flat`):

| Name | Example | Meaning and gotchas |
| --- | --- | --- |
| `stepover` | `'Math.max((tool_diameter - 2 * tool_cornerRadius) * 0.7; tool_diameter * 0.05)'` | Across each flat. |
| `minimumSilhouetteArea` | `'0'` | Imp. sets 0 so every flat, however small, is cut; the default skips small ones. Also `removeSmallSegments` `false`. |
| `automaticStepdowns`, `maximumStepdown` | `'true'`, `'1.0mm'` | Steps down onto a flat. |
| `boundaryContainment` | `"'outside'"` | Imp. bounds each flat pass by its outlines, `'outside'`, so the tool reaches their edge; on a face's own contours `'inside'` leaves a rim a radius wide. Default `'inside'`. |

Pocket clearing (`pocket_clearing`, imp.): `maximumStepover`, `maximumStepdown`, `spiralCircularPockets`,
`restMaterialShadow`, `smoothingDeviation`. Face (`face`, imp.): `stepover`, `passAngle` (`'90.0 deg'`),
`passExtension`, `stockOffset`, `useStockContours` + `stockContours`. 2D contour (`contour2d`, imp.):
`contours` selection, `compensation` `"'left'"`, `numberOfFinishingStepovers`, `doMultipleDepths`,
`useEvenStepdowns`, `maximumStepdown`, `finishingStepdown`.

## Finding what is not listed

Read-only scripts (`readOnly: true`); none of these changes the document.

```python
# Every parameter of an operation that already exists (name and expression; p.error where invalid)
op = next(o for o in setup.allOperations if o.strategy == 'adaptive')
print([(p.name, p.expression) for p in op.parameters])
print([(p.name, p.error) for p in op.parameters if p.error])

# A strategy's parameters and defaults, from an input that is never added (worked read-only)
i = setup.operations.createInput('flat')
print([(p.name, p.expression) for p in i.parameters if 'leave' in p.name.lower()])

# A choice parameter's allowed values: (ok, titles, values)
i = setup.operations.createInput('adaptive')
print(i.parameters.itemByName('defineStockBy').value.getChoices())
```

A parameter's `title` (its UI label) is **unverified**; filter by name. A name that is not there
returns `None` from `itemByName` (the importer checks this before setting optional parameters).

## Changing, moving, suppressing and deleting operations

- A parameter: `op.parameters.itemByName(n).expression = e`. Its old `toolpath` goes stale
  (`isToolpathValid` false) until regenerated; `op.error` keeps the old text until then.
- The tool: `op.tool = tool` (the importer, on an unprotected operation). Then read the
  `tool_*` feed parameters back and copy them as above if they are 0 (**unverified** whether they
  come with the tool).
- A protected operation (imported as CLD) takes edits only with `op.isProtected = False`; set it
  back after.
- Rename: `i.displayName` before adding, or `op.name = '...'` after; `setup.name = '...'` for a setup.
- Order: `op.moveAfter(other)` and `op.moveBefore(other)`. Toolpath's API cannot set which
  operation runs last, so an order the person wants (a part-off last, say) is set here, after the
  load; a later load of the plan puts the kit's setups back in the plan's order.
- Suppress: `op.isSuppressed = True` (Fusion discards its toolpath).
- Delete: `op.deleteMe()`. Deleting an operation is safe.
- A reload removes what you added to a setup the kit made: loading the plan again deletes the
  setups earlier loads made, whole, with any operation you added there (the load's result lists
  them under `removedOwn`). Operations you add to the person's own setups stay through a load into
  them, unless they were marked (`mark`), which a load removes. A setup the kit made, or an agent
  marked, carries the attribute `Toolpath`/`made` (valued `"import"` or `"agent"`).
- Never delete a setup the person made (those `look` reports as `madeBy: "person"`: no
  `setup.attributes.itemByName('Toolpath', 'made')`), a body, or an occurrence named
  `tp-rs geometry: …` or `tp-rs faces: …`: operations still select that geometry and deleting it
  crashes Fusion.
- `setup.duplicate()` copies every operation and the setup's Toolpath `made` attribute, so the
  loader counts the copy as a setup it made (`stated.is_made`) and a later load may replace it. In the session, duplicating a
  187-operation setup and suppressing each copy ran past the 180 s call limit.
- Deleting is quick: ten operations in one call took under a second. The slow part of the session's
  long call was duplicating and suppressing, which this way of working does not do.
- The person may switch documents while you work. A write script should stop if the active
  document is not the one you mean (`assert app.activeDocument.name == '...'`). A read-only
  script can read a document that is open but not active:
  `doc = next(d for d in app.documents if d.name == '...')`, then its CAM product as usual.

## Checking the work

1. Start generation and return: `cam.generateToolpath(collection)` for what you made or changed,
   or `loader.start_generation()` for every operation Fusion generates in the document (not a
   note, not suppressed, not protected).
2. In a later call, read state once:
   `loader.status('<abs run dir>/fusion/status.json')` writes one row per operation: `setup`,
   `name`, `strategy`, `tool`, `operationState`, `isGenerating`, `hasToolpath`, `isToolpathValid`,
   `hasWarning`, `hasError`, `isSuppressed`, `isProtected`, and `warning`/`error` text. While any
   of yours `isGenerating`, read again in a later call. Outside Fusion,
   `python3 <kit>/fusion_run.py wait <abs run dir>` returns once nothing is generating. `fusion_run.py
   check` waits too, but then applies its fixes to every flagged operation in the document, yours
   included.
3. Read back, with a read-only script, each parameter you set and the `tool_*` feeds, the tool
   (`op.tool.description`), and `topHeight_value`/`bottomHeight_value`; compare with the request. For selected bottoms, compare motion at each selection.
4. Done means: each new operation `hasToolpath` and `isToolpathValid`, `hasError` false, and every
   value reads as intended. Fix, regenerate, and read again until it does.
5. What is marked (`fusion_run.py mark`, above) is replaced by the next load; what is not stays
   beside the new plan as the person's. `look` lists marked setups as `madeBy: "agent"`.

Messages seen and what fixed them:

| Message | Cause | Fix that worked |
| --- | --- | --- |
| "No-Engagement Feedrate must be positive and non-zero!", "Ramping Angle (deg) must be positive and non-zero!" | Feeds 0 after `i.tool = ref.tool` | Copy `tool_spindleSpeed`, `tool_feedCutting`, `tool_feedPlunge`, `tool_rampAngle` from an operation with the tool, regenerate |
| "Top height is below the stock in the cutting area. First stepdown might exceed Maximum Roughing Stepdown." | Adaptive/pocket roughing whose top is below the stock top | None seen; `topHeight_mode` `'from stock top'` is **unverified** as a fix |
| "A contour was not machined because the given lead parameters would cause a collision" | 2D contour leads | `tp_import/fixes.py`: `entry_distance` `0 mm`, `entry_radius` `0.1 mm`, `entry_verticalRadius` `0 mm`, `exit_sameAsEntry` `true` |
| "Lead-out is dropped due to linking constraint" | 2D contour lead-out | `exit_sameAsEntry` `false` and `doLeadOut` `false` |
| "Boundary Overlap is not allowed to use with shaft/holder" | Shaft and holder check beside a boundary overlap | `boundaryOverlap` `0 mm` |
| "Fusion did not answer within 180 s" | A long script (duplicating and suppressing 187 operations) | The work finished anyway; nothing was resent |
