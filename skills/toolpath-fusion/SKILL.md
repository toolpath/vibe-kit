---
name: toolpath-fusion
description: Load a Toolpath machining plan into Autodesk Fusion as real setups, tools and operations, through Fusion's built-in MCP server, and report what Fusion made of it. Use this whenever someone wants a Toolpath plan in Fusion, wants a part "programmed in Fusion", asks to open, import or load a plan or CAM export into Fusion, or wants to see, generate, post or check Toolpath operations in a Fusion document. Use it for any scripting of Fusion's Manufacture workspace on a Toolpath plan, and read it before running any script in Fusion.
---

# Loading a Toolpath plan into Fusion

Fusion's MCP server has no CAM tools. Its one way to act is to run a Python script inside Fusion.
A careless script takes Fusion down along with any unsaved work, so this skill has one rule above
the others: **do not write Fusion CAM code. Call the kit's loader**, which wraps a maintained,
tested importer. Fixing what Fusion flags is a kit command too (see "After generating").

The kit root is `${CLAUDE_PLUGIN_ROOT}` when the kit is installed as a plugin; if that text shows
here unexpanded, you are in a plain clone and the kit root is two folders above this file (the
folder holding `loader.py`). Fusion needs it as an absolute path. A plan is a run folder made by
the `toolpath-plan` skill: `<out>/<part>/run-N/`, holding `cam-export.zip`.

## Before the first call

1. Fusion is open, with its MCP server enabled (Preferences > General > API) and registered with
   your harness at `http://127.0.0.1:27182/mcp`. Setup details and troubleshooting are in
   `references/fusion-mcp.md`.
2. No dialog is open in Fusion. A modal dialog blocks every call; a command dialog (an operation
   being edited) blocks any script that changes the document.
3. The person knows the open document will get Toolpath's setups (or that a new document will be
   created where it cannot), and that documents are not saved for them.

## The four steps

Every step is one MCP `fusion_mcp_execute` call with `featureType: "script"`. Use this script and
change only the last lines. `KIT` and `RUN` are absolute paths.

```python
import importlib.util

KIT = '/abs/path/to/vibe-kit'
RUN = '/abs/path/to/out/<part>/run-N'

def run(_context: str):
    spec = importlib.util.spec_from_file_location('loader', KIT + '/loader.py')
    loader = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loader)
    r = loader.load(RUN + '/cam-export.zip', '<part> run-N', RUN + '/fusion/import.json')
    print(r['document'], r.get('reused'), r['seconds'])
```

| Step | Last lines | What it does |
| --- | --- | --- |
| 1 | `loader.load(zip, name, RUN + '/fusion/import.json')` | The part's stock, setups, tools and operations, in the open document where it can (below), else in a new one. Seconds, not minutes. |
| 2 | `loader.start_generation()` | Starts toolpath generation and returns at once. |
| 3 | `loader.status(RUN + '/fusion/status.json')` | Reads every operation's state once. |
| 4 | `loader.post_motion(RUN + '/fusion/nc', RUN + '/fusion/post.json')` | Posts each operation's motion to a file, for the `toolpath-verify` skill. |

Each step writes its result to the file given, so nothing is lost if the call times out on your
side while Fusion keeps working. Read the file; do not rerun the step to see what happened.

Steps 1 and 2 can share a call. Then wait before step 3: generation takes from seconds to several
minutes. Wait with a timer outside Fusion and call `status` once; if operations are still
generating, wait and call once more. Step 4 only after nothing is generating.


## Which document it loads into

`loader.load` works in the document the person has open when that document holds exactly one part
(one solid body, or one component) and the part stands where the planned STEP has it, which is the
case when the STEP was exported from that document. Each later load replaces the setups earlier
loads made and leaves the person's own setups as they are. The result's `reused` is true.

Otherwise (no design open, several bodies, a different part) it opens a new document under the
name given. `loader.import_new` always opens a new document; use it when the person asks to keep
runs side by side.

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

## Rules that keep Fusion alive

These come from crashes and hangs, each of which cost a restart. The reasons are in
`references/fusion-mcp.md`; read it if you are tempted to break one.

- **One call at a time.** Never send a call while another is running or may still be running.
- **Never wait inside a script** for generation, and never poll in a loop. Start, return, check later.
- **Never rebuild in place yourself.** Deleting geometry that operations select crashes Fusion.
  To load a changed plan, call `loader.load` again: it replaces the setups earlier loads made, in
  the one order that is safe, and leaves the person's own setups alone.
- **If calls time out while Fusion is idle, stop.** A dialog is open in Fusion. Ask the person to
  look at the window. Queued calls run when it closes, so sending more makes things worse.
- **Check the active document's name** before any call that changes it. The person may have
  switched documents.
- **Never save, close or delete a document** unless asked. They hold the person's work.
- **Use a read-only script** (`"readOnly": true`) for anything that only inspects.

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

- Do not wait, poll status or edit parameters yourself; the command does all three, and the old
  values of everything it changed are in `run-N/fusion/fixes.json`.
- Report the result in a few lines: how many are clean, what was fixed, what is left and why.
  Say the fixed entries have not been simulated: short leads put the tool almost on the contour.
- For a message it has no fix for, try a change of your own only when the person asks: read that
  operation's parameters with a read-only script, change one thing, and put it back if it does
  not help. If it works, say what it was so it can be added to `tp_import/fixes.py`.

## Colouring the part by feature

To show how Toolpath reads the part, colour each face by the feature type the run machines it as:

```python
    PART = '/abs/path/to/out/<part>'            # holds part.json and mesh.stl
    r = loader.color_features(PART, RUN, RUN + '/fusion/colors.json')
    print(r['legend'], r['uncut_faces'], r['faces_off_the_mesh'])
```

- It needs the part's `mesh.stl`: run `python3 engine/toolpath.py mesh <part>` once if it is missing.
- It works on the open document's one part, standing where the planned STEP has it, as
  `loader.load` does. Faces are matched to regions by position, not by area.
- Give the person the legend (feature type, colour, face count) and say how many faces the run
  leaves uncut; those keep their own appearance. `faces_off_the_mesh` above zero means the part
  in Fusion is not the one that was planned: say so and do not trust the colours.
- `loader.clear_colors()` takes the colours off again. Offer it; the document is not saved.

## What to tell the person

- How many operations were made, how many have clean toolpaths, what you fixed, and what still
  has a warning or no toolpath, grouped by cause.
- That Fusion computed its own toolpaths from the plan's parameters. They resemble Toolpath's; they
  are not identical, and Fusion's machining time will differ. Quote Toolpath's time.
- That nothing has been simulated or posted for a machine, no fixture is modelled, and the document
  is unsaved.
- For a gouge and coverage check of what Fusion generated, run the `toolpath-verify` skill.

Do not describe a loaded document as ready to run. It is a programmed draft for a programmer to
review.

## Requests this skill does not cover yet

Say so plainly when one of these comes up, and offer what is possible instead.

- **Loading into a person's existing setups.** The importer can do this (`populate` with stated
  setups) but the loader does not expose it yet. `loader.load` adds Toolpath's setups beside theirs.
- **Real tool-library tools.** For a plan made with a Fusion tool library, tools are currently
  rebuilt from the plan's dimensions, not taken from the library entry.
- **Reading the selection.** A read-only script can read `app.userInterface.activeSelections` to
  learn which face or operation the person picked. Map a face to its Toolpath region with
  `regions <part> --at X Y Z` (the face's centroid in mm; see the `toolpath-plan` skill).
