"""The one way the kit runs a script in Fusion from outside it, whichever server Fusion has.
Standard library only, Python 3.9+.

    fusion = Fusion()
    outcome = fusion.run("def run(_context):\n    print('hi')\n", read_only=True)
    outcome.ok, outcome.text        # whether it ran, and what it printed or what went wrong, in words

Three servers can run a script, one backend each:

- `autodesk`: Fusion's built-in MCP server (Preferences > General > API), tool `fusion_mcp_execute`.
- `essentials`: the Fusion-Essentials add-in, tool `sys_execute_script` (with "Allow AI scripts" on).
- `camkit`: the Toolpath CAM Kit bridge add-in, tool `kit_python`, found through its record file.

Which one: `TOOLPATH_FUSION=autodesk|essentials|camkit` (with `TOOLPATH_FUSION_URL` for the first
two) if set; else a live CAM Kit session; else whatever answers on 27182, then 37182, by its tools.
A script is never sent twice: after a timeout or a dropped connection once it was sent, the outcome
is `unanswered`, and the caller reads the result file the script writes rather than asking again.

Autodesk's own tools (`fusion_mcp_execute`, `fusion_mcp_read`, `fusion_mcp_update`) are offered on
every server, for an agent's `fusion` MCP server (`fusion_mcp.py`) and the chat's Bedrock agent:
`Fusion.tools()` and `Fusion.call_tool()` pass them through unchanged to Autodesk's server, and on
the others run `fusion_mcp_execute` as a script, `fusion_mcp_read`'s open documents and active
command as a read-only script, and answer that the rest is not available.
Finding a server uses short timeouts of its own (PROBE_CONNECT_S, PROBE_REPLY_S); CALL_S is for
running a script.
"""

from __future__ import annotations

import ast
import http.client
import json
import os
import re
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Set

CALL_S = 180  # running one script
# Finding a server: each step (the bridge's hello, initialize, tools/list) connects within
# PROBE_CONNECT_S and is answered within PROBE_REPLY_S, or that candidate is not a usable server.
PROBE_CONNECT_S = 1
PROBE_REPLY_S = 5
RUN_S = 150  # the CAM Kit bridge stops a script at its next line after this
URLS = ("http://127.0.0.1:27182/mcp", "http://127.0.0.1:37182/mcp")
MCP_PROTOCOL = "2025-06-18"
BRIDGE_PROTOCOL = "2025-03-26"
CLIENT_INFO = {"name": "toolpath-vibe-kit", "version": "1"}
HELLO_PATH = "/camkit/hello"
ESSENTIALS_TOOLS = {"cam_get", "cam_get_status", "workspace_orient"}  # Essentials, when its script tool is off

NOT_FOUND = ("No Fusion connection found. Open Fusion and turn on Fusion's MCP server in Preferences > General > API, "
             "or run the Fusion-Essentials add-in with its MCP server and 'Allow AI scripts' on, or a CAM Kit server.")
SCRIPT_TOOL_OFF = ("Fusion-Essentials is running but its script tool is off. In Fusion: Fusion-Essentials settings > "
                   "MCP Server > Allow AI scripts, then reload the add-in.")
BAD_OVERRIDE = "TOOLPATH_FUSION is {0!r}; it must be autodesk, essentials or camkit."
BAD_URL = ("TOOLPATH_FUSION_URL must point at this computer (127.0.0.1): a Fusion script server runs code in Fusion "
           "and has no login.")
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
SILENT = "{0} accepted the connection but did not answer"
RESTART = " (Fusion may need a restart)"
TIMED_OUT = ("Fusion did not answer within {0:g} s. It may be busy or have a dialog open: ask the person to check "
             "Fusion, and do not retry this call.")
DROPPED = ("The connection to Fusion closed before it answered. It may be busy or have a dialog open: ask the person "
           "to check Fusion, and do not retry this call.")
# The CAM Kit bridge's own failures.
NOT_RUNNING = ("The Toolpath add-in is not running in Fusion. In Fusion open Utilities > Scripts and Add-Ins "
               "and run ToolpathCAMKit, then try again.")
OTHER_PROTOCOL = "The add-in speaks another protocol version; update the kit or the add-in."
RAN_TOO_LONG = f"The script ran past {RUN_S} s and was stopped at its next line. Fusion may still be busy."
DOCUMENT_CHANGED = ("The active document changed before the script ran; nothing ran. Ask the person which document "
                    "they mean before running it again.")
