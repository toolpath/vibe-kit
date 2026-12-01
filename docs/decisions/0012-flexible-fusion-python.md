# 0012. Flexible Fusion Python with guardrails (`kit_python`)

Status: Accepted

## Context

The kit's typed tools cover planning, applying a Toolpath plan and verifying its own operations.
Users also ask for machines, posts and NC programs, templates, folders, stock, libraries and
simulation, and for whatever Fusion adds next. An agent stuck behind typed tools tells the user
"that can't be done" when Fusion's API can do it. Autodesk's built-in Fusion MCP server already
offers raw Python into Fusion, with full `adsk.cam` on the main thread (measured on 2706.1.17).

## Decision

**Principle:** an agent is never stuck behind typed tools. It gets the same power as Autodesk's
script tool (full `adsk`, file access), through an API that removes the avoidable failure modes
without removing any capability.

- `kit_python` (every build) runs agent code on the main thread in a **fresh namespace per call**
  (`adsk`, `app`, `ui`, `doc`, `design`, `cam`, `args`, `kit`), returns `result` as JSON, stdout
  and stderr (64 KB each), a structured error with the code's own line numbers, and a **receipt**
  (document, timeline, setups, operations with a parameter digest, NC programs before and after,
  and the diff). `mode='read'` reports any change as `read_mode_violation`; `mode='write'` needs
  `expect_document`, re-checked on the main thread, and is refused while a command dialog is open.
  `timeout_s` (default 30, max 300) stops code between lines; past 30 s Fusion's UI is blocked.
- The `kit` helpers (`camkit_host/kit_helpers.py`) encode the known traps: generation waits on the
  future, `set_params` order and quoting, `safe_delete`, unit helpers, tools by GUID, unique names.
- The client (`Fusion.python`, `job.fusion_python`) runs a **preflight** first: syntax, API names
  against the running build's definition files, and the hazard rules of the Fusion trap registry
  (block or warn, each with the safe way; `preflight='warn'|'off'` to override knowingly).
- `job.fusion_python` writes a **ledger** row before sending; a lost call is classified
  (`fusion_crashed`, `fusion_unresponsive`, `fusion_blocked`, `python_reply_lost`) and stays
  `indeterminate`. `camkit fusion start` relaunches Fusion and waits for the add-in.
- `camkit api search|show` and `camkit.fusion_api` read the same definition files and helper docs.
- `kit_dev_exec` is removed; the dev marker only adds the fixture's modelling tools.

## Security posture

`kit_python` can do anything the user can do in Fusion, including reading and writing any file
the user can. This supersedes [0002](0002-pinned-fusion-essentials-host.md)'s least-privilege
amendment for code execution; the typed tools keep their confinement. What stands between an agent
and that power: the per-session bearer token (loopback only, 0600 record), the agent client's own
permission prompt for running `camkit`, the fresh namespace (no cross-call or cross-client state),
the preflight, the document guard, receipts, the ledger and crash classification. An agent sandbox
does not confine Fusion: allowing `camkit run` means allowing Fusion's power.

## Alternatives

- **Typed tools only:** rejected. Every uncovered task becomes "can't be done" or a kit release.
- **Autodesk's built-in server:** rejected for now. No authentication (any local process gets a
  session), one shared namespace for every call and client, no server timeout, errors returned as
  HTTP 200 `success:false` text, and one crash in its own transaction wrapper (measured; see the
  CAM Kit notes `fusion-mcp-notes.md`).
- **Fusion-Essentials' `sys_execute_script`:** rejected. Off by default upstream, no token, no
  receipts, `enforce_timeout=False`, untested on macOS, and a 34k-line closure for one tool.

## Consequences

- One channel reaches all of Fusion; the skill `toolpath-fusion-python` teaches the discovery loop
  (search, show, write, run, verify) and the hazards.
- Agent code can still crash Fusion (two crashes found live through it: machine and post library
  queries, now blocked by preflight). Crash handling makes that visible and recoverable, not
  impossible.
- The definition files are read, never imported; a Fusion update changes the checked API with it.
