---
name: toolpath-fusion-python
description: Do Fusion CAM work that has no Toolpath CAM Kit command, through Fusion's own Python API (adsk) with the kit's guardrails. Use only when the user asks for Fusion CAM work the typed kit tools do not cover - machines, posts and NC programs, simulation, reading tool libraries and holders (choosing the plan's library belongs to toolpath-cam-plan), templates, folders, stock, setups, parameters of existing CAM operations - or when a kit tool says it cannot do something. Not for planning with the Toolpath Engine (toolpath-cam-plan) or applying a Toolpath plan (toolpath-cam-apply).
---

# Toolpath Fusion Python

Toolpath CAM Kit {{CAMKIT_VERSION}}. Run every kit command through the launcher exactly as written:
`{{CAMKIT}}`. Recipes are in this skill's `recipes/` folder; `references/cookbook.md` has the API
patterns and the hazard table. Read a recipe before running it and pass its absolute path.

**Never tell the user something cannot be done in Fusion before you have searched its API and tried
it.** The kit's typed tools come first for what they cover (planning, applying a Toolpath plan and
checking its motion: `toolpath-cam-plan`, `toolpath-cam-apply`, `toolpath-cam-verify`); everything
else goes through `kit_python`.

## 1. Pin the document

1. `{{CAMKIT}} context --json`: use its `document` handle in every run:
   `{{CAMKIT}} run --document '<handle>' <recipe or script> [args]`.
2. A saved design gets a job workspace (`{{CAMKIT}} workspace --document '<handle>' --json`); every
   call through it is recorded. An unsaved design: use `fusion.python(...)` from
   `Fusion.connect()` for reads; ask the user to save before writes, or pass `document=` and say the
   write is unrecorded.

## 2. Run Python in Fusion

```python
from camkit import Workspace

with Workspace.active() as job:
    out = job.fusion_python(CODE, mode="read", args={"setup": "Setup1"}, timeout_s=30)
    print(out.summary())  # ok, error traceback, receipt, preflight warnings
    print(out.result)  # the code's `result`, as JSON
```

- The code runs on Fusion's main thread with the full `adsk` API, in a **fresh namespace** each
  call: `adsk`, `app`, `ui`, `doc`, `design`, `cam` (None without a Manufacture product), `args`
  (your dict) and `kit` (helpers). Nothing survives between calls; put the answer in `result`.
- `mode="read"` (default) must not change the document: a change comes back as
  `read_mode_violation` with the receipt (nothing is undone). `mode="write"` is pinned to the
  job's document (`stale_document` if another tab is active, nothing ran) and refused as
  `command_dialog_open` while the user has a Fusion command dialog open.
- `timeout_s` default 30, max 300. Fusion's UI is frozen for the whole call: keep calls short,
  wait on generation with `kit.wait`/`kit.generate`, and poll across calls.
- Every result has a **receipt**: document modified flag, timeline, setups, operations (with a
  parameter digest), NC programs, folders and machines before and after, and their diff. Read it
  after every write and tell the user what changed.
- Errors come back as `out.error` (type, message, traceback with your code's line numbers):
  `python_error`, `python_timeout`, `python_syntax_error`, `result_not_jsonable`.

## 3. Discovery loop: search, show, write, run, verify

1. `{{CAMKIT}} api search <words>` (classes, members, docstrings of this Fusion build, and the
   `kit` helpers), then `{{CAMKIT}} api show <Class | Class.member | kit.name>`. In a script:
   `from camkit import fusion_api`.
2. Write the code with `kit` helpers where one exists (`{{CAMKIT}} api show kit`).
3. Run it read-only first to see the objects; then the write, once the user agreed to it.
4. Verify from the receipt and a fresh read. A `valid` toolpath is not a checked one.

Preflight runs before anything is sent: syntax, every `adsk.<module>.<Class>` and member against
this build's definition files (with "Did you mean ..."), `kit.<name>`, and the hazard rules. A
`block` finding raises `preflight_blocked` and nothing ran: fix the code. Only if the user accepts
the named risk, pass `preflight="warn"` (send anyway) or `preflight="off"`.

## 4. Hazards: what crashes or misleads Fusion

The full table (rule, registry row, safe way) is in `references/cookbook.md`. The ones that crash
Fusion: deleting geometry a setup selects (`kit.safe_delete`), tool JSON without presets,
`terminateActiveCommand`, pocket recognition selection, `MachineQuery`/`PostConfigurationQuery`
`.execute()` (list by URL), worker threads touching `adsk`. Others: polling `isGenerating`
(`kit.wait`), lengths are cm (`kit.mm`/`kit.cm`, `kit.set_params` refuses bare lengths), enum
values need quotes (`kit.set_params` quotes them), names dedupe to "name (2)"
(`kit.unique_name`), `is` between Fusion objects (`kit.same`), suppressing discards toolpaths,
tools matched by cleaned-up description ("1.5mm" became "15mm"; use `kit.tool(guid)`), text files
read without `encoding="utf-8"`. What happened in each case, and Fusion's known warnings on
operations with their fixes, are in the cookbook too.

Send one call at a time: every call runs on Fusion's main thread. Never save, close or delete a
document unless the user asked.

## 5. When the call is lost

| Code | Meaning and what to do |
| --- | --- |
| `fusion_crashed` | Fusion quit during the call. Tell the user plainly; run `{{CAMKIT}} fusion start`, reopen the document (Fusion may offer a recovered copy), check it, and read `job.python_ledger()` (the call is `indeterminate`) before running anything again. Crash reports: `~/Library/Application Support/Autodesk/CER` (macOS). |
| `fusion_unresponsive` | Fusion runs but the add-in stopped answering: ask the user to look at Fusion. |
| `fusion_blocked` | Two calls in a row timed out: a dialog is probably open. Stop and ask the user to close it. |
| `python_reply_lost` | No reply: the code may have run. Read the state before retrying. |
| `fusion_unavailable` | Fusion is not running: `{{CAMKIT}} fusion start`. |

`job.verify()` also lists indeterminate calls.

## 6. Recipes

| Recipe | Does |
| --- | --- |
| `machines.py` | List library machines (by URL); `--assign URL --setup NAME` sets a setup's machine |
| `post_nc_program.py` | NC program from a setup's operations, posted with a library post into the job's `artifacts/nc/` |
| `tool_library.py` | Document (and Fusion sample) tools: GUID, type, holder, presets, stable identity (`document` is null on a design with no Manufacture data) |
| `setup_folder.py` | Add a folder to a setup; reports that patterns cannot be created by the API |
| `stock_from_body.py` | Stock = model box + offsets, read back in mm |
| `simulation_api.py` | Which simulation/collision APIs exist on this build (none for milling simulation) |
| `generate_and_wait.py` | Generate a setup one operation at a time: valid, empty, warning per operation |
| `apply_template.py` | List library templates; apply one, or copy one setup's operations to another |

`stock_from_body.py`, `post_nc_program.py`, `setup_folder.py`, `generate_and_wait.py`,
`apply_template.py --apply` and `machines.py --assign` write to the document. Ask the user for every
value (offsets, post, program name, setup) and get their go first; the defaults in the recipes are
examples, not choices. Read the setup with a `mode="read"` call before the write.

## 7. Report honestly

Say what ran, in which mode, what the receipt shows changed, every warning, and what Fusion's API
cannot do (verified by search and a try). Never claim a path is safe to run: Fusion's API has no
milling simulation or collision check.
