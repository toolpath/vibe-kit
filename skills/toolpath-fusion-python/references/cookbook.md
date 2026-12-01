# Fusion Python cookbook (kit_python)

Patterns measured on Fusion 2706.1.17. Look everything else up with `camkit api search` and
`camkit api show`; the definition files of the running build are the source of truth.

## The call

| Name | What it is |
| --- | --- |
| `adsk` | The API: `adsk.core`, `adsk.fusion`, `adsk.cam` (also `adsk.drawing`, `adsk.sim`) |
| `app`, `ui` | `adsk.core.Application.get()` and its `userInterface` |
| `doc`, `design` | The active document and its design product (None without one) |
| `cam` | The CAM product, or None before Manufacture was opened once (`kit.cam()` opens it) |
| `args` | The JSON object you passed |
| `kit` | Helpers below; `camkit api show kit.<name>` for each |
| `result` | Set it: returned as JSON (`kit.jsonable` rules) |

`print` output (64 KB per stream) comes back as `stdout`/`stderr`. Nothing defined in one call
exists in the next: Autodesk's built-in MCP server shares one namespace across calls and clients;
the kit deliberately does not.

## kit helpers

| Helper | Use |
| --- | --- |
| `kit.mm(cm)`, `kit.cm(mm)` | Lengths: the API is cm; setup WCS reads and feeds are mm and mm/min |
| `kit.set_params(target, {name: value})` | Switches first, enums quoted and checked, text quoted, bare lengths refused, read back |
| `kit.set_heights(target, clearance=..., retract=..., feed=..., top=..., bottom=...)` | All five heights as (mode, offset), order checked |
| `kit.add_operation(setup, strategy, name=, tool=, preset=, params=)` | Entitlement, free name, tool, exact preset, params on the input, generation skipped |
| `kit.generate(ops or setup)`, `kit.wait(future)`, `kit.status(op)` | Generate one at a time; valid, empty, warning, invalid, error, pending |
| `kit.setup(name or id)`, `kit.operations(setup)`, `kit.find_operation("Setup / Op")` | Lookups with near-name suggestions |
| `kit.tool(guid)`, `kit.tool_identity(tool)`, `kit.preset(tool, name)` | Tools by GUID; identity stable across save; exact preset |
| `kit.unique_name(base)`, `kit.same(a, b)`, `kit.strategy_allowed(s)` | Name clashes, identity, licence |
| `kit.safe_delete(entity)` | Refuses geometry a setup or operation selects |
| `kit.face(ref)`, `kit.mark_owned(entity, ...)` | A kit FaceRef with revision check; kit ownership marks |
| `kit.cam()`, `kit.open_document(file_id)` | Ensure Manufacture; open and activate with retry |
| `kit.pump(s)`, `kit.remaining()` | Process events (instead of sleep); time left in the call |

## Patterns

- Collections: iterate (`for s in cam.setups`); don't index a vector-like return. `cam.allOperations`
  includes operations in folders; `kit.operations(setup)` gives typed operations.
- Parameters: `op.parameters.itemByName(name).expression`; write through `kit.set_params`. Floats
  of length type are stored in cm (`kit.mm(value.value)`).
- Libraries: list by URL, never by query (`MachineQuery`/`PostConfigurationQuery.execute()` crashed
  Fusion): `lib.childAssetURLs(lib.urlByLocation(adsk.cam.LibraryLocations.Fusion360LibraryLocation))`,
  then `machineAtURL`, `postConfigurationAtURL`, `templateAtURL` or `toolLibraryAtURL`.
- Machines: `setup.machine = m` refuses a library machine with a simulation model ("not supported",
  also after copying it to the local library); `m.clearSimulationModel()` on the transient copy
  first (`machines.py`).
- NC programs: `cam.ncPrograms.createInput()`, `.operations = [...]`, the `nc_program_*` parameters
  (output folder, filename, `openInEditor` false), `add`, `program.postConfiguration = post`,
  `program.postProcess(adsk.cam.NCProgramPostProcessOptions.create())` (`post_nc_program.py`).
- Templates: `adsk.cam.CAMTemplate.createFromOperations(ops)` (in memory) or a library template,
  `CreateFromCAMTemplateInput.create()`, `setup.createFromCAMTemplate2(input)`.
- Folders: `setup.folders.addFolder(name)`; `CAMFolders.itemByName` raised for a missing name
  (iterate instead). No API creates a pattern or moves an operation into a folder.
- Documents: a call that opens or switches documents ends with a receipt saying
  `document_switched`; `doc` and `design` still name the document the call started on. Never save,
  close or delete a document unless the user asked: it holds their work.
