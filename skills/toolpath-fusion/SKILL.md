---
name: toolpath-fusion
description: Load a Toolpath machining plan into Autodesk Fusion as real setups, tools and operations, through Fusion's MCP server (Autodesk's, or the Fusion-Essentials or Toolpath add-in), and report what Fusion made of it. Use this whenever someone wants a Toolpath plan in Fusion, wants a part "programmed in Fusion", asks to open, import or load a plan or CAM export into Fusion, or wants to see, generate, post or check Toolpath operations in a Fusion document. Use it for any scripting of Fusion's Manufacture workspace on a Toolpath plan, and read it before running any script in Fusion.
---

# Loading a Toolpath plan into Fusion

Autodesk's MCP server for Fusion has no CAM tools, so its one way to act is to run a Python script
inside Fusion. The Fusion-Essentials add-in has typed `cam_*` tools; `cam_get` and `cam_get_status`
are fine for reading, but the import still goes through the loader. A careless script takes Fusion down along with any unsaved work, so this skill has one rule above
the others: **a Toolpath plan goes into Fusion through the kit's loader, never through CAM code of
your own.** The loader wraps a maintained, tested importer. Fixing what Fusion flags is a kit
command too (see "After generating").

That rule is about loading plans. A script can do anything Fusion's API can, so when the person
asks for something Toolpath's planner does not produce (operations or strategies of their own
choosing, such as one 3D Adaptive and one Flat in place of many passes; another tool; changed
parameters; another order), do it in Fusion; do not hand it back as steps. Before writing a script
that creates operations, read `references/fusion-operations.md`.

- **Work in place.** Add the new operations to the setup they belong to and delete the operations
  they replace; do not duplicate setups or leave replaced operations suppressed. The Fusion
  document does not have to keep Toolpath's plan, which can be loaded again from its run folder at
  any time; say so in one line when you delete. Delete operations only, never a setup the person
  made, a body, or the importer's helper occurrences ("tp-rs geometry: ...", "tp-rs faces: ..."):
  deleting geometry that operations still select crashes Fusion.
- **Check your own work before replying.** Start generation, read the result, and compare what
  Fusion made with what was asked: each operation has a toolpath and no error, the tool and the
  parameters you set read back as intended, the heights and stock to leave match the request. Fix
  what is wrong, regenerate, and repeat until it is right or you have a specific obstacle to
  report. Do not ask the person to check what you can read yourself. Then say what you made, what
  you corrected on the way, what Fusion still flags, and that it is not simulated.

The kit root is `${CLAUDE_PLUGIN_ROOT}` when the kit is installed as a Claude Code plugin; if that
text shows here unexpanded (Codex, or a plain clone), the kit root is two folders above this file
(the folder holding `loader.py`). Fusion needs it as an absolute path. A plan is a run folder made by
the `toolpath-plan` skill: `<out>/<part>/run-N/`, holding `cam-export.zip`.

## Before the first call

1. Fusion is open with a server that runs scripts: its own MCP server (Preferences > General > API),
   the Fusion-Essentials add-in with "Allow AI scripts" on, or the Toolpath add-in.
   `python3 fusion_run.py which`, from the kit root, says which one the kit finds. Setup details
   and troubleshooting are in `references/fusion-mcp.md`.
2. No dialog is open in Fusion. A modal dialog blocks every call; a command dialog (an operation
   being edited) blocks any script that changes the document.
3. The person knows the open document will get Toolpath's setups (or that a new document will be
   created where it cannot), and that documents are not saved for them.

## The four steps

Every step is one script run in Fusion, through whichever script tool the session has:

