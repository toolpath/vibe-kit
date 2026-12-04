"""The kit's one way into Fusion: finding the server, each backend's tool call and reply, the `run`
header Essentials accepts, and never sending a script twice. Fake servers on ephemeral ports stand in
for Fusion; nothing here reaches a real one."""

import contextlib
import http.server
import io
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import fusion_transport as ft  # noqa: E402

AUTODESK_TOOLS = ["fusion_mcp_execute", "fusion_mcp_read", "fusion_mcp_update"]
ESSENTIALS_TOOLS = ["sys_execute_script", "cam_get", "cam_get_status", "workspace_orient"]
TOKEN = "secret-token"
HANDLE = "session:ab12cd"


def free_port():
    """A port nothing listens on: bound, then let go."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Silent:
    """A port that accepts connections (the kernel's backlog) and never answers."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}/mcp"

    def close(self):
        self.sock.close()


def text_result(text, is_error=False):
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


class FakeServer:
    """An MCP server on an ephemeral port. It records every request and answers `tools/list` with
    `tools` and `tools/call` with `call(body)`'s result; `call` may also sleep or return "drop" to
    close the connection unanswered. `sse` answers as one server-sent event. `port` 0 is any free one."""

    def __init__(self, tools, call=None, sse=False, session="sid-1", port=0):
        self.tools, self.sse, self.session = tools, sse, session
        self.call = call or (lambda body: text_result("ok"))
        self.requests = []
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                server.requests.append((self.headers, body))
                method = body["method"]
                if "id" not in body:
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if method == "initialize":
                    result = {"protocolVersion": body["params"]["protocolVersion"], "capabilities": {}}
                elif method == "tools/list":
                    result = {"tools": [{"name": n, "inputSchema": {}} for n in server.tools]}
                else:
                    result = server.call(body)
                    if result == "drop":
                        self.close_connection = True
                        self.connection.shutdown(socket.SHUT_RDWR)
                        return
                reply = result if "error" in result else {"jsonrpc": "2.0", "id": body["id"], "result": result}
                reply["id"] = body["id"]
                data = json.dumps(reply).encode("utf-8")
                if server.sse:
                    data = b"event: message\r\ndata: " + data + b"\r\n\r\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream" if server.sse else "application/json")
                if server.session:
                    self.send_header("Mcp-Session-Id", server.session)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except OSError:
                    pass  # the client gave up waiting

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.server.handle_error = lambda *args: None  # a dropped connection is the point of some tests
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/mcp"
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def methods(self):
        return [body["method"] for _, body in self.requests]

    def calls(self):
        return [body["params"] for _, body in self.requests if body["method"] == "tools/call"]


def autodesk_call(body):
    script = body["params"]["arguments"]["object"]["script"]
    if "boom" in script:
        return text_result(json.dumps({"success": False, "error": "Traceback...\nValueError: boom"}))
    return text_result(json.dumps({"success": True, "message": "ok"}))


def essentials_call(body):
    script = body["params"]["arguments"]["script"]
    if "boom" in script:
        return text_result("Traceback (most recent call last):\nValueError: boom", True)
    return text_result("ok\n")


class Case(unittest.TestCase):
    def setUp(self):
        self.empty = tempfile.mkdtemp()  # a CAM Kit root with no records
        self.addCleanup(shutil.rmtree, self.empty)

    def server(self, tools, call=None, **kw):
        server = FakeServer(tools, call, **kw)
        self.addCleanup(server.close)
        return server

    def fusion(self, *urls, environ=None, root=None):
        return ft.Fusion(environ=environ or {}, urls=urls, camkit_root=root or self.empty)

    def silent(self):
        silent = Silent()
        self.addCleanup(silent.close)
        return silent

    def short_probes(self, reply_s=0.2):
        self.addCleanup(setattr, ft, "PROBE_REPLY_S", ft.PROBE_REPLY_S)
        ft.PROBE_REPLY_S = reply_s