NO_DOCUMENT = "No document is open in Fusion."  # kit_context's refusal, word for word
READ_ONLY_CHANGED = "The script was marked read-only but changed the document. Nothing was rolled back."
NO_RESULT = "Fusion's built-in MCP server answered with no result."
SOMETHING_ELSE = ("Something else is answering on the Toolpath add-in's port. Restart the ToolpathCAMKit add-in "
                  "in Fusion.")


class ProbeConnection(http.client.HTTPConnection):
    """An HTTP connection made within PROBE_CONNECT_S, then waiting for answers as the request says."""

    def connect(self) -> None:
        reply_s, self.timeout = self.timeout, PROBE_CONNECT_S
        try:
            super().connect()
        finally:
            self.timeout = reply_s
        self.sock.settimeout(reply_s)


class ProbeHandler(urllib.request.HTTPHandler):
    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(ProbeConnection, req)


def opener(http_handler: urllib.request.HTTPHandler) -> urllib.request.OpenerDirector:
    """Requests go to 127.0.0.1 only: never through a proxy, never after a redirect (the bridge's token)."""
    director = urllib.request.OpenerDirector()
    for handler in (http_handler, urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPErrorProcessor()):
        director.add_handler(handler)
    return director


OPENER = opener(urllib.request.HTTPHandler())
PROBE_OPENER = opener(ProbeHandler())  # finding a server and connecting to it, not running a script
# Appended to every bridge script: the other servers call `run` after running the script, the bridge does
# not. The bridge's traceback keeps the script's own frames only; the full one goes to stderr. Exceptions
# that are not `Exception`s (an interrupt, the bridge's timeout) pass through untouched.
TRAILER = ("\n\nif callable(globals().get('run')):\n"
           "    try:\n"
           "        run('')\n"
           "    except Exception:\n"
           "        import traceback\n"
           "        traceback.print_exc()\n"
           "        raise\n")
TRANSPORT_ERRORS = (OSError, http.client.HTTPException, ValueError)
DROPS = (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, http.client.BadStatusLine,
         http.client.IncompleteRead)


class Outcome(NamedTuple):
    ok: bool
    text: str  # what the script printed, or what went wrong, fit to show as it is
    backend: str
    unanswered: bool = False  # sent, with no answer: it may still be running, so read its result file
    error: str = ""  # the transport exception behind a failure, to record (`failure`)


class NotConnected(ConnectionError):
    """No usable server, with a message fit to show as it is."""


def timed_out(error: BaseException) -> bool:
    timeouts = (TimeoutError, socket.timeout)  # one class from Python 3.10
    return isinstance(error, timeouts) or isinstance(getattr(error, "reason", None), timeouts)


def refused(error: BaseException) -> bool:
    return isinstance(error, ConnectionRefusedError) or isinstance(getattr(error, "reason", None), ConnectionRefusedError)


def dropped(error: BaseException) -> bool:
    return isinstance(error, DROPS) or isinstance(getattr(error, "reason", None), DROPS)


def result_text(result: Dict[str, Any]) -> str:
    """The text of an MCP tool result."""
    return "\n".join(c.get("text", "") for c in result.get("content") or [] if isinstance(c, dict))


def reply_text(reply: Dict[str, Any]) -> str:
    return result_text(reply.get("result") or {})


def tool_result(text: str, is_error: bool) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def answered_error(label: str, error: Any) -> str:
    return f"{label} answered with an error: {json.dumps(error)}"


def parse_reply(data: bytes) -> Dict[str, Any]:
    """A JSON-RPC reply sent as plain JSON or as one server-sent event (its `data:` lines)."""
    text = data.decode("utf-8").strip()
    if text.startswith(("data:", "event:", "id:", ":")):
        for frame in text.replace("\r\n", "\n").split("\n\n"):
            lines = [line[5:] for line in frame.split("\n") if line.startswith("data:")]
            if lines:
                text = "\n".join(lines)
                break
    return json.loads(text) if text else {}


# ---- the `run` header Fusion-Essentials accepts ----

RUN_HEADER = re.compile(r"def[ \t]+run[ \t]*\(")
OPENS, CLOSES = "([{", ")]}"
NEWLINE = re.compile(r"\r\n|\r|\n")  # the line ends `ast` counts


def _scan(text: str, start: int, stop: Callable[[str, int], bool]) -> int:
    """The index from `start` of the first character at bracket depth 0, outside strings, that `stop`
    accepts (given it and the depth before it); -1 if there is none."""
    depth, quote, i = 0, "", start
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\":
                i += 1
            elif c == quote:
                quote = ""
        elif c in "'\"":
            quote = c
        elif stop(c, depth):
            return i
        elif c in OPENS:
            depth += 1
        elif c in CLOSES:
            depth -= 1
        i += 1
    return -1


