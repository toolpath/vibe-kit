# 0001. External Python and a local add-in over loopback; no MCP setup

Status: Accepted

## Context

The agent (Claude Code or Codex) works through a shell. Fusion's API is reached from inside Fusion, on its
embedded Python (3.14.7 on build 2706.1.17), and the add-in runs it on Fusion's main thread. The kit needs typed
dependencies (the Engine SDK, `httpx`, `keyring`), SQLite state and job scripts that a person can
rerun. None of that belongs in Fusion's interpreter.

## Decision

- All kit logic runs in an external Python (3.13.16, private to the kit).
- A thin Fusion add-in holds the live `adsk` objects. It serves HTTP on `127.0.0.1` on an
  OS-assigned port, requires a per-session bearer token, and runs each handler on Fusion's main
  thread.
- The add-in publishes a discovery record. The client finds it, probes it, and talks to it.
- The agent calls the `camkit` launcher from its shell. No MCP server is registered in any client.
- The wire format is MCP JSON-RPC (`2025-03-26`, `tools/call` on `POST /mcp`) only because the
  pinned upstream server speaks it ([0002](0002-pinned-fusion-essentials-host.md)). The protocol is
  private to the kit and carries its own major and minor version.

## Consequences

- Dependencies are never installed into Fusion.
- Fusion must be running and the add-in loaded. Otherwise commands report `fusion_unavailable`.
- The agent's sandbox must allow the launcher and loopback. Codex's default sandbox denies loopback.
  The kit reports that as `loopback_denied` and names the resource.
- Several Fusion sessions are possible. The client reports `choose_instance` with the choices.
- A client with a different protocol major gets `host_incompatible`.
- Every write re-verifies the document inside the main-thread callback
  ([architecture](../architecture.md#process-boundaries)).