class Detection(Case):
    def test_the_default_ports_in_order(self):
        self.assertEqual(ft.URLS, ("http://127.0.0.1:27182/mcp", "http://127.0.0.1:37182/mcp"))

    def test_by_tool_list(self):
        for tools, name in ((AUTODESK_TOOLS, "autodesk"), (ESSENTIALS_TOOLS, "essentials")):
            with self.subTest(name=name):
                server = self.server(tools)
                self.assertEqual(self.fusion(server.url).connect().name, name)
                self.assertEqual(server.methods(), ["initialize", "notifications/initialized", "tools/list"])

    def test_first_port_wins_and_a_refused_port_moves_on(self):
        first, second = self.server(ESSENTIALS_TOOLS), self.server(AUTODESK_TOOLS)
        self.assertEqual(self.fusion(first.url, second.url).connect().name, "essentials")
        self.assertEqual(second.methods(), [])
        refused = f"http://127.0.0.1:{free_port()}/mcp"
        self.assertEqual(self.fusion(refused, second.url).connect().name, "autodesk")

    def test_essentials_with_its_script_tool_off(self):
        server = self.server(["cam_get", "workspace_orient"])
        other = self.server(AUTODESK_TOOLS)
        outcome = self.fusion(server.url, other.url).run("print(1)")
        self.assertEqual(outcome, ft.Outcome(False, ft.SCRIPT_TOOL_OFF, ""))
        self.assertNotIn("tools/call", server.methods())

    def test_nothing_listening(self):
        outcome = self.fusion(f"http://127.0.0.1:{free_port()}/mcp").run("print(1)")
        self.assertEqual(outcome, ft.Outcome(False, ft.NOT_FOUND, ""))
        with self.assertRaises(ft.NotConnected):
            self.fusion().describe()

    def test_override(self):
        server = self.server(ESSENTIALS_TOOLS)
        fusion = self.fusion(environ={"TOOLPATH_FUSION": "essentials", "TOOLPATH_FUSION_URL": server.url})
        self.assertEqual(fusion.describe(), f"essentials: Fusion-Essentials at {server.url}, tool sys_execute_script")
        self.assertNotIn("tools/list", server.methods())  # stated, not detected
        # forced, even where another server would be detected first
        autodesk = self.server(AUTODESK_TOOLS)
        fusion = ft.Fusion({"TOOLPATH_FUSION": "essentials", "TOOLPATH_FUSION_URL": server.url}, [autodesk.url],
                           self.empty)
        self.assertEqual(fusion.run("print(1)", read_only=True).backend, "essentials")
        self.assertEqual(autodesk.methods(), [])

    def test_the_override_url_must_be_this_computer(self):
        for url in ("http://127.0.0.1:27182/mcp", "http://localhost:37182/mcp", "http://[::1]:27182/mcp",
                    "http://LOCALHOST:1/mcp", "http://127.0.0.1/mcp"):  # no port: 80, still this computer
            with self.subTest(url=url):
                self.assertEqual(ft.local_url(url), url)
        for url in ("http://127.0.0.1@evil.example/mcp", "http://127.0.0.1:27182@evil.example:80/",
                    "http://evil.example/127.0.0.1", "https://127.0.0.1:27182/mcp", "http://127.0.0.2:27182/mcp",
                    "http://127.1:27182/mcp", "http://0.0.0.0:27182/mcp", "http://[::ffff:127.0.0.1]:27182/mcp",
                    "http://127.0.0.1:port/mcp", "127.0.0.1:27182", "http://127.0.0.1\\@evil.example/", ""):
            with self.subTest(url=url):
                with self.assertRaisesRegex(ft.NotConnected, "^TOOLPATH_FUSION_URL must point at this computer"):
                    ft.local_url(url)
        outcome = self.fusion(environ={"TOOLPATH_FUSION": "autodesk",
                                       "TOOLPATH_FUSION_URL": "http://127.0.0.1@evil.example/mcp"}).run("x")
        self.assertEqual(outcome, ft.Outcome(False, ft.BAD_URL, ""))

    def test_a_port_that_accepts_and_never_answers_is_passed_over(self):
        self.short_probes()
        silent, autodesk = self.silent(), self.server(AUTODESK_TOOLS, autodesk_call)
        self.assertEqual(self.fusion(silent.url, autodesk.url).run("x"), ft.Outcome(True, "ok", "autodesk"))

    def test_with_nothing_usable_detection_is_bounded_and_says_what_it_saw(self):
        self.assertEqual((ft.PROBE_CONNECT_S, ft.PROBE_REPLY_S), (1, 5))
        self.short_probes()
        bridge, first, second = self.silent(), self.silent(), self.silent()
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        record(os.path.join(root, "runtime", "instances", "x.json"), pid=os.getpid(), port=bridge.port)
        start = time.monotonic()
        outcome = self.fusion(first.url, second.url, root=root).run("x")
        # one step each for the bridge and the two ports, well under a connect and a reply each
        self.assertLess(time.monotonic() - start, 3 * (ft.PROBE_CONNECT_S + ft.PROBE_REPLY_S))
        self.assertEqual(outcome, ft.Outcome(False, (
            f"{ft.NOT_FOUND} The Toolpath add-in on port {bridge.port} accepted the connection but did not answer; "
            f"port {first.port} accepted the connection but did not answer; port {second.port} accepted the "
            "connection but did not answer (Fusion may need a restart)."), ""))

    def test_a_forced_server_that_never_answers(self):
        self.short_probes()
        silent = self.silent()
        outcome = self.fusion(environ={"TOOLPATH_FUSION": "essentials", "TOOLPATH_FUSION_URL": silent.url}).run("x")
        self.assertEqual(outcome, ft.Outcome(False, f"Fusion-Essentials at {silent.url} accepted the connection but "
                                                    "did not answer (Fusion may need a restart).", ""))

    def test_an_unknown_override(self):
        outcome = self.fusion(environ={"TOOLPATH_FUSION": "maya"}).run("print(1)")
        self.assertEqual(outcome.text, ft.BAD_OVERRIDE.format("maya"))

    def test_detected_once_per_object(self):
        server = self.server(AUTODESK_TOOLS, autodesk_call)
        fusion = self.fusion(server.url)
        fusion.run("print(1)")
        fusion.run("print(2)")
        self.assertEqual(server.methods(), ["initialize", "notifications/initialized", "tools/list",
                                            "tools/call", "tools/call"])