| Server | How to run the script |
| --- | --- |
| Autodesk's | `fusion_mcp_execute` with `{featureType: "script", object: {script, readOnly}}` |
| Fusion-Essentials | `sys_execute_script` with `{script, read_only, expect_document}` (`expect_document`: the active document's name, from the last read) |
| Either, or no Fusion tool in the session | Save the script to a file and run `python3 fusion_run.py script FILE [--read-only]` from the kit root |

Use this script and change only the last lines. Write `def run(_context):` with no type annotation;
Fusion-Essentials refuses one. `KIT` and `RUN` are absolute paths.

```python
import importlib.util

KIT = '/abs/path/to/vibe-kit'
RUN = '/abs/path/to/out/<part>/run-N'

def run(_context):
    spec = importlib.util.spec_from_file_location('loader', KIT + '/loader.py')
    loader = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loader)
    r = loader.load(RUN + '/cam-export.zip', '<part> run-N', RUN + '/fusion/import.json')
    print(r['document'], r.get('reused'), r['seconds'])
```

| Step | Last lines | What it does |
| --- | --- | --- |
| 1 | `loader.load(zip, name, RUN + '/fusion/import.json')` | The part's stock, setups, tools and operations, in the open document where it can (below), else in a new one. Seconds for a small plan, minutes for a large one. |
| 2 | `loader.start_generation()` | Starts toolpath generation and returns at once. |
| 3 | `loader.status(RUN + '/fusion/status.json')` | Reads every operation's state once. |
| 4 | `loader.post_motion(RUN + '/fusion/nc', RUN + '/fusion/post.json')` | Posts each operation's motion to a file, for the `toolpath-verify` skill. |

Step 1 can also be run outside Fusion, from the kit root, as `python3 fusion_run.py load RUN`
(options below). It runs the same `loader.load`, waits for its result file however long the import
takes (900 s by default, `--timeout`), and prints the summary, the setups and any error; a long
import cannot be lost to the server's own time limit. While a load runs, `RUN/fusion/progress.json`
shows how far it is (`done` of `total` steps, what it is `on`, when it was `updated`).

Each step writes its result to the file given, so nothing is lost if the call times out on your
side while Fusion keeps working. Read the file; do not rerun the step to see what happened.

Steps 1 and 2 can share a call. Then wait before step 3: generation takes from seconds to several
minutes. Wait with `python3 fusion_run.py wait RUN`, outside Fusion: it reads `status` at intervals
and returns once nothing is generating. Step 4 only after nothing is generating.


## Commands for what the steps do not cover

Run these from the kit root, outside Fusion, instead of writing a script. Each prints one line of
JSON, with `error` when it fails. Paths can be relative; the command makes them absolute.

| Command | What it does |
| --- | --- |
| `python3 fusion_run.py load RUN [--part PATH] [--local-copy [COMPONENT]] [--setups FILE] [--library LIB.json] [--hold SETUPS:DIRECTION]` | Step 1 as one command that waits for the import. `--library` is the file the `library` command wrote, so the plan's library tools are made as the library states them; `--hold 1,2,3,4:0,1,0` is a 3+2 hold (below). |
| `python3 fusion_run.py generate RUN [--timeout S]` | Generates one setup at a time, in order (each setup cuts from the stock the one before leaves), and prints a line per setup as it finishes (`setup`, `operations`, `seconds`, `warnings`, `noToolpath`; `"started": 0` where nothing in it could be started), then a summary. When the time runs out (600 s in all by default) it names the setup still generating, lists `finished` and `notStarted`, and starts no other. `loader.start_generation()` starts every setup at once. |
| `python3 fusion_run.py wait RUN [--timeout S]` | Returns once nothing is generating, reading `status` at intervals from outside Fusion: `{"generating": 0, "seconds": ...}`, or at the timeout (600 s by default) an `error` and what is still generating. |
| `python3 fusion_run.py look` | One read of the open document: components, bodies, linked designs, setups, stock and fixture candidates. Use it when the open document is unfamiliar or is an assembly. |
| `python3 fusion_run.py export-step part.step [--part "Part:1/Body"]` | The part as STEP in world coordinates, for `engine/toolpath.py analyze`, including a body inside an assembly or a linked design. Without `--part` it takes the document's one part, or lists the bodies to choose from. |
| `python3 fusion_run.py library "NAME or cloud://..." --out lib.json` | A Fusion tool library as JSON, ready for `engine/toolpath.py library` (see the `toolpath-plan` skill). |

## Which document it loads into

`loader.load` works in the document the person has open when that document holds exactly one part
(one solid body, or one component) and the part stands where the planned STEP has it, which is the
case when the STEP was exported from that document. Each later load replaces the setups earlier
loads made and leaves the person's own setups as they are. The result's `reused` is true.

Otherwise (no design open, several bodies, a different part) it opens a new document under the
name given. `loader.import_new` always opens a new document; use it when the person asks to keep
runs side by side.

In an assembly, `part=` (`--part`) names the part by the path `look` prints, such as
`"Part:1/Rail_Bottom"`, and the load programs that body where it stands in the open document; it
never opens a new document then, and a path that names nothing comes back as an `error` with the
`choices`. A part in a linked design is refused unless `local_copy=True` (`--local-copy`) is
passed: the load then copies the body into this design at the same position, in a new component
"Toolpath part" (or in the component given as `--local-copy "Fixtures:1"`), programs the copy, and
names it in the result's `localCopy`; later loads reuse that copy. `setups=` (`--setups`) puts the
plan into named setups with the person's own stock and fixtures (below).

## Loading a 3+2 hold

A plan made for 3+2 has one plan setup per tilt (see `three-plus-two.md` in the `toolpath-plan`
skill). To load the tilts as one Fusion setup with a tool orientation each, pass `holds` to step 1:

```python
    r = loader.load(RUN + '/cam-export.zip', '<part> run-N', RUN + '/fusion/import.json',
                    holds=[{'setups': [1, 2, 3, 4], 'direction': [0, 1, 0]}])
```

`setups` lists the plan setup indices (from 0) in the hold. `direction` is the way the Fusion setup
faces, away from the side the part is held on; ask the person, or state what you assumed. Plan
setups you leave out stay separate. The import summary gains a `fusion_setup` name on each row, and
each tilted operation carries a note; if a note says "not set", Fusion refused part of the tool
orientation and that operation needs checking.

Without `holds`, every plan setup becomes its own Fusion setup, which is correct for toolpaths but
not how a 3+2 job is run. Use holds when the person asked for 3+2 or a single setup.

## Loading into the person's setups, stock and fixtures

When the person names their setups, stock body or fixtures, pass them as `setups=` to step 1, or
as a JSON file to `fusion_run.py load RUN --part ... --setups setups.json`:

```json
[
  {"direction": [0, 0, -1], "name": "Op1", "stock": "Stock+Box:1/Stock:1/Stock", "fixtures": ["Op1:1"]},
  {"direction": [0, 0, 1], "setup": "Op2", "fixtures": ["Op2:1"]}
]
```

| Key | Meaning |
| --- | --- |
| `direction` | Required. Which plan setup this is, by its direction (the plan's setup directions). |
| `name` | The name of the setup the load makes. Required unless `setup` is given. |
| `wcs` | `{origin (mm), x_axis, z_axis}` for a setup the load makes; default the plan's own frame. |
| `setup` | The name of the person's existing setup to fill instead. Its stock and fixtures stay as they are unless `stock` or `fixtures` is given. |
| `stock` | A body path as `look` prints it, selected as the setup's stock, or `"previous"` (not on the plan's first setup: there is no earlier setup to continue from). |
| `fixtures` | Occurrence paths, selected as the setup's fixtures. |

Paths are the ones `look` prints. The whole list is checked before anything changes; every problem
comes back in one `error`. Plan setups without an entry are made beside them, as without
`setups`. It cannot be combined with `holds`. A setup whose coordinate system is set by model
orientation cannot be filled (Fusion misreports it): make that setup by `name` instead. The
result's `setups` lists each setup made or filled with its frame as Fusion reads it, its stock and
fixtures, and what was changed on a person's setup. An `error` naming a setup's frame means Fusion
reads its WCS otherwise than it was set: no operations were made in that setup; report it. Loading
again with the same `setups` replaces what the earlier load put into those setups and leaves the
person's own operations; the result's `cleared` lists anything it removed from the person's own
setups.

## Rules that keep Fusion alive

These come from crashes and hangs, each of which cost a restart. The reasons are in
`references/fusion-mcp.md`; read it if you are tempted to break one.

- **One call at a time.** Never send a call while another is running or may still be running.
- **Never wait inside a script** for generation, and never poll in a loop. Start, return, check later.
- **Never rebuild a loaded plan in place yourself.** Deleting geometry that operations select
  crashes Fusion. To load a changed plan, call `loader.load` again: it replaces the setups earlier loads made, in
  the one order that is safe, and leaves the person's own setups alone.
- **If calls time out while Fusion is idle, stop.** A dialog is open in Fusion. Ask the person to
  look at the window. Queued calls run when it closes, so sending more makes things worse.
- **Check the active document's name** before any call that changes it. The person may have
  switched documents.
- **Never save, close or delete a document** unless asked. They hold the person's work.
- **Use a read-only script** (`readOnly: true`, or `read_only: true` on Fusion-Essentials) for
  anything that only inspects.

## Reading what Fusion made

`import.json` holds the importer's summary: per setup, each pass and the operations made for it.
Look for:

- `failed` on a pass. Usually this is Toolpath's own refusal, carried through (for example a
  chamfer whose tool shaft would touch leftover material). The document gets a note operation
  saying so. Report it as a Toolpath-side gap, not an import error.