- Files: open text with `encoding="utf-8"`. Fusion's Python read files as ASCII by default, and
  Toolpath exports carry non-ASCII text (a degree sign in a tool name).

## Hazards (static preflight rules)

Generated from `camkit.fusion.preflight.HAZARDS` (a test keeps them equal). Registry rows refer to
the kit's Fusion trap registry; row 46 was measured with `kit_python`.

<!-- hazards:start -->
| Rule | Registry row | Severity | Trap | Safe way |
| --- | --- | --- | --- | --- |
| `delete_selected_geometry` | 1 | warn | deleteMe() on geometry a setup or operation may select crashes Fusion | use kit.safe_delete(entity), which refuses selected geometry |
| `tool_json_without_presets` | 2 | block | createFromJson with tool JSON whose start-values have no presets crashed Fusion's tool parser | copy a real library entry's toJson() verbatim (it has presets) |
| `terminate_active_command` | 3 | block | ui.terminateActiveCommand() followed by a write crashed Fusion | do not terminate commands from code; ask the user to close the dialog |
| `generation_poll` | 4 | block | polling isGenerating in a loop slows generation about ninefold | start generation and use kit.wait(future) or kit.generate(ops) |
| `generate_all` | 5 | warn | generateAllToolpaths on complex parts was reported to crash or stall | use kit.generate(ops), one operation and future at a time |
| `workspace_flip` | 6 | warn | switching Manufacture to Design and back was reported to crash | stay in one workspace per run; kit.cam() opens Manufacture when needed |
| `pocket_recognition` | 7 | block | createNewPocketRecognitionSelection can terminate Fusion | select faces or curves (PocketSelection / ChainSelection) instead |
| `template_file_open` | 8 | warn | opening a multi-reference CAM template file crashed Fusion | apply templates from cam.templateLibrary (CAMTemplate objects) |
| `fatal_read` | 9 | block | reading Design.pmiSettings or DXFSketchExportOptions.units fails natively (uncatchable) | do not read them |
| `adsk_thread` | 10 | block | a worker thread calling adsk is undefined behaviour and can crash | touch adsk only on the main thread: do the work in this call |
| `long_wait` | 12 | warn | long sleeps and unbounded loops block Fusion's main thread | keep calls short; use kit.pump/kit.wait (bounded) and poll across calls |
| `modal_dialog` | 13 | warn | a modal dialog blocks Fusion's main thread until a person answers | return text in result instead of showing a dialog |
| `suppress_discards` | 33 | warn | suppressing an operation discards its toolpath for good | regenerate instead of suppressing and unsuppressing |
| `identity_compare` | 38 | warn | Fusion objects are fresh wrappers on each access, so `is` is False for one entity | compare with == or kit.same(a, b) |
| `sketch_with_operations` | 41 | warn | CAM re-evaluates on every design change: sketches drawn while operations exist are up to 37x slower | draw every sketch before creating operations |
| `unsupported_api` | D | warn | Autodesk marks this member unsupported or preview: it may vanish | prefer a supported member; expect it to change |
| `library_query_crash` | 46 | block | MachineQuery.execute() and PostConfigurationQuery.execute() crashed Fusion 2706.1.17 (twice, in getMachinesFromQuery/getPostsFromQuery) | list the library by URL: lib.childAssetURLs(lib.urlByLocation(loc)), then lib.machineAtURL(url) or lib.postConfigurationAtURL(url) |
| `read_mode_write` | mode | warn | mode='read' code that changes the document is reported as read_mode_violation after it ran (nothing is rolled back) | use mode='write' with document=... for changes |
<!-- hazards:end -->

Also checked statically: syntax, unknown `adsk` modules, classes and members (block), members that
no API class has on an untyped Fusion object (warn), setting a read-only property (block), unknown
`kit` helpers (block).

## Runtime guards

| Guard | What happens |
| --- | --- |
| Deadline | `timeout_s` stops the code between lines (`python_timeout`); one blocking Fusion call cannot be interrupted |
| Command dialog | A write is refused as `command_dialog_open` while a command dialog is open |
| Document guard | A call pinned to a document is refused as `stale_document` after a tab switch |
| Read mode | Any change in the receipt makes a read call `read_mode_violation` (nothing is undone) |
| Two timeouts | `fusion_blocked`: a dialog probably holds Fusion's main thread; ask the user |
| Crash | `fusion_crashed`; the ledger row stays `indeterminate`; `camkit fusion start` |

## What happened (the evidence behind the rules)