class Backends(Case):
    def test_autodesk_arguments_and_outcomes(self):
        server = self.server(AUTODESK_TOOLS, autodesk_call)
        fusion = self.fusion(server.url)
        self.assertEqual(fusion.run("print(1)", read_only=True, document="bracket"),
                         ft.Outcome(True, "ok", "autodesk"))
        self.assertEqual(fusion.run("boom"), ft.Outcome(False, "Traceback...\nValueError: boom", "autodesk"))
        self.assertEqual(server.calls(), [
            {"name": "fusion_mcp_execute", "arguments": {"featureType": "script",
                                                         "object": {"script": "print(1)", "readOnly": True}}},
            {"name": "fusion_mcp_execute", "arguments": {"featureType": "script",
                                                         "object": {"script": "boom", "readOnly": False}}}])

    def test_autodesk_text_that_is_not_its_json_is_a_failure(self):
        server = self.server(AUTODESK_TOOLS, lambda body: text_result("Tool failed"))
        self.assertEqual(self.fusion(server.url).run("x"), ft.Outcome(False, "Tool failed", "autodesk"))

    def test_essentials_arguments_and_outcomes(self):
        server = self.server(ESSENTIALS_TOOLS, essentials_call)
        fusion = self.fusion(server.url)
        self.assertEqual(fusion.run("print(1)", read_only=True), ft.Outcome(True, "ok\n", "essentials"))
        self.assertEqual(fusion.run("boom", document="bracket v3"),
                         ft.Outcome(False, "Traceback (most recent call last):\nValueError: boom", "essentials"))
        self.assertEqual(server.calls(), [
            {"name": "sys_execute_script", "arguments": {"script": "print(1)", "read_only": True}},
            {"name": "sys_execute_script", "arguments": {"script": "boom", "read_only": False,
                                                         "expect_document": "bracket v3"}}])

    def test_a_server_error(self):
        error = {"error": {"code": -32602, "message": "Tool not found"}}
        for tools, label in ((AUTODESK_TOOLS, "Fusion's built-in MCP server"), (ESSENTIALS_TOOLS, "Fusion-Essentials")):
            with self.subTest(label=label):
                server = self.server(tools, lambda body: dict(error))
                outcome = self.fusion(server.url).run("x")
                self.assertFalse(outcome.ok)
                self.assertEqual(outcome.text, f"{label} answered with an error: " + json.dumps(error["error"]))

    def test_an_sse_framed_reply(self):
        server = self.server(ESSENTIALS_TOOLS, essentials_call, sse=True)
        self.assertEqual(self.fusion(server.url).run("print(1)"), ft.Outcome(True, "ok\n", "essentials"))

    def test_the_session_id_is_sent_back_and_a_missing_one_is_fine(self):
        server = self.server(AUTODESK_TOOLS, autodesk_call)
        self.fusion(server.url).run("x")
        self.assertEqual([h.get("Mcp-Session-Id") for h, _ in server.requests], [None, "sid-1", "sid-1", "sid-1"])
        bare = self.server(ESSENTIALS_TOOLS, essentials_call, session=None)
        self.assertTrue(self.fusion(bare.url).run("x").ok)

    def test_the_script_is_normalised_for_every_backend(self):
        script = "def run(_context: str):\n    print('ok')\n"
        for tools, call, read in ((AUTODESK_TOOLS, autodesk_call, lambda a: a["object"]["script"]),
                                  (ESSENTIALS_TOOLS, essentials_call, lambda a: a["script"])):
            server = self.server(tools, call)
            self.fusion(server.url).run(script)
            self.assertEqual(read(server.calls()[0]["arguments"]), "def run(_context):\n    print('ok')\n")


