"""The `fusion` MCP server the chat gives Claude Code, reaching Fusion through `fusion_transport`.

When the server found is Fusion's built-in one (Autodesk's), its tool list and every tool call are
passed through unchanged, so the agent sees exactly what it would talking to that server itself.
On any other server, Autodesk's `fusion_mcp_execute` is offered with the same name and inputs and
run through `fusion_transport`; of `fusion_mcp_read` the open documents and the active command (a
read-only script); its other reads and `fusion_mcp_update` answer that they are not available.
With no Fusion server at all, `initialize` is refused and the server exits, so the agent has no
Fusion tools. Standard library only, Python 3.9+.

    python3 fusion_mcp.py

Newline-delimited JSON-RPC 2.0 on stdin and stdout; nothing else goes to stdout, logs go to stderr.
A call is sent once: one Fusion did not answer comes back as an error saying so, never retried.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Callable, Dict, Optional, TextIO

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fusion_transport  # noqa: E402

PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18")
SERVER_INFO = {"name": "fusion", "version": "1"}
TOOL = {
    "name": "fusion_mcp_execute",
    "description": ("Run a Python script in Autodesk Fusion (featureType 'script'): the script defines "
                    "`run(_context: str)`, which is called, and what it prints is the result. Set readOnly "
                    "when it changes nothing. One call at a time."),
    "inputSchema": {
        "type": "object",
        "properties": {
            "featureType": {"type": "string", "enum": ["script"]},
            "object": {
                "type": "object",
                "properties": {"script": {"type": "string"}, "readOnly": {"type": "boolean"}},
                "required": ["script"],
            },
        },
        "required": ["featureType", "object"],
    },
}
READ_TOOL = {
    "name": "fusion_mcp_read",
    "description": ("Read from Autodesk Fusion: queryType \"documents\" lists the open documents, "
                    "\"activeCommand\" names the open command; without one, both."),
    "inputSchema": {"type": "object", "properties": {"queryType": {"type": "string"}}},
}
UPDATE_TOOL = {
    "name": "fusion_mcp_update",
    "description": "Undo and redo in Autodesk Fusion: not available here.",
    "inputSchema": {"type": "object"},
}
TOOLS = [TOOL, READ_TOOL, UPDATE_TOOL]
NOT_AVAILABLE = "That is not available here; ask the person to look at Fusion."
# Read-only: the open documents (which is active) and the active command's id.
READ_SCRIPT = """import json
import adsk.core

def run(_context: str):
    app = adsk.core.Application.get()
    found = {{}}
    if {documents}:
        documents, active = app.documents, app.activeDocument
        found["documents"] = [{{"name": documents.item(i).name, "active": documents.item(i) == active}}
                              for i in range(documents.count)]
    if {command}:
        found["activeCommand"] = app.userInterface.activeCommand
    print(json.dumps(found))
"""

Execute = Callable[[str, bool], Dict[str, Any]]


def tool_result(text: str, is_error: bool) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def read(arguments: Dict[str, Any], execute: Execute) -> Dict[str, Any]:
    """`fusion_mcp_read`: "document" in the query lists the documents, "command" names the active
    command, no query both; anything else (a screenshot, say) is not available."""
    query = arguments.get("queryType", arguments.get("type"))
    query = query.lower() if isinstance(query, str) else ""
    documents, command = not query or "document" in query, not query or "command" in query
    if not (documents or command):
        return tool_result(NOT_AVAILABLE, True)
    return execute(READ_SCRIPT.format(documents=documents, command=command), True)


def call(params: Dict[str, Any], execute: Execute) -> Dict[str, Any]:
    name = params.get("name")
    arguments = params.get("arguments")
    arguments = arguments if isinstance(arguments, dict) else {}
    if name == READ_TOOL["name"]:
        return read(arguments, execute)
    if name == UPDATE_TOOL["name"]:
        return tool_result(NOT_AVAILABLE, True)
    if name != TOOL["name"]:
        return tool_result(f"Unknown tool {name!r}; this server has {', '.join(t['name'] for t in TOOLS)}.", True)
    script_object = arguments.get("object")
    script = script_object.get("script") if isinstance(script_object, dict) else None
    if arguments.get("featureType") != "script" or not isinstance(script, str):
        return tool_result('Pass featureType "script" and the script as object.script.', True)
    return execute(script, script_object.get("readOnly") is True)


def autodesk(fusion: fusion_transport.Fusion) -> bool:
    """Whether the server found is Fusion's built-in one, whose tools are passed through."""
    try:
        return fusion.connect().name == "autodesk"
    except fusion_transport.NotConnected:
        return False


def handle(message: Any, fusion: fusion_transport.Fusion) -> Optional[Dict[str, Any]]:
    """The reply to one JSON-RPC message; None for a notification."""
    if not isinstance(message, dict) or "id" not in message:
        return None
    method, params = message.get("method"), message.get("params")
    params = params if isinstance(params, dict) else {}
    if method in ("tools/list", "tools/call") and autodesk(fusion):
        reply = fusion.forward(method, params)
        passed = {"error": reply["error"]} if "error" in reply else {"result": reply.get("result") or {}}
        return {"jsonrpc": "2.0", "id": message["id"], **passed}
    if method == "initialize":
        try:
            fusion.connect()
        except fusion_transport.NotConnected as e:
            return {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32000, "message": str(e)}}
        wanted = params.get("protocolVersion")
        result: Dict[str, Any] = {"protocolVersion": wanted if wanted in PROTOCOLS else PROTOCOLS[-1],
                                  "capabilities": {"tools": {}}, "serverInfo": SERVER_INFO}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        result = call(params, executor(fusion))
    else:
        return {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": f"Method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": message["id"], "result": result}


def executor(fusion: fusion_transport.Fusion) -> Execute:
    """Each script once through `fusion`, which keeps the server it found between calls; every
    failure, a call Fusion did not answer among them, is a tool error in `fusion_transport`'s words."""
    def execute(script: str, read_only: bool) -> Dict[str, Any]:
        outcome = fusion.run(script, read_only)
        return tool_result(outcome.text, not outcome.ok)
    return execute


def serve(stdin: TextIO, stdout: TextIO, fusion: fusion_transport.Fusion) -> int:
    """Replies until stdin ends (0), or until `initialize` was refused for want of Fusion (1)."""
    for line in stdin:
        if not line.strip():
            continue
        refused = False
        try:
            message = json.loads(line)
        except ValueError as e:
            reply: Optional[Dict[str, Any]] = {"jsonrpc": "2.0", "id": None,
                                               "error": {"code": -32700, "message": f"Parse error: {e}"}}
        else:
            reply = handle(message, fusion)
            refused = isinstance(message, dict) and message.get("method") == "initialize" and "error" in (reply or {})
        if reply is not None:
            stdout.write(json.dumps(reply) + "\n")
            stdout.flush()
        if refused:
            return 1
    return 0


if __name__ == "__main__":
    # Replies alone go to stdout: anything else printed would break the protocol, so it goes to stderr.
    replies, sys.stdout = sys.stdout, sys.stderr
    sys.exit(serve(sys.stdin, replies, fusion_transport.Fusion()))