- `unmapped` on a pass: the importer has no translation for it. Report it.
- A message that a height "stays WCS z": Fusion's stock and Toolpath's disagree for that setup.

`status.json` gives, per operation, whether it has a valid toolpath and any warning text. Group by
message before reporting; a fleet of ten parts produced six distinct messages across 70 operations.
The known ones, and what they mean, are in `references/fusion-mcp.md`.

## After generating: fix what Fusion flags

Do this after every load, without being asked. It is one command, run outside Fusion:

```sh
python3 fusion_run.py check /abs/path/to/out/<part>/run-N
```

It waits for generation to finish (minutes on a large part), sets the known fix on each operation
Fusion flags, waits for those to regenerate, puts back any fix that did not help, and prints one
line of JSON:

| Field | Meaning |
| --- | --- |
| `operations`, `clean` | How many operations there are, and how many have a toolpath and nothing flagged. |
| `fixed` | Operations whose fix was kept. |
| `putBack` | Operations whose fix did not help; their settings are as imported. |
| `remaining` | What is still flagged, grouped by Fusion's message. |
| `toolpathRefused` | Notes for passes Toolpath itself refused. Not Fusion's warnings: they need another tool or a new plan. |
| `stillGenerating` | Present only when the wait ran out (`--timeout`, 600 s by default). Run it again. |

