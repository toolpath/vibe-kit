"""The `fusion` MCP server for an agent (the chat's Claude Code and Codex, and the kit's Claude Code
plugin), reaching Fusion through `fusion_transport`.

Its tools are Autodesk's (`fusion_transport.Fusion.tools` and `call_tool`): passed through unchanged
when the server found is Fusion's built-in one, so the agent sees exactly what it would talking to
that server itself; on any other server, emulated with the same names and inputs. It starts with
or without Fusion: `initialize` always succeeds, and a tool call with no Fusion to reach is a tool
error in the transport's words, the next call looking for Fusion again. Standard library only,
Python 3.9+.

    python3 fusion_mcp.py

Newline-delimited JSON-RPC 2.0 on stdin and stdout; nothing else goes to stdout, logs go to stderr.
A call is sent once: one Fusion did not answer comes back as an error saying so, never retried.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, Optional, TextIO

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fusion_transport  # noqa: E402

PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18")
SERVER_INFO = {"name": "fusion", "version": "1"}


def handle(message: Any, fusion: fusion_transport.Fusion) -> Optional[Dict[str, Any]]:
    """The reply to one JSON-RPC message; None for a notification."""
    if not isinstance(message, dict) or "id" not in message:
        return None
    method, params = message.get("method"), message.get("params")
    params = params if isinstance(params, dict) else {}
    if method == "initialize":
        wanted = params.get("protocolVersion")
        result: Dict[str, Any] = {"protocolVersion": wanted if wanted in PROTOCOLS else PROTOCOLS[-1],
                                  "capabilities": {"tools": {}}, "serverInfo": SERVER_INFO}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": fusion.tools()}
    elif method == "tools/call":
        arguments = params.get("arguments")
        result = fusion.call_tool(params.get("name"), arguments if isinstance(arguments, dict) else {})
    else:
        return {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": f"Method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": message["id"], "result": result}


def serve(stdin: TextIO, stdout: TextIO, fusion: fusion_transport.Fusion) -> int:
    """Replies until stdin ends."""
    for line in stdin:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except ValueError as e:
            reply: Optional[Dict[str, Any]] = {"jsonrpc": "2.0", "id": None,
                                               "error": {"code": -32700, "message": f"Parse error: {e}"}}
        else:
            reply = handle(message, fusion)
        if reply is not None:
            stdout.write(json.dumps(reply) + "\n")
            stdout.flush()
    return 0


if __name__ == "__main__":
    # Replies alone go to stdout: anything else printed would break the protocol, so it goes to stderr.
    replies, sys.stdout = sys.stdout, sys.stderr
    sys.exit(serve(sys.stdin, replies, fusion_transport.Fusion()))
