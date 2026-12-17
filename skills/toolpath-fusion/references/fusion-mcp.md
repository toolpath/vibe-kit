# Fusion's MCP servers: setup, hazards and known messages

Observed on Fusion 2706.1.14 on macOS, 2026-11-30. The importer was developed on Windows.

`<kit>` in a command is the kit root's absolute path (see the skill).

## Contents

- Setup (the `fusion` MCP server, time limits)
- What each server offers
- Hazards, each with what happened
- When Fusion crashes anyway
- Known Fusion messages on imported operations

## Setup

The kit works with any of three servers that run scripts in Fusion. The kit's commands and its
`fusion` MCP server find the one that is running (`python3 <kit>/fusion_run.py which` says which, or why
none), in this order:

1. `TOOLPATH_FUSION=autodesk`, `essentials` or `camkit` in the environment, if set, with
   `TOOLPATH_FUSION_URL` for the address of the first two.
2. A CAM Kit server (the ToolpathCAMKit add-in), when a session of it is running. Its address and
   token are in a file the add-in writes; nothing to register.
3. Whatever answers on `http://127.0.0.1:27182/mcp`, then `http://127.0.0.1:37182/mcp`, told apart
   by its tools.

Fusion's built-in server: enable it in Preferences > General > API. It listens on
`http://127.0.0.1:27182/mcp`, on this machine only, with no login, and only while Fusion is open.
Fusion-Essentials: its server listens on `http://127.0.0.1:37182/mcp` unless its settings say
otherwise (some people have it on 27182), and its script tool exists only with Fusion-Essentials
settings > MCP Server > "Allow AI scripts (unsafe)" on, after which the add-in is stopped and run
again.

### The `fusion` MCP server

The tool a session calls Fusion through is the kit's own helper, `fusion_mcp.py`, a local stdio MCP
server named `fusion`. The Claude Code plugin registers it (`.mcp.json`), and the chat panel gives
it to Claude Code and Codex. In Claude Code its tools are named `mcp__fusion__<tool>`.

- It offers Autodesk's three tools on every server. On Fusion's built-in server they are passed
  through unchanged (the full `fusion_mcp_read` and `fusion_mcp_update` included). On the others,
  `fusion_mcp_execute` runs the script there, `fusion_mcp_read` answers only the open documents
  and the active command, and `fusion_mcp_update` is not available.
- It starts whether Fusion is open or not, so it shows as connected while Fusion is closed. A call
  with no Fusion to reach comes back as a tool error saying why; the next call looks again.
- A call is sent once. One Fusion did not answer comes back as an error saying so, never retried.

Without the plugin, register the helper for Claude Code with the kit's absolute path:

```sh
claude mcp add fusion --scope user -- python3 /abs/path/to/vibe-kit/fusion_mcp.py
```

and for Codex, from a clone kept somewhere permanent
(`git clone https://github.com/toolpath/vibe-kit.git`):

```sh
codex mcp add fusion -- python3 -B /abs/path/to/vibe-kit/fusion_mcp.py
```

Registering a Fusion server by its address instead
(`claude mcp add --transport http fusion http://127.0.0.1:27182/mcp`) gives that one server's own
tools, with no finding of the others. A server registered from another directory, without
`--scope user`, does not appear in the session. With no Fusion tool in the session, run a script
with `python3 <kit>/fusion_run.py script FILE`.

### Time limits

- A script call through the kit (the `fusion` server, `fusion_run.py`) waits up to 180 s for
  Fusion's answer (`CALL_S` in `fusion_transport.py`). A CAM Kit server also stops a script at its
  next line once it has run 150 s (`RUN_S`). Past either, Fusion may still be working; the call is
  not sent again.
- The client calling the `fusion` server may have a shorter limit of its own.
- `fusion_run.py` commands wait on result files, not on the call: 600 s by default for `check`,
  `generate`, `wait`, `look`, `export-step` and `library`, 900 s for `load` (`--timeout`).

## What each server offers

Autodesk's:

| Tool | Use |
| --- | --- |
| `fusion_mcp_execute` | Run a Python script (`{featureType: "script", object: {script, readOnly}}`, a `run(_context)` function); open, close or save a document. |
| `fusion_mcp_read` | API documentation search, open documents, a screenshot of the view, the open command dialog. |
| `fusion_mcp_update` | Undo and redo. |

Autodesk's server has no CAM tools. A script's printed output is the tool's result; an exception is
returned as an error with its traceback.

Fusion-Essentials:

| Tool | Use |
| --- | --- |
| `sys_execute_script` | Run a Python script (`{script, read_only, expect_document}`). Only there with "Allow AI scripts" on. It accepts `def run(<name>):` exactly: a type annotation is refused (the kit takes one off before sending). `expect_document` refuses the script if another document is active. |
| `cam_get`, `cam_get_status`, other `cam_*` | Typed CAM tools. Fine for reading; still import with the loader. |