def plain_run(script: str) -> str:
    """The script with its top-level `def run(<name>: <annotation>)` (with or without `-> <annotation>`)
    as `def run(<name>):`, the only header Fusion-Essentials accepts; every other byte unchanged.
    A `run` with several parameters or a default, any other `run` (in a class, in a string), and a
    script that does not parse (the server reports that) are left alone."""
    try:
        tree = ast.parse(script)
    except (SyntaxError, ValueError):
        return script
    node = next((n for n in reversed(tree.body) if isinstance(n, ast.FunctionDef) and n.name == "run"), None)
    if node is None:
        return script
    a = node.args
    params = a.posonlyargs + a.args
    if len(params) != 1 or a.vararg or a.kwonlyargs or a.kwarg or a.defaults:
        return script
    if params[0].annotation is None and node.returns is None:
        return script  # already plain
    line_starts = [0] + [m.end() for m in NEWLINE.finditer(script)]
    header = RUN_HEADER.match(script, line_starts[node.lineno - 1] + node.col_offset)
    if header is None:
        return script
    close = _scan(script, header.end(), lambda c, depth: c == ")" and depth == 0)
    colon = _scan(script, close + 1, lambda c, depth: depth == 0 and c == ":") if close >= 0 else -1
    if colon < 0:
        return script
    return f"{script[:header.start()]}def run({params[0].arg}):{script[colon + 1:]}"


# ---- JSON-RPC over HTTP ----