Seen with Fusion's built-in MCP server and vibe-kit's importer (Fusion 2706.1.14, macOS,
2026-11-30). Each cost a restart or a wrong part.

- **Tool JSON without presets.** `ToolLibrary.createFromJson` with an empty
  `start-values.presets` list crashed inside Fusion's tool parser, twice
  (`tool_json_without_presets`).
- **Deleting selected geometry, then re-selecting.** A rebuild deleted helper sketches, recreated
  them and selected them on new operations; Fusion crashed in the chain selection. The safe order
  removes the setups and operations first and only then their helper geometry
  (`delete_selected_geometry`, `kit.safe_delete`).
- **Waiting inside a call.** A script that waited for generation outlived the client's timeout,
  kept running, and the next call arrived on top of it. Polling `isGenerating` in a loop slowed
  generation several times over (`generation_poll`, `long_wait`). Start generation, wait with a
  bound (`kit.wait`, `kit.generate`), and poll across calls. Send one call at a time.
- **A modal dialog.** Document recovery, an add-in update or a sign-in prompt blocked Fusion's main
  thread. Calls timed out with Fusion idle, queued, and all ran once the dialog was dismissed. Code
  cannot see this; `fusion_blocked` stops after two timeouts, and more calls make it worse.
- **A command dialog.** While the user edited an operation, a write was refused with "Cannot
  perform 'script' while a command dialog is open" (`command_dialog_open`).
- **The wrong document.** Code acts on the active document, and the user may switch tabs. Writes
  are pinned to the job's document (`stale_document`).
- **Matching by name.** A tool matched by description with punctuation stripped turned "1.5mm"
  into "15mm" and put a 15 mm drill on a 1.5 mm hole. Match by GUID (`kit.tool`) or exact text.
- **Inferring the side of a contour.** The CAM export winds walls with the metal on the left. A
  script that guessed the side from toolpath points got multi-wall operations wrong and cut
  through the part. Applying a plan is the apply layer's job; do not redo it here.
- **Floor curves as an outline.** A pass's floor curves are an outer travel limit and keep-out
  islands, not the floor's outline. Used as a pocket outline they gave empty operations or passes
  ten times too long.

After a crash, tell the user plainly that the call caused it and what was unsaved. The crash
report is under `~/Library/Application Support/Autodesk/CER/<id>/<time>/` on macOS;
`crashLog.txt.dmp.zip` holds the stack, and the first frames after the signal handler name the
Fusion function, which usually identifies the API call. Fix the cause before trying again, and add
a new trap to the preflight registry.

## Known Fusion messages on operations

From ten test parts loaded into Fusion 2706.1.14 by vibe-kit's importer (373 operations: 303
clean, 55 with warnings, 15 with no toolpath). An operation with no toolpath leaves material that
Toolpath's plan removes: name it when reporting.

| Message | Seen on | Meaning | Known fix (`kit.set_params`) |
| --- | --- | --- | --- |
| "Boundary Overlap is not allowed to use with shaft/holder" | every scallop finishing pass | Two settings Fusion will not combine | `boundaryOverlap` `"0 mm"`; leave the shaft and holder check on. The pass can then stop short at its boundary. |
| "Top height is below the stock in the cutting area" (sometimes with an empty toolpath) | adaptive and pocket roughing | The pass starts below the stock top with no rest-machining handling | None known; check whether the operation is empty |
| "A contour was not machined because the given lead parameters would cause a collision" (empty) | 2D contours, mostly wall finishing | Fusion's default lead-in does not fit | `entry_distance` `"0 mm"`, `entry_radius` `"0.1 mm"`, `entry_verticalRadius` `"0 mm"`, `exit_sameAsEntry` `True` |
| Ramp clearance height, lead-out dropped, vertical lead-out radius | 2D contours | Milder forms of the same lead and ramp gap | Lead-out dropped: `exit_sameAsEntry` `False`, `doLeadOut` `False` |
| "Some contours were not machined" | 2D contour | Not diagnosed; smaller leads and no leads both left it empty | None known; report it |

One round per operation: write the fix, regenerate that operation (`kit.generate`) and read its
status once. If the message stays, write back the `before` values `kit.set_params` returned and
report the operation as not fixed. For a message not in the table, read the operation's parameters
read-only and try one change at most; say what worked so it can be added here. Report every change
with its old and new value, and that the changed operations have not been simulated.

## What the API does not offer (2706.1.17, searched and tried)

- No milling simulation, stock simulation, collision or gouge check (`simulation_api.py`): only
  machine collision flags and additive FEA.
- No pattern creation, and no moving an operation into a folder.
- No assigning a simulation-ready library machine without dropping its simulation model.