A CAM Kit server's `kit_python` is what the kit uses when that server is running; the agent does
not call it directly.

Facts about scripts that are easy to get wrong:

- Fusion's Python reads text files as ASCII by default. Open every text file with
  `encoding='utf-8'`. Toolpath exports contain non-ASCII characters (a degree sign in a tool name).
- Lengths in the Fusion API are centimetres. The loader and importer handle this.
- A call that runs past its time limit (above) ends on the client while Fusion carries on.
- `readOnly: true` (Autodesk) and `read_only: true` (Fusion-Essentials) are enforced: such a script
  may run while a command dialog is open, and fails if it tries to change the design.

## Hazards, each with what happened

**Tool JSON with no feeds-and-speeds preset crashes Fusion.**
`ToolLibrary.createFromJson` with an empty `start-values.presets` list crashed inside Fusion's tool
parser, twice. Never build tool JSON by hand. The importer builds tools its own tested way.

**Deleting geometry that operations select, then re-selecting, crashes Fusion.**
A rebuild deleted helper sketches, recreated them and re-selected them on new operations; Fusion
crashed in the chain selection. The importer never deletes what a setup selects: `loader.load`
deletes the setups an earlier load made, and the operations it made in the person's own setups,
first, and only then their helper geometry. Do not delete
either yourself.

**Waiting for generation inside a script.**
The call times out on the client, the script keeps running, and the next call arrives on top of it.
Polling `isGenerating` in a loop also slows generation several times over. Start generation,
return, and read status once per call.

**A modal dialog in Fusion.**
Document recovery, an add-in update, a sign-in prompt: any of these blocks Fusion's main thread.
Calls time out with Fusion idle. They are queued, and all of them run when the dialog is dismissed.
The script cannot detect this. If two calls in a row time out, stop and ask the person to look.

**An open command dialog.**
While the person is editing an operation, a script that changes the document is refused with
"Cannot perform 'script' while a command dialog is open". Ask them to close it. `fusion_mcp_read`
with `queryType: "activeCommand"` shows which command is open.

**The active document is not the one you think.**
Scripts act on the active document. Check its name first and raise if it is wrong.

**Matching things by name.**
A tool matched by description with punctuation stripped turned "1.5mm" into "15mm" and put a 15 mm
drill on a 1.5 mm hole. Match on identifiers, or on exact text.

**Inferring which side of a contour to cut.**
The export winds walls with the metal on the left. A script that inferred the side from toolpath
points got multi-wall operations wrong and cut through the part. This is the importer's job; do
not redo it.

**Floor curves are not the floor's outline.**
They are an outer travel limit and keep-out islands. Treating them as a pocket outline gave either
empty operations or passes ten times too long.

## When Fusion crashes anyway

- Tell the person plainly that your script caused it, and what was unsaved.
- The crash report is under `~/Library/Application Support/Autodesk/CER/<id>/<time>/` on macOS;
  `crashLog.txt.dmp.zip` holds the stack. The first frames after the signal handler name the Fusion
  function, which usually identifies the API call responsible.
- Fusion's own log (`AppLogFile*.log` under its application support folder) shows when each MCP
  script started and finished. Read it from outside Fusion to learn whether a queued call ran.
- Fix the cause before trying again. Each crash costs the person a restart.

## Known Fusion messages on imported operations

From ten test parts (373 operations: 303 clean, 55 with warnings, 15 with no toolpath).

| Message | Seen on | Meaning |
| --- | --- | --- |
| "Boundary Overlap is not allowed to use with shaft/holder" | every scallop finishing pass | Two settings Fusion will not combine. The importer sets the overlap to 0 on scallop passes, so it should not appear there; `check` clears it elsewhere. |
| "Top height is below the stock in the cutting area" (sometimes with an empty toolpath) | adaptive and pocket roughing | The pass starts below the stock top and the importer sets no rest-machining handling. Check whether the operation is empty. |
| "A contour was not machined because the given lead parameters would cause a collision" (empty) | 2D contours, mostly wall finishing | Fusion's default lead-in does not fit. The importer leaves leads at Fusion's defaults and they are shortened only on the operations that come back with this message (see the skill). Until then the wall is left unfinished in Fusion, though not in Toolpath's plan. |
| Ramp clearance height, lead-out dropped, vertical lead-out radius | 2D contours | Milder forms of the same lead and ramp gap. |
| "Some contours were not machined" | 2D contour | Not yet diagnosed. |

`fusion_run.py check` applies the fixes known for these; see the skill's "After generating".

An operation with no toolpath in Fusion leaves material that Toolpath's plan removes. Name those
operations when reporting; the `toolpath-verify` skill will show the affected faces.