The fixes it knows, each found to clear its message on imported plans (`tp_import/fixes.py`):

| Fusion says | Fix |
| --- | --- |
| "A contour was not machined because the given lead parameters would cause a collision" (2D contour) | Lead arc 0.1 mm, no linear lead, no vertical lead arc |
| "Lead-out is dropped due to linking constraint" (2D contour) | Lead-out off, as Fusion already cut it |
| "Boundary Overlap is not allowed to use with shaft/holder" | Boundary overlap 0, shaft and holder check kept |

- Do not wait, poll status or edit the loaded operations' parameters to clear warnings yourself;
  the command does all three, and the old values of everything it changed are in
  `run-N/fusion/fixes.json`. Parameters the person asks to change are yours to change.
- Report the result in a few lines: how many are clean, what was fixed, what is left and why.
  Say the fixed entries have not been simulated: short leads put the tool almost on the contour.
- For a message it has no fix for, try a change of your own only when the person asks: read that
  operation's parameters with a read-only script, change one thing, and put it back if it does
  not help. If it works, say what it was so it can be added to `tp_import/fixes.py`.

## What to tell the person

- How many operations were made, how many have clean toolpaths, what you fixed, and what still
  has a warning or no toolpath, grouped by cause.
- That Fusion computed its own toolpaths from the plan's parameters. They resemble Toolpath's; they
  are not identical, and Fusion's machining time will differ. Quote Toolpath's time.
- That nothing has been simulated or posted for a machine, Toolpath's plan models no fixture (any
  fixtures selected in Fusion were not part of planning), and the document is unsaved.
- For a gouge and coverage check of what Fusion generated, run the `toolpath-verify` skill.

Do not describe a loaded document as ready to run. It is a programmed draft for a programmer to
review.

## Requests this skill does not cover yet

Say so plainly when one of these comes up, and offer what is possible instead.

- **Reading the selection.** A read-only script can read `app.userInterface.activeSelections` to
  learn which face or operation the person picked. Map a face to its Toolpath region with
  `regions <part> --at X Y Z` (the face's centroid in mm; see the `toolpath-plan` skill).
