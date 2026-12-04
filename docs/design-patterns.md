# Design patterns

The patterns this repo uses, each with where to find its example. Add a pattern here once it is
agreed and in the code.

## Functional core, thin Fusion shell

Everything that can run without Fusion does, and is unit-tested; only one module per concern
touches `adsk`. Example: `tp_import/plan.py` and `tp_import/operations.py` read and translate the
export with no Fusion, `tp_import/fusion.py` alone builds it in Fusion; `verify/` is pure Python
throughout.

## Facade

A script run inside Fusion calls one module that hides the `sys.path` set-up, the module reload
and the importer's call sequence. Example: `loader.py` (`load`, `import_new`, `start_generation`,
`status`, `post_motion`).

## Adapter

Each kind of Fusion server is a backend behind one interface: how to connect, the tool call for a
script, and its reply read into one `Outcome`. Callers run a script without knowing which server
answered. Example: `fusion_transport.py` (`Autodesk`, `Essentials`, `Camkit`, chosen by
`Fusion._detect`).

The other way round, `fusion_mcp.py` offers Autodesk's tools, same names and inputs, over stdio and
runs each call through `fusion_transport`, so an agent and its rules call Fusion the same way
whichever server answers (`fusion_transport.Fusion.call_tool`, `Fusion.tools`).

A second program speaks the interface the add-in already consumes, so another model API slots in
without touching the palette, the worker thread or Stop. The Bedrock agent takes the message on
stdin and `--resume <session>` like `claude -p`, and prints the same stream-json lines
`chat_core.StreamParser` reads; inside it, a pure core and a thin shell. Example:
`addin/Toolpath/bedrock_agent.py` (the shell: Bedrock, tools, session files),
`addin/Toolpath/agent_core.py` (checks, line builders, history) and `chat_core.command`, which
picks the program by the `backend` setting.

Where a program prints its own format, a translator turns its lines into the palette's events:
`chat_core.CodexParser` reads `codex exec --json` and gives the same events `StreamParser` gives
for Claude Code, through the same `feed`/`finish` interface (`chat_core.Parser`).

## Staged pipeline with on-disk artifacts

Each stage reads the files the stage before wrote and writes its own, so any stage reruns alone
and a timed-out call loses nothing. Example: `engine/toolpath.py` writes
`out/<part>/part.json`, `mesh.stl` and `run-N/` (plan, CAM export); `loader.py` writes
`run-N/fusion/*.json` and posted files; `verify/report.py` reads them all into
`run-N/report.json`.

## Worker thread with a custom-event hand-off

Slow work (a subprocess, network I/O) runs on a worker thread that never touches `adsk`: it queues
its results and calls `app.fireCustomEvent`, and the custom event's handler, on Fusion's main
thread, drains the queue into the palette; a flag under a lock keeps one event in flight (a flag,
not a lock held from one thread and released on another: clearing it twice is harmless). Example:
`addin/Toolpath/Toolpath.py` (`Turn`, `post`, `fire`, `Deliver`).

## Strategy, in a registry

Each agent the chat can run is one entry in a table keyed by its name: how to build its command
line, which reader turns its output into events, and what its status check looks at (the setting
holding its program, or its model). Code that runs a turn looks the agent up and never branches on
its name. Example: `addin/Toolpath/chat_core.py` (`BACKENDS`, `Backend`; used by `command`,
`problems`, `agent_status`, `agent_label`).

## Template Method

A base class fixes the steps every reader of an agent's output takes for each line (skip blanks,
parse JSON, ignore everything after the turn's end, never raise) and leaves one hook, `_event`, to
the subclass, with shared helpers for what each event becomes (`_tool`, `_shell`, `_progress`,
`_done`) and a default `finish`. Example: `addin/Toolpath/chat_core.py` (`Parser`; `StreamParser`
for Claude Code and the Bedrock agent, `CodexParser` for Codex).

## Decorator guards

A step run inside Fusion is wrapped so that a guarantee holds however the step ends, without the
step repeating it: `keeps_document` checks the step ended in the document it started in and says so
in its result; `refusing` writes any exception as `{"error": ...}` to the step's result file
instead of raising; `failure_written`, a context manager in the same role, writes a load's
`{error, partial, document}` before the exception goes on. Example: `loader.py` (`keeps_document`,
`refusing`, `failure_written`; applied to `load`, `start_generation`, `fix_warnings`, `look`,
`export_step`, `read_library`).

## Single-source table

What several places must agree on is one table they all derive from. The kit's commands an agent
may run are listed once, with what each is for: the chat's rules print them (`command_lines`), the
Bedrock agent's Bash tool describes and refuses by them (`allowed`), and its check runs only what
they name (`check_command`, `KIT_SCRIPTS`). Example: `addin/Toolpath/agent_core.py`
(`KIT_COMMANDS`).
