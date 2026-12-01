"""Run the loader in Fusion from outside it, through Fusion's MCP server, standard library only.

    python3 fusion_run.py check <run dir> [--timeout SECONDS]

`check` is the whole round after a load, in one command: wait for generation, apply the known fix
to each operation Fusion flags (`tp_import/fixes.py`), wait again, put back any fix that did not
help, and print what is clean, fixed and left. The waiting happens here, never inside Fusion.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.request
from typing import Any, Dict, List, Optional

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from tp_import import fixes  # noqa: E402

MCP_URL = "http://127.0.0.1:27182/mcp"
INITIALIZE = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "toolpath-kit", "version": "0"}},
}
CALL_S = 180
POLL_S = 5


class Client:
    """A minimal MCP client for Fusion's server: one handshake, then scripts through `tools/call`.
    Fusion runs one script at a time on its main thread, so calls are made one after another."""

    def __init__(self, url: str = MCP_URL) -> None:
        self.url = url
        self.session: Optional[str] = None
        self.ready = False
        self.next_id = INITIALIZE["id"]

    def _post(self, body: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        request = urllib.request.Request(self.url, json.dumps(body).encode("utf-8"), method="POST", headers=headers)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            self.session = self.session or response.headers.get("MCP-Session-Id")  # headers ignore case
            data = response.read()
        return json.loads(data) if data.strip() else {}

    def connect(self, timeout: float = CALL_S) -> None:
        if not self.ready:
            self._post(INITIALIZE, timeout)
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, timeout)
            self.ready = True

    def execute(self, script: str, read_only: Optional[bool] = None, timeout: float = CALL_S) -> Dict[str, Any]:
        """The JSON-RPC reply to one script; network and HTTP errors are the caller's to word."""
        script_object: Dict[str, Any] = {"script": script}
        if read_only is not None:
            script_object["readOnly"] = read_only
        self.connect(timeout)
        self.next_id += 1
        return self._post({"jsonrpc": "2.0", "id": self.next_id, "method": "tools/call", "params": {
            "name": "fusion_mcp_execute", "arguments": {"featureType": "script", "object": script_object}}}, timeout)


def reply_text(reply: Dict[str, Any]) -> str:
    return "\n".join(c.get("text", "") for c in (reply.get("result") or {}).get("content") or [] if isinstance(c, dict))


class Failed(Exception):
    """A loader call Fusion did not carry out, with what it said."""


def loader_call(client: Client, expression: str, read_only: bool = False) -> None:
    """Run `loader.<expression>` in Fusion. The loader writes its result to the path it is given,
    which is read from disk; this only tells whether the call went through."""
    script = (
        "import importlib.util\n\n"
        "def run(_context: str):\n"
        f"    spec = importlib.util.spec_from_file_location('loader', {os.path.join(HERE, 'loader.py')!r})\n"
        "    loader = importlib.util.module_from_spec(spec)\n"
        "    spec.loader.exec_module(loader)\n"
        f"    loader.{expression}\n"
    )
    reply = client.execute(script, read_only)
    text = reply_text(reply)
    try:
        outcome = json.loads(text)
    except ValueError:
        outcome = {}
    if "error" in reply or not outcome.get("success"):
        raise Failed(json.dumps(reply.get("error")) if "error" in reply else outcome.get("error") or text[:2000])


def read(path: str) -> Dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def wait(client: Client, status_path: str, deadline: float) -> List[Dict[str, Any]]:
    """Each operation's state once nothing is generating, or as it stands at `deadline`."""
    while True:
        loader_call(client, f"status({status_path!r})", read_only=True)
        rows = read(status_path)["operations"]
        busy = [r for r in rows if r.get("isGenerating")]
        if not busy or time.monotonic() > deadline:
            return rows
        print(f"{len(busy)} of {len(rows)} operations generating", file=sys.stderr)
        time.sleep(POLL_S)


def check(run_dir: str, timeout: float, client: Optional[Client] = None) -> Dict[str, Any]:
    client = client or Client()
    folder = os.path.join(os.path.abspath(run_dir), "fusion")
    status_path, fixes_path = os.path.join(folder, "status.json"), os.path.join(folder, "fixes.json")
    document = re.sub(r" v\d+$", "", read(os.path.join(folder, "import.json")).get("document") or "")
    deadline = time.monotonic() + timeout

    def generating(rows: List[Dict[str, Any]]) -> List[str]:
        return [fixes.key(r) for r in rows if r.get("isGenerating")]

    rows = wait(client, status_path, deadline)
    if generating(rows):
        return fixes.report(rows, [], [], generating(rows))
    loader_call(client, f"fix_warnings({fixes_path!r}, {document!r})")
    kept: List[str] = []
    reverted: List[str] = []
    if read(fixes_path)["changed"]:
        rows = wait(client, status_path, deadline)
        if not generating(rows):
            loader_call(client, f"settle_fixes({fixes_path!r}, {document!r})")
            settled = read(fixes_path)
            kept, reverted = settled["kept"], settled["reverted"]
            if reverted:
                rows = wait(client, status_path, deadline)
    return fixes.report(rows, kept, reverted, generating(rows))


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="fusion_run.py", description="Run the loader in Fusion from outside it.")
    sub = parser.add_subparsers(dest="command", required=True)
    c = sub.add_parser("check", help="wait for generation, fix what Fusion flags, report")
    c.add_argument("run_dir")
    c.add_argument("--timeout", type=float, default=600, help="seconds to wait for generation in all (default 600)")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(check(args.run_dir, args.timeout), ensure_ascii=False))
    except Failed as e:
        print(f"error: Fusion did not run the step: {e}", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"error: {e}. Is Fusion open with its MCP server on, and no dialog showing?", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