class NeverTwice(Case):
    def test_a_timeout_is_not_sent_again(self):
        def slow(body):
            time.sleep(0.6)
            return text_result("late")
        server = self.server(ESSENTIALS_TOOLS, slow)
        outcome = self.fusion(server.url).run("x", timeout=0.2)
        self.assertEqual(outcome._replace(error=""), ft.Outcome(False, ft.TIMED_OUT.format(0.2), "essentials", True))
        time.sleep(0.6)
        self.assertEqual(len(server.calls()), 1)

    def test_a_dropped_connection_reconnects_on_the_next_call_only(self):
        answers = iter(["drop", text_result("ok")])
        server = self.server(ESSENTIALS_TOOLS, lambda body: next(answers))
        fusion = self.fusion(server.url)
        outcome = fusion.run("x")
        self.assertEqual(outcome._replace(error=""), ft.Outcome(False, ft.DROPPED, "essentials", True))
        self.assertEqual(outcome.error, "RemoteDisconnected('Remote end closed connection without response')")
        self.assertEqual(server.methods(), ["initialize", "notifications/initialized", "tools/list", "tools/call"])
        self.assertEqual(fusion.run("x"), ft.Outcome(True, "ok", "essentials"))
        self.assertEqual(server.methods()[4:], ["initialize", "notifications/initialized", "tools/list", "tools/call"])

    def test_after_a_timeout_the_server_found_is_kept(self):
        def slow(body):
            time.sleep(0.6 if "slow" in body["params"]["arguments"]["script"] else 0)
            return text_result("ok")
        server = self.server(ESSENTIALS_TOOLS, slow)
        fusion = self.fusion(server.url)
        self.assertTrue(fusion.run("slow", timeout=0.2).unanswered)
        self.assertIsNotNone(fusion.backend)
        self.assertEqual(fusion.run("x"), ft.Outcome(True, "ok", "essentials"))
        self.assertEqual(server.methods(), ["initialize", "notifications/initialized", "tools/list",
                                            "tools/call", "tools/call"])

    def test_a_refused_connection_looks_again_on_the_next_call(self):
        server = FakeServer(ESSENTIALS_TOOLS, essentials_call)
        fusion = self.fusion(server.url)
        self.assertTrue(fusion.run("x").ok)
        server.close()
        outcome = fusion.run("x")
        self.assertEqual((outcome.ok, outcome.unanswered, fusion.backend), (False, False, None))
        self.assertEqual(fusion.run("x"), ft.Outcome(False, ft.NOT_FOUND, ""))

    def test_a_handshake_that_times_out_is_not_unanswered(self):
        self.short_probes()
        fusion = self.fusion()
        fusion.backend = ft.Essentials(self.silent().url)  # found before, connecting again
        outcome = fusion.run("x", timeout=0.2)
        self.assertEqual((outcome.ok, outcome.unanswered), (False, False))

    def test_the_timeout_message(self):
        self.assertEqual(ft.CALL_S, 180)
        self.assertEqual(ft.TIMED_OUT.format(ft.CALL_S),
                         "Fusion did not answer within 180 s. It may be busy or have a dialog open: ask the person "
                         "to check Fusion, and do not retry this call.")


class AutodeskTools(Case):
    def test_on_autodesks_server_calls_and_replies_pass_unchanged(self):
        answer = {"content": [{"type": "text", "text": "anything"}], "isError": True, "more": [1]}
        server = self.server(AUTODESK_TOOLS, lambda body: dict(answer))
        fusion = self.fusion(server.url)
        self.assertTrue(fusion.is_autodesk())
        arguments = {"featureType": "script", "object": {"script": "def run(_context: str):\n  pass\n"}}
        self.assertEqual(fusion.call_tool("fusion_mcp_execute", arguments), answer)
        self.assertEqual(fusion.call_tool("fusion_mcp_update", {"undo": 1}), answer)
        # the script as it was, no readOnly added
        self.assertEqual(server.calls(), [{"name": "fusion_mcp_execute", "arguments": arguments},
                                          {"name": "fusion_mcp_update", "arguments": {"undo": 1}}])
        self.assertEqual(fusion.tools(), [{"name": n, "inputSchema": {}} for n in AUTODESK_TOOLS])

    def test_a_failure_is_a_worded_tool_error_and_not_sent_again(self):
        server = self.server(AUTODESK_TOOLS, lambda body: "drop")
        fusion = self.fusion(server.url)
        self.assertEqual(fusion.call_tool("fusion_mcp_execute", {}), ft.tool_result(ft.DROPPED, True))
        self.assertEqual(len(server.calls()), 1)

    def test_on_other_servers_they_are_emulated(self):
        server = self.server(ESSENTIALS_TOOLS, essentials_call)
        fusion = self.fusion(server.url)
        self.assertFalse(fusion.is_autodesk())
        self.assertEqual(fusion.tools(), ft.TOOLS)
        self.assertEqual([t["name"] for t in ft.TOOLS], AUTODESK_TOOLS)
        self.assertEqual(fusion.call_tool("fusion_mcp_execute", {"featureType": "script",
                                                                 "object": {"script": "print(1)", "readOnly": True}}),
                         ft.tool_result("ok\n", False))
        self.assertEqual(fusion.call_tool("fusion_mcp_execute", {"featureType": "script", "object": {"script": "boom"}}),
                         ft.tool_result("Traceback (most recent call last):\nValueError: boom", True))
        self.assertEqual(server.calls(), [
            {"name": "sys_execute_script", "arguments": {"script": "print(1)", "read_only": True}},
            {"name": "sys_execute_script", "arguments": {"script": "boom", "read_only": False}}])
        self.assertEqual(fusion.call_tool("fusion_mcp_update", {}), ft.tool_result(ft.NOT_AVAILABLE, True))
        self.assertEqual(len(server.calls()), 2)

    def test_with_no_server_a_call_says_so(self):
        fusion = self.fusion(f"http://127.0.0.1:{free_port()}/mcp")
        self.assertFalse(fusion.is_autodesk())
        self.assertEqual(fusion.tools(), ft.TOOLS)
        self.assertEqual(fusion.call_tool("fusion_mcp_read", {}), ft.tool_result(ft.NOT_FOUND, True))

    def test_a_call_looks_for_fusion_once(self):
        server = self.server(["something_else"])
        fusion = self.fusion(server.url)
        for name in ("fusion_mcp_execute", "fusion_mcp_read"):
            arguments = {"featureType": "script", "object": {"script": "print(1)"}}
            self.assertEqual(fusion.call_tool(name, arguments), ft.tool_result(ft.NOT_FOUND, True))
        self.assertEqual(server.methods().count("initialize"), 2)  # one per call

    def test_an_autodesk_reply_with_no_result_is_a_tool_error(self):
        server = self.server(AUTODESK_TOOLS, lambda body: {})
        fusion = self.fusion(server.url)
        self.assertEqual(fusion.call_tool("fusion_mcp_execute", {}), ft.tool_result(ft.NO_RESULT, True))

    def test_the_not_found_sentence_names_each_server(self):
        for words in ("Preferences > General > API", "Fusion-Essentials add-in", "'Allow AI scripts'", "CAM Kit server"):
            self.assertIn(words, ft.NOT_FOUND)


