---
name: toolpath-fusion
description: Load a Toolpath machining plan into Autodesk Fusion as real setups, tools and operations, through whichever script server Fusion has (its built-in MCP server, the Fusion-Essentials add-in, or a CAM Kit server), and report what Fusion made of it. Use this whenever someone wants a Toolpath plan in Fusion, wants a part "programmed in Fusion", asks to open, import or load a plan or CAM export into Fusion, or wants to see, generate, post or check Toolpath operations in a Fusion document. Use it for any scripting of Fusion's Manufacture workspace on a Toolpath plan, and read it before running any script in Fusion.
---

# Loading a Toolpath plan into Fusion

Autodesk's MCP server for Fusion has no CAM tools, so its one way to act is to run a Python script
inside Fusion. The Fusion-Essentials add-in has typed `cam_*` tools; `cam_get` and `cam_get_status`
are fine for reading, but the import still goes through the loader. A careless script takes Fusion
down along with any unsaved work, so this skill has one rule above the others: **a Toolpath plan
goes into Fusion through the kit's loader, never through CAM code of your own.** The loader wraps a
maintained, tested importer. Fixing what Fusion flags on a loaded plan is a kit command too (see
"After generating").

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
- **A later load removes what you added to a setup the kit made.** Loading a plan again deletes the
  setups earlier loads made, with every operation in them, yours included; the load's result
  lists those under `removedOwn`. Say so when you add operations to such a setup. Operations in the
  person's own setups (loaded into with `setups`, below) stay, unless they were marked (`mark`, see
  "A document that already has setups or workholding").
- **Order.** Toolpath's API cannot be told which operation runs last. To run operations in another
  order (a part-off last, say), move them in Fusion with `operation.moveAfter(other)` after the
  load, rather than planning again, and say which ones you moved.
- **Check your own work before replying.** Start generation, read the result, and compare what
  Fusion made with what was asked: each operation has a toolpath and no error, the tool and the
  parameters you set read back as intended, the heights and stock to leave match the request. Fix
  what is wrong, regenerate, and repeat until it is right or you have a specific obstacle to
  report. Do not ask the person to check what you can read yourself. Then say what you made, what
  you corrected on the way, what Fusion still flags, and that it is not simulated.

The kit root is `${CLAUDE_PLUGIN_ROOT}` when the kit is installed as a Claude Code plugin; if that
text shows here unexpanded (Codex, or a plain clone), the kit root is two folders above this file
(the folder holding `loader.py`). Fusion needs it as an absolute path. A plan is a run folder made by
the `toolpath-plan` skill: `<out>/<part>/run-N/`, holding `cam-export.zip`. Run the kit's commands
from the person's project, with the kit's scripts by their absolute paths: `<kit>` below stands for
the kit root's absolute path.

## Before the first call

1. Fusion is open with a server that runs scripts: its own MCP server (Preferences > General > API),
   the Fusion-Essentials add-in with "Allow AI scripts" on, or a CAM Kit server.
   `python3 <kit>/fusion_run.py which` says which one the kit finds, or why it finds none. Setup details
   and troubleshooting are in `references/fusion-mcp.md`.
2. No dialog is open in Fusion. A modal dialog blocks every call; a command dialog (an operation
   being edited) blocks any script that changes the document.
3. The person knows the open document will get Toolpath's setups (or that a new document will be
   created where it cannot), and that documents are not saved for them.

## The four steps

Every step is one script run in Fusion, through whichever script tool the session has:

| Tool in the session | How to run the script |
| --- | --- |
| The kit's `fusion` server (the Claude Code plugin's, and the chat panel's) | `fusion_mcp_execute` with `{featureType: "script", object: {script, readOnly}}`, on any of the three servers |
| Fusion-Essentials registered directly | `sys_execute_script` with `{script, read_only, expect_document}` (`expect_document`: the active document's name, from the last read) |
| No Fusion tool | Save the script to a file and run `python3 <kit>/fusion_run.py script FILE [--read-only]` |

Use this script and change only the last lines. A script defines `def run(_context):`. Through the
kit's `fusion` server or `fusion_run.py`, a type annotation on `run`'s parameter is taken off before
the script is sent; `sys_execute_script` called directly refuses one. `KIT` and `RUN` are absolute
paths.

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
| 2 | `loader.start_generation()` | Starts generating every operation Fusion generates, at once, and returns. `loader.start_generation('<setup name>')` starts that setup's alone and counts them in `started`; a name no setup has is refused with the `setups` there are. |
| 3 | `loader.status(RUN + '/fusion/status.json')` | Reads every operation's state once. |
| 4 | `loader.post_motion(RUN + '/fusion/nc', RUN + '/fusion/post.json')` | Posts each operation's motion to a file, for the `toolpath-verify` skill. |

Step 1 can also be run outside Fusion as `python3 <kit>/fusion_run.py load RUN` (options below). It runs
the same `loader.load`, waits for its result file however long the import takes (900 s by default,
`--timeout`), and prints the summary, the setups and any error; a long import cannot be lost to a
script call's own time limit. While a load runs, `RUN/fusion/progress.json` shows how far it is
(`done` of `total` steps, what it is `on`, when it was `updated`).

Each step writes its result to the file given, so nothing is lost if the call times out on your
side while Fusion keeps working. Read the file; do not rerun the step to see what happened.

Steps 1 and 2 can share a call. Generation takes from seconds to several minutes. Two ways to
generate, as facts:

- `loader.start_generation()` starts everything at once and returns; `python3 <kit>/fusion_run.py wait
  RUN` then reads `status` at intervals from outside Fusion and returns once nothing is generating.
- `python3 <kit>/fusion_run.py generate RUN` generates one setup at a time, in the document's order, and
  prints a line as each setup finishes. Each setup after the first cuts from the stock the one
  before leaves, so a later setup generated first can be out of date.

Step 4 only after nothing is generating.

## Commands for what the steps do not cover

Run these outside Fusion instead of writing a script. Each prints JSON on stdout (`generate` a line
per setup, then one), and on failure `{"error": ...}` with a non-zero exit. Paths can be relative;
the command makes them absolute.

| Command | What it does |
| --- | --- |
| `python3 <kit>/fusion_run.py load RUN [--name NAME] [--part PATH] [--local-copy [COMPONENT]] [--setups FILE] [--library LIB.json] [--hold SETUPS:DIRECTION ...] [--timeout S]` | Step 1 as one command that waits for the import. `--name` names a new document where one is made (default `<part> run-N`). `--library` is the file the `library` command wrote, so the plan's library tools are made as the library states them. `--hold 1,2,3,4:0,1,0` is a 3+2 hold (below); repeat `--hold` for more than one. |
| `python3 <kit>/fusion_run.py generate RUN [--timeout S]` | Generates one setup at a time, in order, and prints a line per setup as it finishes (`setup`, `operations`, `seconds`, `warnings`, `noToolpath`; `"started": 0` where nothing in it could be started), then a summary. When the time runs out (600 s in all by default) it names the setup still generating, lists `finished` and `notStarted`, and starts no other. |
| `python3 <kit>/fusion_run.py wait RUN [--timeout S]` | Returns once nothing is generating: `{"generating": 0, "seconds": ...}`, or at the timeout (600 s by default) an `error` and what is still generating. |
| `python3 <kit>/fusion_run.py check RUN [--timeout S]` | Waits for generation, applies the known fixes, and reports (see "After generating"). |
| `python3 <kit>/fusion_run.py look [--out FILE]` | One read of the open document: components, bodies, linked designs, setups, stock and fixture candidates, and which part a load would pick. Each setup lists `madeBy` (`"person"`; `"kit"`, made by a load, or `"agent"`, marked with `mark`: the next load replaces both), `kitOperations` and `ownOperations`, `direction` and `frame` (its WCS; `frameNote` where Fusion will not read it, and a `wcsMode` of model orientation may read unflipped), `stock` (`mode`, and the `body` selected for solid stock), `fixtures` (the paths selected, `"?"` for one Fusion will not name, `[]` when off) and `suppressed`; a setup Fusion will not read is listed with its `error`; `camNote` sums up the person's own. Written to `FILE` (default `fusion-look.json` in the current folder) and printed. Use it when the open document is unfamiliar, is an assembly, or has setups. |
| `python3 <kit>/fusion_run.py mark [--unmark] [--setup NAME ...] [--operation SETUP OPERATION ...]` | Marks setups or operations made directly in Fusion as the kit's, so the next load replaces them as it replaces its own. Only what is named is marked; a marked setup is replaced whole, with every operation in it, whoever made them. Names are matched exactly as Fusion shows them; a name that is not exactly one setup, or one operation in its setup, is refused and nothing is marked. Prints `{"marked": {"setups", "operations"}, "document"}`, with `alreadyMarked` for what carried the mark before and `goesWith` (with a `note`): the operations without the mark in each setup marked, which the next load deletes with it. `--unmark` takes an agent's mark off (`{"unmarked": ...}`, `notMarked`); a load's own mark is refused. |
| `python3 <kit>/fusion_run.py export-step OUT.step [--part "Part:1/Body"]` | The part as STEP in world coordinates, for `engine/toolpath.py analyze`, including a body inside an assembly or a linked design. Without `--part` it takes the document's one part, or refuses with the bodies to choose from (`choices`). |
| `python3 <kit>/fusion_run.py library "NAME or cloud://..." --out lib.json` | A Fusion tool library as JSON, ready for `engine/toolpath.py library` (see the `toolpath-plan` skill). |
| `python3 <kit>/fusion_run.py which` | Which Fusion server the kit finds, or why it finds none. |
| `python3 <kit>/fusion_run.py script FILE [--read-only]` | Runs a script file in Fusion and prints the server and the script's output. |

## Which document it loads into

`loader.load` works in the document the person has open when that document holds exactly one part:
one solid body or one component at the root, not counting the importer's helpers (or the kit's
copy of a linked part, below). Each later load replaces the setups earlier loads made (and those
marked with `mark`) and leaves the person's own setups as they are. The result's `reused` is true.