class Rpc:
    """JSON-RPC to one MCP endpoint over HTTP: the session id once the server gives one, replies as
    plain JSON or one SSE frame. Network and HTTP errors are the caller's to word."""

    def __init__(self, url: str, token: str = "", accept: str = "application/json, text/event-stream",
                 redirected: Optional[str] = None) -> None:
        self.url, self.token, self.accept, self.redirected = url, token, accept, redirected
        self.session: Optional[str] = None
        self.next_id = 0
        self.opener = PROBE_OPENER  # until connected: `connected` switches it

    def open(self, request: urllib.request.Request, timeout: float) -> bytes:
        """The body of the answer to `request`; a redirect is not followed."""
        if self.token:
            request.add_header("Authorization", f"Bearer {self.token}")
        if self.session:
            request.add_header("Mcp-Session-Id", self.session)
        try:
            with self.opener.open(request, timeout=timeout) as response:
                self.session = self.session or response.headers.get("Mcp-Session-Id")  # headers ignore case
                return response.read()
        except urllib.error.HTTPError as e:
            if self.redirected and 300 <= e.code < 400:
                raise NotConnected(self.redirected) from e
            raise

    def post(self, body: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        request = urllib.request.Request(self.url, json.dumps(body).encode("utf-8"), method="POST",
                                         headers={"Content-Type": "application/json", "Accept": self.accept})
        return parse_reply(self.open(request, timeout))

    def call(self, method: str, params: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        self.next_id += 1
        return self.post({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params}, timeout)

    def handshake(self, protocol: str, initialized: bool = True) -> Dict[str, Any]:
        reply = self.call("initialize", {"protocolVersion": protocol, "capabilities": {}, "clientInfo": CLIENT_INFO},
                          PROBE_REPLY_S)
        if initialized and "error" not in reply:
            self.post({"jsonrpc": "2.0", "method": "notifications/initialized"}, PROBE_REPLY_S)
        return reply

    def connected(self) -> "Rpc":
        """This, connected: its calls from now on wait as long as they are given."""
        self.opener = OPENER
        return self


# ---- backends ----

class Backend:
    """One kind of server: how to reach it, the tool call for a script, and its reply as an Outcome."""

    name = ""
    label = ""  # starts a sentence
    tool = ""
    sent = False  # whether the script went out in the call `Fusion.run` is making

    def connect(self) -> None:
        """Connected, within the probe timeouts; NotConnected, or a network or HTTP error, if not."""
        raise NotImplementedError

    def sending(self) -> None:
        """The script goes out now: from here a timeout or a dropped connection may leave it running."""
        self.sent = True

    def execute(self, script: str, read_only: bool, document: Optional[str], timeout: float) -> Dict[str, Any]:
        """The JSON-RPC reply to one script; network and HTTP errors are raised."""
        raise NotImplementedError

    def where(self) -> str:
        raise NotImplementedError

    def connected(self) -> "Backend":
        self.connect()
        return self

    def describe(self) -> str:
        return f"{self.name}: {self.label} at {self.where()}, tool {self.tool}"

    def outcome(self, reply: Dict[str, Any]) -> Outcome:
        if "error" in reply:
            return Outcome(False, answered_error(self.label, reply["error"]), self.name)
        return self.read(reply.get("result") or {}, reply_text(reply))

    def read(self, result: Dict[str, Any], text: str) -> Outcome:
        """A tool result whose text is what the script printed, or its traceback when `isError`."""
        return Outcome(not result.get("isError"), text, self.name)


class McpBackend(Backend):
    """A server reached by plain MCP over HTTP: one handshake, then each script through `tools/call`."""

    url = ""

    def __init__(self, url: str, rpc: Optional[Rpc] = None) -> None:
        self.url, self.rpc = url, rpc

    def connect(self) -> None:
        if self.rpc is None:
            rpc = Rpc(self.url)
            reply = rpc.handshake(MCP_PROTOCOL)
            if "error" in reply:
                raise NotConnected(f"{self.label} at {self.url} refused the connection: {json.dumps(reply['error'])}")
            self.rpc = rpc.connected()

    def arguments(self, script: str, read_only: bool, document: Optional[str]) -> Dict[str, Any]:
        raise NotImplementedError

    def execute(self, script: str, read_only: bool, document: Optional[str], timeout: float) -> Dict[str, Any]:
        self.connect()
        assert self.rpc is not None
        self.sending()
        return self.rpc.call("tools/call", {"name": self.tool, "arguments": self.arguments(script, read_only, document)},
                             timeout)

    def where(self) -> str:
        return self.url


class Autodesk(McpBackend):
    name, label, tool = "autodesk", "Fusion's built-in MCP server", "fusion_mcp_execute"
    url = URLS[0]

    def arguments(self, script: str, read_only: bool, document: Optional[str]) -> Dict[str, Any]:
        return {"featureType": "script", "object": {"script": script, "readOnly": read_only}}

    def read(self, result: Dict[str, Any], text: str) -> Outcome:
        """The tool's text is a JSON object with `success`; anything else is a failure, shown as it is."""
        try:
            value = json.loads(text)
        except ValueError:
            value = None
        if not isinstance(value, dict):
            return Outcome(False, text, self.name)
        ok = bool(value.get("success")) and not result.get("isError")
        keys = ("output", "result", "message") if ok else ("error", "message")
        said = next((value[k] for k in keys if value.get(k) not in (None, "")), text)
        return Outcome(ok, said if isinstance(said, str) else json.dumps(said), self.name)


class Essentials(McpBackend):
    name, label, tool = "essentials", "Fusion-Essentials", "sys_execute_script"
    url = URLS[1]

    def arguments(self, script: str, read_only: bool, document: Optional[str]) -> Dict[str, Any]:
        arguments: Dict[str, Any] = {"script": script, "read_only": read_only}
        if document:
            arguments["expect_document"] = document
        return arguments


HTTP_BACKENDS = {"autodesk": Autodesk, "essentials": Essentials}


# ---- the CAM Kit bridge ----

def kit_root(environ: Mapping[str, str], platform: str, home: str) -> str:
    """Where the add-in keeps its runtime folder (as its `camkit_host.discovery.kit_root`)."""
    if environ.get("CAMKIT_HOME"):
        return environ["CAMKIT_HOME"]
    if platform == "win32":
        return os.path.join(environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local"), "Toolpath", "CAMKit")
    if platform == "darwin":
        return os.path.join(home, "Library", "Application Support", "Toolpath", "CAMKit")
    return os.path.join(environ.get("XDG_DATA_HOME") or os.path.join(home, ".local", "share"), "toolpath-camkit")


def pid_alive(pid: int) -> bool:
    if os.name == "nt":  # os.kill would end the process there; the newest record is taken instead
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def bridge_record(root: str, alive: Callable[[int], bool] = pid_alive) -> Optional[Dict[str, Any]]:
    """The running add-in's discovery record (`<root>/runtime/instances/<uuid>.json`): of those whose
    process is alive, the newest. Unreadable or malformed records are skipped, none is deleted."""
    folder = os.path.join(root, "runtime", "instances")
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return None
    live = []
    for name in names:
        if name.startswith(".") or not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(folder, name), encoding="utf-8") as f:
                record = json.load(f)
        except (OSError, ValueError):
            continue
        if not (isinstance(record, dict) and all(isinstance(record.get(k), t) and not isinstance(record.get(k), bool)
                                                 for k, t in (("pid", int), ("port", int), ("token", str),
                                                              ("started_at", str)))):
            continue
        if record["token"] and alive(record["pid"]):
            live.append(record)
    return max(live, key=lambda r: r["started_at"], default=None)


class Bridge:
    """A minimal client for the ToolpathCAMKit add-in's bridge: the running session's record, its
    hello, one handshake with its token, then scripts through `kit_python`, answered in the shape of
    an MCP tool result (`content` and `isError`)."""

    def __init__(self, root: str) -> None:
        self.root = root
        self.rpc: Optional[Rpc] = None
        self.url = ""

    def _hello(self, rpc: Rpc, port: int, instance: Any) -> None:
        """That the add-in session the record names answers on its port, before anything is sent to it."""
        # The token goes out before the instance is checked: the hello route itself needs it. That is
        # acceptable because the record is in a 0700 folder and the port is loopback.
        try:
            hello = json.loads(rpc.open(urllib.request.Request(f"http://127.0.0.1:{port}{HELLO_PATH}"), PROBE_REPLY_S))
        except ValueError:
            hello = None
        if not isinstance(hello, dict) or hello.get("instance_uuid") != instance:
            raise NotConnected(SOMETHING_ELSE)

    def connect(self) -> None:
        if self.rpc is not None:
            return
        record = bridge_record(self.root)
        if record is None:
            raise NotConnected(NOT_RUNNING)
        self.url = f"http://127.0.0.1:{record['port']}/mcp"
        rpc = Rpc(self.url, record["token"], "application/json", SOMETHING_ELSE)
        self._hello(rpc, record["port"], record.get("instance_uuid"))
        reply = rpc.handshake(BRIDGE_PROTOCOL, initialized=False)
        if "error" in reply:
            raise NotConnected(f"The Toolpath add-in refused the connection: {json.dumps(reply['error'])}")
        if (reply.get("result") or {}).get("protocolVersion") != BRIDGE_PROTOCOL:
            raise NotConnected(OTHER_PROTOCOL)
        self.rpc = rpc.connected()

    def _tool(self, name: str, arguments: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        assert self.rpc is not None
        return self.rpc.call("tools/call", {"name": name, "arguments": arguments}, timeout)

    def _without_document(self, arguments: Dict[str, Any], timeout: float,
                          sending: Callable[[], None]) -> Dict[str, Any]:
        """A write with no document open, such as `loader.import_new` opening one. The add-in takes a
        write only into a named open document, so it runs in read mode; that it then reports
        `read_mode_violation` only means the script opened or changed a document, so it is a success."""
        sending()
        reply = self._tool("kit_python", {**arguments, "mode": "read"}, timeout)
        if "error" in reply:
            return reply
        result = payload(reply)
        failed = bool((reply.get("result") or {}).get("isError")) and result.get("code") != "read_mode_violation"
        return mcp_reply(failure_text(result) if failed else printed(result), failed)

    def execute(self, script: str, read_only: bool, timeout: float = CALL_S,
                sending: Callable[[], None] = lambda: None) -> Dict[str, Any]:
        """The reply to one script: `result.content` holds what the script printed, or what went wrong,
        and `result.isError` which; a JSON-RPC error from the add-in is passed on. A write names the
        active document, read just before. `sending` hears when the script itself goes out, after
        the connection and that read. After a network error the next call connects again."""
        try:
            self.connect()
            arguments: Dict[str, Any] = {"code": script + TRAILER, "mode": "read" if read_only else "write",
                                         "timeout_s": RUN_S}
            if not read_only:
                context = self._tool("kit_context", {}, timeout)
                if "error" in context:
                    return context
                if (context.get("result") or {}).get("isError"):
                    if no_document(payload(context)):
                        return self._without_document(arguments, timeout, sending)
                    return mcp_reply(failure_text(payload(context)), True)
                arguments["expect_document"] = (payload(context).get("document") or {}).get("session_handle")
            sending()
            reply = self._tool("kit_python", arguments, timeout)
        except OSError:
            self.rpc = None
            raise
        if "error" in reply:
            return reply
        failed = bool((reply.get("result") or {}).get("isError"))
        return mcp_reply(failure_text(payload(reply)) if failed else printed(payload(reply)), failed)


def payload(reply: Dict[str, Any]) -> Dict[str, Any]:
    """The JSON object in a bridge tool's reply text; text that is not one, as its `error`."""
    text = reply_text(reply)
    try:
        value = json.loads(text)
    except ValueError:
        value = None
    return value if isinstance(value, dict) else {"error": text}


def no_document(refusal: Dict[str, Any]) -> bool:
    """`kit_context`'s refusal when no document at all is open; the same code with another message
    means the active document is not a design, and a write is refused as usual."""
    return refusal.get("code") == "no_active_design" and refusal.get("error") == NO_DOCUMENT


def printed(result: Dict[str, Any]) -> str:
    """What a script printed: stdout, then stderr, then how much the add-in cut."""
    parts = [str(result.get("stdout") or "").rstrip("\n")]
    if result.get("stderr"):
        parts.append("stderr:\n" + str(result["stderr"]).rstrip("\n"))
    if result.get("output_dropped_bytes"):
        parts.append(f"(output cut: {result['output_dropped_bytes']} bytes dropped)")
    return "\n".join(p for p in parts if p)


def failure_text(result: Dict[str, Any]) -> str:
    """What was printed before a refused or failed call, then what went wrong, in plain words."""
    code = result.get("code")
    error = str(result.get("error") or result.get("note") or "")
    if "active_document_changed" in (result.get("blocked_by") or []):
        message = DOCUMENT_CHANGED
    elif code == "python_error":
        message = (result.get("python_error") or {}).get("traceback") or error
        stderr = str(result.get("stderr") or "").rstrip("\n")
        if message and stderr.endswith("\n" + message.splitlines()[-1]):
            message = ""  # the trailer's full traceback, first in stderr, ends the same way: it says it all
    elif code == "python_timeout":
        message = RAN_TOO_LONG
    elif code == "command_dialog_open":
        message = error
    elif code == "read_mode_violation":
        message = READ_ONLY_CHANGED
    else:
        message = f"{error} [{code}]" if code else error
    return "\n".join(p for p in (printed(result), message) if p)


def mcp_reply(text: str, is_error: bool) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "result": tool_result(text, is_error)}


class Camkit(Backend):
    name, label, tool = "camkit", "The Toolpath add-in", "kit_python"

    def __init__(self, root: str) -> None:
        self.bridge = Bridge(root)

    def connect(self) -> None:
        self.bridge.connect()

    def execute(self, script: str, read_only: bool, document: Optional[str], timeout: float) -> Dict[str, Any]:
        return self.bridge.execute(script, read_only, timeout, self.sending)  # it names the document itself

    def where(self) -> str:
        return self.bridge.url


# ---- Autodesk's tools, on every server ----

EXECUTE, READ, UPDATE = "fusion_mcp_execute", "fusion_mcp_read", "fusion_mcp_update"
TOOLS = [
    {
        "name": EXECUTE,
        "description": ("Run a Python script in Autodesk Fusion (featureType 'script'): the script defines "
                        "`def run(_context):`, which is called, and what it prints is the result. Set readOnly "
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
    },
    {
        "name": READ,
        "description": ("Read from Autodesk Fusion: queryType \"documents\" lists the open documents, "
                        "\"activeCommand\" names the open command; without one, both."),
        "inputSchema": {"type": "object", "properties": {"queryType": {"type": "string"}}},
    },
    {
        "name": UPDATE,
        "description": "Undo and redo in Autodesk Fusion: not available here.",
        "inputSchema": {"type": "object"},
    },
]
NOT_AVAILABLE = "That is not available here; ask the person to look at Fusion."
# Read-only: the open documents (which is active) and the active command's id.
READ_SCRIPT = """import json
import adsk.core

def run(_context):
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


# ---- the transport ----

class Fusion:
    """What the kit's commands use to run a script in Fusion. The server is found on the first call
    and kept; after a refused or dropped connection the next call looks again. Calls are made one
    at a time."""

    def __init__(self, environ: Optional[Mapping[str, str]] = None, urls: Sequence[str] = URLS,
                 camkit_root: Optional[str] = None) -> None:
        self.environ = os.environ if environ is None else environ
        self.urls = urls
        self.camkit_root = camkit_root or kit_root(self.environ, sys.platform, os.path.expanduser("~"))
        self.backend: Optional[Backend] = None

    def connect(self) -> Backend:
        """The server found; NotConnected, in words, when there is none.

        Worst case with nothing usable: each step takes at most PROBE_CONNECT_S + PROBE_REPLY_S = 6 s;
        a live CAM Kit record costs two steps (hello, initialize) and each port three (initialize,
        its notification, tools/list), so 2 x 6 + 2 x 3 x 6 = 48 s. A server that accepts and never
        answers costs one step, so with the bridge and both ports doing that, 3 x 6 = 18 s."""
        if self.backend is None:
            try:
                self.backend = self._detect()
            except NotConnected:
                raise
            except TRANSPORT_ERRORS as e:  # not one of those `_detect` words
                raise NotConnected(f"{NOT_FOUND} {e}") from e
        return self.backend

    def _detect(self) -> Backend:
        forced = (self.environ.get("TOOLPATH_FUSION") or "").strip().lower()
        if forced:
            if forced == "camkit":
                backend: Backend = Camkit(self.camkit_root)
            elif forced in HTTP_BACKENDS:
                kind = HTTP_BACKENDS[forced]
                url = self.environ.get("TOOLPATH_FUSION_URL")
                backend = kind(local_url(url) if url else kind.url)
            else:
                raise NotConnected(BAD_OVERRIDE.format(forced))
            try:
                return backend.connected()
            except TRANSPORT_ERRORS as e:
                if silent(e):
                    raise NotConnected(SILENT.format(f"{backend.label} at {backend.where()}") + RESTART + ".") from e
                raise NotConnected(worded(e, backend, PROBE_REPLY_S)) from e
        seen: List[str] = []  # what accepted a connection and did not answer
        if bridge_record(self.camkit_root) is not None:
            camkit = Camkit(self.camkit_root)
            try:
                return camkit.connected()
            except TRANSPORT_ERRORS as e:
                if silent(e):  # else a record left by a session that is not running
                    seen.append(SILENT.format(f"the Toolpath add-in on port {urllib.parse.urlsplit(camkit.where()).port}"))
        for url in self.urls:
            rpc = Rpc(url)
            try:
                rpc.handshake(MCP_PROTOCOL)
                tools = tool_names(rpc.call("tools/list", {}, PROBE_REPLY_S))
            except TRANSPORT_ERRORS as e:
                if silent(e):
                    seen.append(SILENT.format(f"port {urllib.parse.urlsplit(url).port}"))
                continue  # nothing, or something else, on this port
            for kind in (Autodesk, Essentials):
                if kind.tool in tools:
                    return kind(url, rpc.connected())
            if tools & ESSENTIALS_TOOLS:
                raise NotConnected(SCRIPT_TOOL_OFF)
        if seen:
            said = "; ".join(seen)
            raise NotConnected(f"{NOT_FOUND} {said[:1].upper()}{said[1:]}{RESTART}.")
        raise NotConnected(NOT_FOUND)

    def describe(self) -> str:
        """One line: which server was found. NotConnected, in words, when none was."""
        return self.connect().describe()

    def run(self, script: str, read_only: bool = False, document: Optional[str] = None,
            timeout: float = CALL_S) -> Outcome:
        """Run `script` once, `run(_context)` and all. `document`, where the server can check it, is the
        document the script expects to be active. Every failure comes back worded, never raised."""
        script = plain_run(script)
        try:
            backend = self.connect()
        except NotConnected as e:
            return Outcome(False, str(e), "")
        backend.sent = False
        try:
            reply = backend.execute(script, read_only, document, timeout)
        except TRANSPORT_ERRORS as e:
            return self.failed(backend, e, timeout)
        return backend.outcome(reply)

    def is_autodesk(self) -> bool:
        """Whether the server found is Fusion's built-in one, whose tools are passed through."""
        try:
            return isinstance(self.connect(), Autodesk)
        except NotConnected:
            return False

    def tools(self) -> List[Dict[str, Any]]:
        """Autodesk's own tool list when that is the server found, else `TOOLS`."""
        if self.is_autodesk():
            listed = (self._forward("tools/list", {}, PROBE_REPLY_S).get("result") or {}).get("tools")
            if isinstance(listed, list):
                return listed
        return TOOLS

    def call_tool(self, name: str, arguments: Dict[str, Any], timeout: float = CALL_S) -> Dict[str, Any]:
        """The MCP tool result of Autodesk's tool `name`: on Autodesk's server, its own, the call
        passed through unchanged; on the others, `TOOLS`' behaviour (see the module's doc). Every
        failure is a result with `isError`, in this module's words; nothing is sent twice. Fusion is
        looked for once per call, so a Fusion that does not answer is waited on once."""
        try:
            backend = self.connect()
        except NotConnected as e:
            return tool_result(str(e), True)
        if isinstance(backend, Autodesk):
            reply = self._forward("tools/call", {"name": name, "arguments": arguments}, timeout)
            if "error" in reply:
                return tool_result(answered_error(Autodesk.label, reply["error"]), True)
            return reply.get("result") or tool_result(NO_RESULT, True)
        if name == READ:
            query = arguments.get("queryType", arguments.get("type"))
            query = query.lower() if isinstance(query, str) else ""
            documents, command = not query or "document" in query, not query or "command" in query
            if not (documents or command):
                return tool_result(NOT_AVAILABLE, True)
            return self._script(READ_SCRIPT.format(documents=documents, command=command), True, timeout)
        if name == UPDATE:
            return tool_result(NOT_AVAILABLE, True)
        if name != EXECUTE:
            return tool_result(f"Unknown tool {name!r}; this server has {', '.join(t['name'] for t in TOOLS)}.", True)
        script_object = arguments.get("object")
        script = script_object.get("script") if isinstance(script_object, dict) else None
        if arguments.get("featureType") != "script" or not isinstance(script, str):
            return tool_result('Pass featureType "script" and the script as object.script.', True)
        return self._script(script, script_object.get("readOnly") is True, timeout)

    def _script(self, script: str, read_only: bool, timeout: float) -> Dict[str, Any]:
        outcome = self.run(script, read_only, timeout=timeout)
        return tool_result(outcome.text, not outcome.ok)

    def _forward(self, method: str, params: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        """To Autodesk's built-in server, found already: one MCP request sent as it is and its
        JSON-RPC reply returned unchanged. A failure to reach it or read it comes back as a
        tool-error reply worded as `run` words it; nothing is sent twice."""
        backend = self.connect()
        assert isinstance(backend, Autodesk)
        backend.sent = False
        try:
            backend.connect()
            assert backend.rpc is not None
            backend.sending()
            return backend.rpc.call(method, params, timeout)
        except TRANSPORT_ERRORS as e:
            return mcp_reply(self.failed(backend, e, timeout).text, True)

    def failed(self, backend: Backend, error: BaseException, timeout: float) -> Outcome:
        """A call that did not go through, in words. The server found is kept after a timeout, so a
        busy Fusion is not looked for again; the next call looks again only when the server refused
        or dropped the connection, or is not there any more. Unanswered only if the script went
        out: it may be running. A failure before is not."""
        if isinstance(error, NotConnected) or refused(error) or dropped(error):
            self.backend = None
        unanswered = backend.sent and not isinstance(error, (NotConnected, urllib.error.HTTPError)) and silent(error)
        return Outcome(False, worded(error, backend, timeout), backend.name, unanswered, failure(error))


def failure(error: BaseException) -> str:
    """The exception as its type and repr, with its `reason` where it has one, to record."""
    reason = getattr(error, "reason", None)
    return (repr(error) + (f" reason={reason!r}" if reason is not None else ""))[:300]


def worded(error: BaseException, backend: Backend, timeout: float) -> str:
    """A failure to reach `backend` or to read its answer, fit to show as it is."""
    if isinstance(error, NotConnected):
        return str(error)
    if isinstance(error, urllib.error.HTTPError):
        try:
            body = error.read()[:2000].decode("utf-8", "replace")
        except OSError:
            body = ""
        return f"{backend.label} answered HTTP {error.code}: {body}"
    if isinstance(error, ValueError):
        return f"{backend.label} answered with something that is not JSON: {error}"
    if timed_out(error):
        return TIMED_OUT.format(timeout)
    if dropped(error):
        return DROPPED
    return f"{backend.label} could not be reached at {backend.where()}: {error}"


def silent(error: BaseException) -> bool:
    """Whether the server accepted the request and gave no answer: it timed out or closed."""
    return timed_out(error) or dropped(error)


def local_url(url: str) -> str:
    """`url` if it is http:// to this computer, by 127.0.0.1, localhost or [::1]; NotConnected if not."""
    try:
        parts = urllib.parse.urlsplit(url.strip())
        local = parts.scheme == "http" and parts.hostname in LOCAL_HOSTS and parts.port != 0
    except ValueError:  # a port that is not a number
        local = False
    if not local:
        raise NotConnected(BAD_URL)
    return url.strip()


def tool_names(reply: Dict[str, Any]) -> Set[str]:
    tools = (reply.get("result") or {}).get("tools") or []
    return {t.get("name") for t in tools if isinstance(t, dict)}