class PlainRun(unittest.TestCase):
    def test_annotations_dropped(self):
        for header in ("def run(_context: str):", "def run(_context:str):", "def run( _context : str ) :",
                       "def run(_context: 'adsk.core.Base'):", "def run(_context: Dict[str, Any]):",
                       "def run(_context: str) -> None:", "def  run(_context: typing.Optional[str],):"):
            with self.subTest(header=header):
                script = f"import x\n\n{header}\n    print('a: b')\n"
                self.assertEqual(ft.plain_run(script), "import x\n\ndef run(_context):\n    print('a: b')\n")

    def test_the_rest_kept_byte_for_byte(self):
        script = "x = 1\r\n@decorated\r\ndef run(context: str):  # c\r\n    pass\r\n"
        self.assertEqual(ft.plain_run(script), "x = 1\r\n@decorated\r\ndef run(context):  # c\r\n    pass\r\n")

    def test_a_run_in_a_string_or_a_class_is_left_alone(self):
        text = 'S = """\ndef run(x: int):\n"""\n'
        self.assertEqual(ft.plain_run(text + "def run(_context: str):\n    pass\n"),
                         text + "def run(_context):\n    pass\n")
        for script in (text, "class A:\n    def run(context: str):\n        pass\n"):
            with self.subTest(script=script):
                self.assertEqual(ft.plain_run(script), script)

    def test_left_alone(self):
        for script in ("def run(_context):\n    pass\n", "def run(self, context: str):\n    pass\n",
                       "def run(_context: str = ''):\n    pass\n", "def runner(_context: str):\n    pass\n",
                       "def helper(x: int):\n    pass\n", "print('def run(x: int):')\n", "def run(\n",
                       "def run(_context: str):\n    print('unclosed\n"):
            with self.subTest(script=script):
                self.assertEqual(ft.plain_run(script), script)

    def test_only_run_changes(self):
        script = "def helper(x: int) -> int:\n    return x\n\ndef run(_context: str):\n    helper(1)\n"
        self.assertEqual(ft.plain_run(script),
                         "def helper(x: int) -> int:\n    return x\n\ndef run(_context):\n    helper(1)\n")


# ---- the CAM Kit bridge (ported from its own client's tests) ----

def record(path, **fields):
    row = {"instance_uuid": os.path.basename(path)[:-5], "pid": 101, "port": 1, "token": TOKEN,
           "protocol": {"major": 1, "minor": 0}, "addin_version": "1", "fusion_build": "2706",
           "started_at": "2026-12-02T10:00:00Z", **fields}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(row, f)


def tool_reply(body, is_error=False):
    return text_result(json.dumps(body), is_error)