The load takes the part where it stands and does not check that it stands where the planned STEP
had it. That is the case when the STEP was exported from this document; a part moved since then
gets toolpaths in the wrong place.

Otherwise (no design open, no part, or more than one) it opens a new document under the name given
and names it in the result's `newDocument`. `loader.import_new` always opens a new document; use it
when the person asks to keep runs side by side.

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
skill). To load the tilts as one Fusion setup with a tool orientation each, pass `holds` to step 1
(or `--hold 1,2,3,4:0,1,0` to `fusion_run.py load`):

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

## A document that already has setups or workholding

`look` shows each setup's `madeBy` (`"person"`, `"kit"` for one a load made, `"agent"` for one an
agent marked), its `direction`, its `stock` and its `fixtures`. A load never deletes or changes a
setup whose `madeBy` is `"person"` unless that setup is named in `setups`; it only removes from
such setups operations that carry the kit's mark (listed in the result's `cleared`). Setups whose
`madeBy` is `"kit"` or `"agent"` are both replaced by the next load.

There are two ways to bring a plan in. Beside the person's setups is what `load` does by default:
the plan's setups are made next to theirs. Into theirs is `setup` in `setups` (next section): it
needs each plan setup's direction to match the direction of the person's setup it fills. A plan
can be made to match by stating those directions when planning (the `toolpath-plan` skill:
`setupPlan` or `planSpec` directions, `directions --add` for one the part does not list). Which
fits depends on what the person asked and what `look` shows.

**Two statements are required**, because the person cannot know these otherwise:

1. **Workholding.** Toolpath does not know the person's fixtures or vise: it plans with its own
   synthetic vise, a vacuum table or nothing. Whenever the load's result has `workholding`, or
   `look` shows a setup with a non-empty `fixtures` (a `"?"` is a fixture Fusion would not name),
   tell the person that their workholding was not considered by Toolpath and that clearance from
   it is unchecked. Fusion's own collision checking against fixtures applies only where the setup
   has them selected.
2. **Setups a load will replace.** Before a load that will replace setups, say which: those `look`
   reports with `madeBy` `"kit"` or `"agent"`.

**Iterating.** Setups and operations the kit loaded are replaced by the next load. Ones made
directly in Fusion carry no mark, so a load treats them as the person's and leaves them beside
the new plan. `python3 <kit>/fusion_run.py mark --setup NAME` or `--operation SETUP OP` (or
`loader.mark_made(result_path, setups=[...], operations=[[setup, op], ...])`) marks them, and the
next load replaces them. A marked setup is replaced whole, with every operation in it, whoever
made them: `mark` lists those operations under `goesWith`. A marked operation in a setup that
stays is removed from it. A load replaces every marked setup in the document, whatever part it
holds, not only those for the part being loaded. `mark --unmark` takes an agent's mark off again;
a load's own mark cannot be taken off this way.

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
person's own operations there; the result's `cleared` lists anything it removed from the person's
own setups.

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

`fusion_run.py load` prints the result in short; the whole of it is in `RUN/fusion/import.json`
(the printed `result`). What it holds:

| Key | Meaning |
| --- | --- |
| `document`, `reused`, `newDocument` | The document loaded into; `reused` when it was the open one, `newDocument` when one was made. |
| `part`, `localCopy` | The part programmed; the kit's copy of a linked part, where one was made or reused. |
| `summary` | Per plan setup: its Fusion setup (`fusionSetup`), passes, `operations` (those Fusion generates), `notes`, and counts of `failed` and `unmapped` passes. In `import.json`, each pass and the operations made for it. |
| `setups` | Each setup made or filled, with its frame, stock and fixtures; `frameNote` where Fusion reads the plan's own frame otherwise. The printed result gathers these as `frameNotes`. |
| `cleared` | Operations earlier loads made that were removed from the person's own setups. |
| `removedOwn` | Operations the kit did not make (yours or the person's) that went with the setups earlier loads made, deleted with them. |
| `workholding`, `workholdingNote` | `workholding` is present when, after the load, any setup has fixtures selected or any of the person's own setups is there: `consideredByToolpath` (false), `setupsWithFixtures`, `personSetups` and a `note`; it is one of the two required statements (see "A document that already has setups or workholding"). `workholdingNote` says the setups could not be read after the load. |
| `unmarked`, `unmarkedNote` | How many operations Fusion would not take the kit's mark on: a later load cannot tell them from the person's own and leaves them. |
| `libraryTools` | With `--library`, how the plan's tools matched the library, and any numbered otherwise. |
| `error` | What went wrong. A load that stopped part way also has `partial`: what it had made by then. |

In the summary, look for:

- `failed` on a pass. Usually this is Toolpath's own refusal, carried through (for example a
  chamfer whose tool shaft would touch leftover material). The document gets a note operation
  saying so. Report it as a Toolpath-side gap, not an import error.
- `unmapped` on a pass: the importer has no translation for it. Report it.
- A message that a height "stays WCS z": Fusion's stock and Toolpath's disagree for that setup.

`status.json` gives, per operation, whether it has a valid toolpath and any warning text. Group by
message before reporting; a fleet of ten parts produced six distinct messages across 70 operations.
The known ones, and what they mean, are in `references/fusion-mcp.md`. Counts the kit reports
(`operations` here, in `generate`, `wait` and `check`) are of the operations Fusion generates: not
a note, not suppressed, not protected.

Beside these, the kit keeps logs:

| File | What |
| --- | --- |
| `RUN/fusion/progress.json` | A load's progress, replaced as it goes. |
| `RUN/fusion/status-history.jsonl` | One line per status read by `fusion_run.py`: how many operations, generating, with warnings, with no toolpath. |
| `RUN/fusion/transport-errors.jsonl` | Each loader call that failed on the way to Fusion or back, with the server, the error, and whether it went out and was not answered (`unanswered`: it may still be running). |
| `<out>/<part>/timings.jsonl` | Each `engine/toolpath.py` and `fusion_run.py` command with a part or run: its name, start, seconds and whether it succeeded. |

## After generating: fix what Fusion flags

Do this after every load, without being asked. It is one command, run outside Fusion:

```sh
python3 <kit>/fusion_run.py check /abs/path/to/out/<part>/run-N
```

It waits for generation to finish (minutes on a large part), sets the known fix on each operation
Fusion flags, waits for those to regenerate, puts back any fix that did not help, and prints one
line of JSON (or `{"error": ...}` when it cannot):

| Field | Meaning |
| --- | --- |
| `operations`, `clean` | How many operations there are, and how many have a toolpath and nothing flagged. |
| `fixed` | Operations whose fix was kept. |
| `putBack` | Operations whose fix did not help; their settings are as they were. |
| `remaining` | What is still flagged, grouped by Fusion's message. |
| `toolpathRefused` | Notes for passes Toolpath itself refused. Not Fusion's warnings: they need another tool or a new plan. |
| `stillGenerating` | Present only when the wait ran out (`--timeout`, 600 s by default). Run it again. |

The fixes it knows, each found to clear its message on imported plans (`tp_import/fixes.py`):

| Fusion says | Fix |
| --- | --- |
| "A contour was not machined because the given lead parameters would cause a collision" (2D contour) | Lead arc 0.1 mm, no linear lead, no vertical lead arc |
| "Lead-out is dropped due to linking constraint" (2D contour) | Lead-out off, as Fusion already cut it |
| "Boundary Overlap is not allowed to use with shaft/holder" | Boundary overlap 0, shaft and holder check kept |

- `check` applies these to every flagged operation in the document, the ones you made yourself
  included. To only wait for your own operations, use `fusion_run.py wait`.
- On the operations a load made, leave clearing these warnings to `check`: do not wait, poll
  status or edit their parameters for that yourself while it works. The old values of everything
  it changed are in `run-N/fusion/fixes.json`. Parameters the person asks to change, and the
  operations you made yourself, are yours to change.
- Report the result in a few lines: how many are clean, what was fixed, what is left and why.
  Say the fixed entries have not been simulated: short leads put the tool almost on the contour.
- For a message it has no fix for, try a change of your own only when the person asks: read that
  operation's parameters with a read-only script, change one thing, and put it back if it does
  not help. If it works, say what it was so it can be added to `tp_import/fixes.py`.

## What the person has selected

A read-only script can read `app.userInterface.activeSelections` to learn which face or operation
the person picked. Map a face to its Toolpath region with `regions <part> --at X Y Z` (the face's
centroid in mm, part coordinates; see the `toolpath-plan` skill, "This face" requests).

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