class FakeBridge:
    """The bridge's `/camkit/hello` and `/mcp` on an ephemeral port: it records every request and
    answers `kit_context` and `kit_python` with what the test sets. Its hello names the instance
    the record `x.json` names, unless the test sets another body or a redirect."""

    def __init__(self):
        self.requests = []
        self.version = ft.BRIDGE_PROTOCOL
        self.hello = json.dumps({"protocol": {"major": 1, "minor": 0}, "instance_uuid": "x",
                                 "capabilities": ["kit_python"]}).encode("utf-8")
        self.redirect = None
        self.delay = 0
        self.context_delay = 0
        self.context = tool_reply({"document": {"session_handle": HANDLE, "name": "bracket v3"}})
        self.python = tool_reply({"stdout": "ok\n", "stderr": "", "output_dropped_bytes": 0})
        bridge = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                bridge.requests.append((self.headers, {"method": "GET " + self.path}))
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    return self.answer(401, {"error": "unauthorized"})
                if bridge.redirect:
                    return self.moved()
                self.send_response(200 if self.path == ft.HELLO_PATH else 404)
                self.send_header("Content-Length", str(len(bridge.hello)))
                self.end_headers()
                self.wfile.write(bridge.hello)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                bridge.requests.append((self.headers, body))
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    return self.answer(401, {"error": "unauthorized"})
                if body["method"] == "initialize":
                    return self.answer(200, {"jsonrpc": "2.0", "id": body["id"], "result": {
                        "protocolVersion": bridge.version, "capabilities": {}}}, {"Mcp-Session-Id": "sid-1"})
                if bridge.redirect:
                    return self.moved()
                if self.headers.get("Mcp-Session-Id") != "sid-1":
                    return self.answer(400, {"error": "no session"})
                name = body["params"]["name"]
                time.sleep(bridge.delay if name == "kit_python" else bridge.context_delay)
                result = bridge.context if name == "kit_context" else bridge.python
                self.answer(200, {"jsonrpc": "2.0", "id": body["id"], "result": result})

            def moved(self):
                self.send_response(307)
                self.send_header("Location", bridge.redirect)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def answer(self, status, body, headers=None):
                data = json.dumps(body).encode("utf-8")
                self.send_response(status)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except OSError:
                    pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def calls(self):
        return [body for _, body in self.requests if body["method"] == "tools/call"]

    def methods(self):
        return [body["method"] for _, body in self.requests]


class KitRoot(unittest.TestCase):
    def test_camkit_home_wins(self):
        self.assertEqual(ft.kit_root({"CAMKIT_HOME": "/k"}, "darwin", "/h"), "/k")

    def test_per_os(self):
        self.assertEqual(ft.kit_root({}, "darwin", "/h"),
                         os.path.join("/h", "Library", "Application Support", "Toolpath", "CAMKit"))
        self.assertEqual(ft.kit_root({"LOCALAPPDATA": "/l"}, "win32", "/h"), os.path.join("/l", "Toolpath", "CAMKit"))
        self.assertEqual(ft.kit_root({}, "win32", "/h"), os.path.join("/h", "AppData", "Local", "Toolpath", "CAMKit"))
        self.assertEqual(ft.kit_root({"XDG_DATA_HOME": "/x"}, "linux", "/h"), os.path.join("/x", "toolpath-camkit"))
        self.assertEqual(ft.kit_root({}, "linux", "/h"), os.path.join("/h", ".local", "share", "toolpath-camkit"))


class BridgeRecord(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)
        self.folder = os.path.join(self.root, "runtime", "instances")

    def test_no_folder(self):
        self.assertIsNone(ft.bridge_record(self.root, alive=lambda pid: True))

    def test_a_dead_process_is_skipped_and_its_record_kept(self):
        record(os.path.join(self.folder, "a.json"), pid=7)
        self.assertIsNone(ft.bridge_record(self.root, alive=lambda pid: pid != 7))
        self.assertTrue(os.path.exists(os.path.join(self.folder, "a.json")))

    def test_the_newest_live_record(self):
        record(os.path.join(self.folder, "a.json"), port=1, started_at="2026-12-02T09:00:00Z")
        record(os.path.join(self.folder, "b.json"), port=2, started_at="2026-12-02T11:00:00Z")
        record(os.path.join(self.folder, "c.json"), port=3, pid=9, started_at="2026-12-02T12:00:00Z")
        self.assertEqual(ft.bridge_record(self.root, alive=lambda pid: pid != 9)["port"], 2)

    def test_malformed_files_are_ignored(self):
        os.makedirs(self.folder)
        with open(os.path.join(self.folder, "bad.json"), "w") as f:
            f.write("{not json")
        record(os.path.join(self.folder, "nopid.json"), pid="101")
        record(os.path.join(self.folder, "good.json"), port=5)
        self.assertEqual(ft.bridge_record(self.root, alive=lambda pid: True)["port"], 5)


class AgainstAFakeBridge(unittest.TestCase):
    def setUp(self):
        self.bridge = FakeBridge()
        self.addCleanup(self.bridge.close)
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)
        # this process's own pid: alive
        record(os.path.join(self.root, "runtime", "instances", "x.json"), pid=os.getpid(), port=self.bridge.port)
        self.fusion = self.make()

    def make(self, *urls, environ=None):
        return ft.Fusion(environ=environ or {}, urls=urls, camkit_root=self.root)

    def run_script(self, script="def run(_context: str):\n    print('ok')\n", read_only=False, document=None):
        outcome = self.fusion.run(script, read_only, document)
        return outcome.text, outcome.ok

    def failure(self, body):
        self.bridge.python = tool_reply(body, True)
        return self.run_script()

    def test_a_live_bridge_comes_before_the_ports(self):
        other = FakeServer(AUTODESK_TOOLS)
        self.addCleanup(other.close)
        fusion = self.make(other.url)
        self.assertEqual(fusion.run("print(1)", True).backend, "camkit")
        self.assertEqual(other.methods(), [])
        self.assertEqual(fusion.describe(),
                         f"camkit: The Toolpath add-in at http://127.0.0.1:{self.bridge.port}/mcp, tool kit_python")

    def test_a_bridge_that_fails_its_hello_falls_through(self):
        self.bridge.hello = b"<html>not the add-in</html>"
        other = FakeServer(AUTODESK_TOOLS, autodesk_call)
        self.addCleanup(other.close)
        self.assertEqual(self.make(other.url).run("print(1)").backend, "autodesk")
        self.assertEqual(self.bridge.methods(), ["GET /camkit/hello"])

    def test_forced_camkit_with_no_bridge(self):
        empty = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, empty)
        fusion = ft.Fusion({"TOOLPATH_FUSION": "camkit"}, (), empty)
        self.assertEqual(fusion.run("print(1)"), ft.Outcome(False, ft.NOT_RUNNING, ""))

    def test_token_and_session_are_sent_without_origin(self):
        self.assertEqual(self.run_script(read_only=True), ("ok", True))
        (hello_headers, _), (init_headers, init), (headers, _) = self.bridge.requests
        self.assertEqual(init["params"], {"protocolVersion": "2025-03-26", "capabilities": {},
                                          "clientInfo": {"name": "toolpath-vibe-kit", "version": "1"}})
        for h in (hello_headers, init_headers, headers):
            self.assertEqual(h["Authorization"], f"Bearer {TOKEN}")
            self.assertNotIn("Origin", h)
        self.assertEqual(headers["Mcp-Session-Id"], "sid-1")
        self.assertNotIn("notifications/initialized", self.bridge.methods())

    def test_hello_once_per_connect_before_initialize(self):
        self.run_script(read_only=True)
        self.run_script(read_only=True)
        self.assertEqual(self.bridge.methods(), ["GET /camkit/hello", "initialize", "tools/call", "tools/call"])

    def test_a_redirect_from_mcp_is_not_followed(self):
        self.fusion.connect()
        self.bridge.redirect = f"http://127.0.0.1:{self.bridge.port}/elsewhere"
        self.bridge.requests.clear()
        self.assertEqual(self.run_script(read_only=True), (ft.SOMETHING_ELSE, False))
        self.assertEqual(self.bridge.methods(), ["tools/call"])

    def test_forced_camkit_with_another_protocol_version(self):
        self.bridge.version = "2024-11-05"
        self.fusion = self.make(environ={"TOOLPATH_FUSION": "camkit"})
        self.assertEqual(self.run_script(), (ft.OTHER_PROTOCOL, False))

    def test_a_read_script(self):
        self.assertEqual(self.run_script(read_only=True, document="ignored"), ("ok", True))
        [call] = self.bridge.calls()
        self.assertEqual(call["params"]["name"], "kit_python")
        self.assertEqual(call["params"]["arguments"], {"code": "def run(_context):\n    print('ok')\n" + ft.TRAILER,
                                                       "mode": "read", "timeout_s": 150})

    def test_a_write_names_the_document_read_just_before(self):
        self.assertEqual(self.run_script(), ("ok", True))
        context, python = self.bridge.calls()
        self.assertEqual(context["params"], {"name": "kit_context", "arguments": {}})
        self.assertEqual(python["params"]["arguments"]["mode"], "write")
        self.assertEqual(python["params"]["arguments"]["expect_document"], HANDLE)

    def test_the_trailer_runs_run_and_a_script_without_run_still_runs(self):
        printed = []
        for script in ("def run(_context):\n    print(f'in run {_context!r}')", "print('top')"):
            self.run_script(script, read_only=True)
            code = self.bridge.calls()[-1]["params"]["arguments"]["code"]
            self.assertTrue(code.startswith(script))
            namespace = {"__name__": "__kit_python__", "print": printed.append}
            exec(compile(code, "<kit_python>", "exec"), namespace)
        self.assertEqual(printed, ["in run ''", "top"])

    def test_the_trailer_prints_the_full_traceback_and_raises_again(self):
        script = "def helper():\n    raise KeyError('x')\n\ndef run(_context):\n    helper()\n"
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(KeyError):
            exec(compile(script + ft.TRAILER, "<kit_python>", "exec"), {"__name__": "__kit_python__"})
        self.assertTrue(err.getvalue().startswith("Traceback (most recent call last):"))
        self.assertIn("line 5, in run", err.getvalue())

    def test_a_python_error_puts_the_full_traceback_first_once(self):
        full = ("Traceback (most recent call last):\n  File \"/kit/tp_import/x.py\", line 9, in f\n"
                "    d['x']\nKeyError: 'x'\n")
        trimmed = "Traceback (your code):\n  line 5, in run\nKeyError: 'x'"
        body = {"error": "KeyError: 'x'", "code": "python_error", "stdout": "before\n", "stderr": full,
                "python_error": {"traceback": trimmed}}
        self.assertEqual(self.failure(body), ("before\nstderr:\n" + full.rstrip("\n"), False))

    def test_each_failure(self):
        tb = "Traceback (your code):\n  line 2, in run\nValueError: no"
        cases = [
            ({"error": "ValueError: no", "code": "python_error", "stdout": "before\n", "python_error": {"traceback": tb}},
             "before\n" + tb),
            ({"error": "ran past", "code": "python_timeout", "stdout": ""}, ft.RAN_TOO_LONG),
            ({"error": "Fusion has the command 'Edit' open. Nothing ran.", "code": "command_dialog_open"},
             "Fusion has the command 'Edit' open. Nothing ran."),
            ({"note": "moved", "blocked_by": ["active_document_changed"]}, ft.DOCUMENT_CHANGED),
            ({"error": "changed", "code": "read_mode_violation", "stdout": "did it\n"}, "did it\n" + ft.READ_ONLY_CHANGED),
            ({"error": "result could not be returned", "code": "result_not_jsonable"},
             "result could not be returned [result_not_jsonable]"),
        ]
        for body, text in cases:
            with self.subTest(code=body.get("code")):
                self.assertEqual(self.failure(body), (text, False))

    def no_document(self, python):
        self.bridge.context = tool_reply({"error": ft.NO_DOCUMENT, "code": "no_active_design"}, True)
        self.bridge.python = python
        outcome = self.run_script()
        context, call = self.bridge.calls()
        self.assertEqual(context["params"]["name"], "kit_context")
        self.assertEqual(call["params"]["arguments"]["mode"], "read")
        self.assertNotIn("expect_document", call["params"]["arguments"])
        return outcome

    def test_no_document_open_a_script_that_opens_one_succeeds(self):
        opened = tool_reply({"error": "changed", "code": "read_mode_violation", "stdout": "bracket v1\n"}, True)
        self.assertEqual(self.no_document(opened), ("bracket v1", True))

    def test_no_document_open_an_error_is_reported(self):
        failed = tool_reply({"error": "boom", "code": "python_error", "python_error": {"traceback": "Boom"}}, True)
        self.assertEqual(self.no_document(failed), ("Boom", False))

    def test_an_open_document_that_is_not_a_design_is_refused(self):
        self.bridge.context = tool_reply({"error": "No active design. Open a design in Fusion.",
                                          "code": "no_active_design"}, True)
        self.assertEqual(self.run_script(), ("No active design. Open a design in Fusion. [no_active_design]", False))
        self.assertEqual([c["params"]["name"] for c in self.bridge.calls()], ["kit_context"])

    def test_a_wrong_token_is_401(self):
        self.fusion = self.make(environ={"TOOLPATH_FUSION": "camkit"})
        record(os.path.join(self.root, "runtime", "instances", "x.json"), pid=os.getpid(), port=self.bridge.port,
               token="stale")
        text, ok = self.run_script(read_only=True)
        self.assertFalse(ok)
        self.assertTrue(text.startswith("The Toolpath add-in answered HTTP 401: "), text)

    def test_a_timeout_is_not_sent_again(self):
        self.bridge.delay = 0.6
        outcome = self.fusion.run("print(1)", True, timeout=0.2)
        self.assertEqual(outcome._replace(error=""), ft.Outcome(False, ft.TIMED_OUT.format(0.2), "camkit", True))
        time.sleep(0.6)
        self.assertEqual(len(self.bridge.calls()), 1)


    def test_a_timeout_reading_the_document_is_not_unanswered(self):
        self.bridge.context_delay = 0.6
        outcome = self.fusion.run("print(1)", timeout=0.2)
        self.assertEqual(outcome._replace(error=""), ft.Outcome(False, ft.TIMED_OUT.format(0.2), "camkit", False))
        self.assertEqual([c["params"]["name"] for c in self.bridge.calls()], ["kit_context"])


class BridgeServerError(unittest.TestCase):
    def test_a_json_rpc_error_is_worded(self):
        backend = ft.Camkit("/nowhere")
        outcome = backend.outcome({"error": {"code": -1, "message": "no"}})
        self.assertEqual(outcome, ft.Outcome(False, 'The Toolpath add-in answered with an error: '
                                                    '{"code": -1, "message": "no"}', "camkit"))


class FailureRecord(unittest.TestCase):
    def test_the_exception_and_its_reason_trimmed(self):
        refused = urllib.error.URLError(ConnectionRefusedError(61, "Connection refused"))
        self.assertEqual(ft.failure(refused), "URLError(ConnectionRefusedError(61, 'Connection refused')) "
                                              "reason=ConnectionRefusedError(61, 'Connection refused')")
        self.assertEqual(len(ft.failure(OSError("x" * 500))), 300)


if __name__ == "__main__":
    unittest.main()
