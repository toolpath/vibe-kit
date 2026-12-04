"""The stdio MCP server an agent gets: Autodesk's own tools passed through unchanged when that is the
server found; otherwise its `fusion_mcp_execute`, the same name and inputs, run through
`fusion_transport`, and `fusion_mcp_read` (documents, active command) and `fusion_mcp_update` by name.
It starts with or without Fusion."""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import fusion_mcp  # noqa: E402
import fusion_transport  # noqa: E402
from tests.test_fusion_transport import AUTODESK_TOOLS, FakeServer, free_port  # noqa: E402

SCHEMA = {"type": "object", "properties": {
    "featureType": {"type": "string", "enum": ["script"]},
    "object": {"type": "object", "properties": {"script": {"type": "string"}, "readOnly": {"type": "boolean"}},
               "required": ["script"]}},
    "required": ["featureType", "object"]}


def request(method, params=None, id=1):
    return {"jsonrpc": "2.0", "id": id, "method": method, **({"params": params} if params is not None else {})}


def script_call(script="def run(_context: str):\n    print(1)\n", **extra):
    return request("tools/call", {"name": "fusion_mcp_execute",
                                  "arguments": {"featureType": "script", "object": {"script": script, **extra}}})


class FakeFusion(fusion_transport.Fusion):
    """`fusion_transport.Fusion` on a server other than Autodesk's: each script run recorded, one
    outcome given."""

    def __init__(self, outcome=fusion_transport.Outcome(True, "printed", "essentials")):
        self.outcome = outcome
        self.calls = []

    def connect(self):
        return types.SimpleNamespace(name="essentials")

    def run(self, script, read_only=False, document=None, timeout=fusion_transport.CALL_S):
        self.calls.append((script, read_only))
        return self.outcome


class Handle(unittest.TestCase):
    def setUp(self):
        self.fusion = FakeFusion()
        self.calls = self.fusion.calls

    def handle(self, message):
        return fusion_mcp.handle(message, self.fusion)

    def test_initialize(self):
        for asked, answered in (("2025-03-26", "2025-03-26"), ("2024-11-05", "2024-11-05"), ("2099-01-01", "2025-06-18")):
            result = self.handle(request("initialize", {"protocolVersion": asked}))["result"]
            self.assertEqual(result["protocolVersion"], answered)
            self.assertEqual(result["capabilities"], {"tools": {}})
            self.assertEqual(result["serverInfo"]["name"], "fusion")

    def test_tools_list(self):
        tool, read, update = self.handle(request("tools/list"))["result"]["tools"]
        self.assertEqual(tool["name"], "fusion_mcp_execute")
        self.assertEqual(tool["inputSchema"], SCHEMA)
        self.assertIn("`def run(_context):`", tool["description"])
        self.assertEqual((read["name"], update["name"]), ("fusion_mcp_read", "fusion_mcp_update"))

    def test_an_unknown_tool(self):
        result = self.handle(request("tools/call", {"name": "other", "arguments": None}))["result"]
        self.assertEqual(result, fusion_transport.tool_result(
            "Unknown tool 'other'; this server has fusion_mcp_execute, fusion_mcp_read, fusion_mcp_update.", True))

    def read(self, arguments):
        self.calls.clear()
        return self.handle(request("tools/call", {"name": "fusion_mcp_read", "arguments": arguments}))["result"]

    def run_read_script(self, script):
        """The read script against a stand-in Fusion: two documents, the second active, a dialog open."""
        docs = [types.SimpleNamespace(name="bracket v3"), types.SimpleNamespace(name="plate v1")]
        app = types.SimpleNamespace(
            documents=types.SimpleNamespace(count=2, item=docs.__getitem__), activeDocument=docs[1],
            userInterface=types.SimpleNamespace(activeCommand="EditOperationCommand"))
        core = types.SimpleNamespace(Application=types.SimpleNamespace(get=lambda: app))
        out = io.StringIO()
        with mock.patch.dict(sys.modules, {"adsk": types.SimpleNamespace(core=core), "adsk.core": core}), \
                contextlib.redirect_stdout(out):
            namespace = {}
            exec(compile(script, "<script>", "exec"), namespace)
            namespace["run"]("")
        return json.loads(out.getvalue())

    def test_read_documents_and_the_active_command(self):
        documents = [{"name": "bracket v3", "active": False}, {"name": "plate v1", "active": True}]
        cases = [({"queryType": "activeCommand"}, {"activeCommand": "EditOperationCommand"}),
                 ({"queryType": "documents"}, {"documents": documents}),
                 ({"type": "openDocuments"}, {"documents": documents}),
                 ({}, {"documents": documents, "activeCommand": "EditOperationCommand"})]
        for arguments, found in cases:
            with self.subTest(arguments=arguments):
                self.assertEqual(self.read(arguments), {"content": [{"type": "text", "text": "printed"}],
                                                        "isError": False})
                [(script, read_only)] = self.calls
                self.assertIs(read_only, True)
                self.assertEqual(self.run_read_script(script), found)

    def test_a_screenshot_and_undo_are_not_available(self):
        for name, arguments in (("fusion_mcp_read", {"queryType": "screenshot"}), ("fusion_mcp_update", {"undo": 1})):
            with self.subTest(name=name):
                self.calls.clear()
                result = self.handle(request("tools/call", {"name": name, "arguments": arguments}))["result"]
                self.assertEqual(result, fusion_transport.tool_result(fusion_transport.NOT_AVAILABLE, True))
                self.assertEqual(self.calls, [])

    def test_tools_call(self):
        reply = self.handle(script_call(readOnly=True))
        self.assertEqual(reply, {"jsonrpc": "2.0", "id": 1, "result": {
            "content": [{"type": "text", "text": "printed"}], "isError": False}})
        self.handle(script_call("print(2)"))
        self.assertEqual(self.calls, [("def run(_context: str):\n    print(1)\n", True), ("print(2)", False)])

    def test_a_failure_is_a_tool_error_in_the_transports_words(self):
        self.fusion.outcome = fusion_transport.Outcome(False, "Traceback ...\nNameError: x", "camkit")
        result = self.handle(script_call())["result"]
        self.assertEqual(result, fusion_transport.tool_result("Traceback ...\nNameError: x", True))

    def test_an_unanswered_call_says_so_and_is_sent_once(self):
        said = fusion_transport.TIMED_OUT.format(fusion_transport.CALL_S)
        self.fusion.outcome = fusion_transport.Outcome(False, said, "autodesk", unanswered=True)
        result = self.handle(script_call())["result"]
        self.assertEqual(result, fusion_transport.tool_result(said, True))
        self.assertIn("do not retry this call", result["content"][0]["text"])
        self.assertEqual(len(self.calls), 1)

    def test_a_call_without_a_script_is_a_tool_error(self):
        result = self.handle(request("tools/call", {"name": "fusion_mcp_execute", "arguments": {"featureType": "x"}}))
        self.assertTrue(result["result"]["isError"])
        self.assertEqual(self.calls, [])

    def test_notifications_get_no_reply(self):
        self.assertIsNone(self.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertIsNone(self.handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {}}))

    def test_ping_and_unknown_methods(self):
        self.assertEqual(self.handle(request("ping"))["result"], {})
        self.assertEqual(self.handle(request("resources/list", id=7))["error"]["code"], -32601)

    def test_serve_writes_one_json_line_per_reply(self):
        out = io.StringIO()
        lines = [json.dumps(request("ping")), "", json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                 "{bad", json.dumps(script_call())]
        self.assertEqual(fusion_mcp.serve(io.StringIO("\n".join(lines) + "\n"), out, self.fusion), 0)
        replies = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([r.get("id") for r in replies], [1, None, 1])
        self.assertEqual(replies[1]["error"]["code"], -32700)


class Autodesk(unittest.TestCase):
    """With Fusion's built-in server found (a fake one on an ephemeral port), the list and every call
    pass through unchanged."""

    def setUp(self):
        self.answer = {"content": [{"type": "text", "text": '{"success": true, "output": "1"}'}], "isError": False,
                       "extra": {"kept": True}}
        self.server = FakeServer(AUTODESK_TOOLS, lambda body: self.answer if self.answer == "drop" else dict(self.answer))
        self.addCleanup(self.server.close)
        self.fusion = fusion_transport.Fusion(environ={}, urls=[self.server.url], camkit_root=tempfile.mkdtemp())

    def handle(self, message):
        return fusion_mcp.handle(message, self.fusion)

    def test_the_tool_list_is_autodesks(self):
        reply = self.handle(request("tools/list", {}, id=3))
        self.assertEqual(reply, {"jsonrpc": "2.0", "id": 3, "result": {
            "tools": [{"name": n, "inputSchema": {}} for n in AUTODESK_TOOLS]}})

    def test_every_call_is_passed_through_once_and_its_result_returned_unchanged(self):
        calls = [script_call(readOnly=True)["params"],  # the annotation is not stripped
                 {"name": "fusion_mcp_execute", "arguments": {"featureType": "document", "object": {"save": 1}}},
                 {"name": "fusion_mcp_read", "arguments": {"queryType": "screenshot"}},
                 {"name": "fusion_mcp_update", "arguments": {"undo": 1}}]
        for params in calls:
            self.assertEqual(self.handle(request("tools/call", params, id=5)),
                             {"jsonrpc": "2.0", "id": 5, "result": self.answer})
        self.assertEqual(self.server.calls(), calls)

    def test_an_error_is_a_tool_error_in_the_transports_words(self):
        self.answer = {"error": {"code": -32602, "message": "Tool not found"}}
        self.assertEqual(self.handle(script_call()), {"jsonrpc": "2.0", "id": 1, "result": fusion_transport.tool_result(
            "Fusion's built-in MCP server answered with an error: " + json.dumps(self.answer["error"]), True)})

    def test_an_unanswered_call_says_so_and_is_sent_once(self):
        self.answer = "drop"
        result = self.handle(script_call())["result"]
        self.assertEqual(result, fusion_transport.tool_result(fusion_transport.DROPPED, True))
        self.assertEqual(len(self.server.calls()), 1)


class NoFusion(unittest.TestCase):
    def test_the_server_starts_and_a_call_says_fusion_is_not_there_then_looks_again(self):
        """Nothing on the port at first: `initialize` succeeds, the emulated tools are listed, and a
        call is a tool error in the transport's words. Once Autodesk's server answers there, the
        next call finds it."""
        port = free_port()
        fusion = fusion_transport.Fusion(environ={}, urls=[f"http://127.0.0.1:{port}/mcp"],
                                         camkit_root=tempfile.mkdtemp())
        out = io.StringIO()
        lines = [request("initialize", {"protocolVersion": "2025-06-18"}), request("tools/list", id=2),
                 script_call(), request("ping", id=4)]
        self.assertEqual(fusion_mcp.serve(io.StringIO("".join(json.dumps(m) + "\n" for m in lines)), out, fusion), 0)
        replies = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 1, 4])
        self.assertEqual(replies[0]["result"]["serverInfo"], fusion_mcp.SERVER_INFO)
        self.assertEqual(replies[1]["result"], {"tools": fusion_transport.TOOLS})
        self.assertEqual(replies[2]["result"], fusion_transport.tool_result(fusion_transport.NOT_FOUND, True))
        server = FakeServer(AUTODESK_TOOLS, lambda body: {"content": [{"type": "text", "text": "ran"}], "isError": False},
                            port=port)
        self.addCleanup(server.close)
        self.assertEqual(fusion_mcp.handle(script_call(), fusion)["result"]["content"][0]["text"], "ran")


class AsAProcess(unittest.TestCase):
    def test_no_fusion_connection_and_only_json_on_stdout(self):
        """The script itself, as Claude Code runs it, told to use a CAM Kit server that is not running
        (so nothing is sent to any port): it starts, lists its tools, answers a call with the
        transport's sentence as a tool error, exits 0 at the end of its input, and stdout holds
        nothing but the replies."""
        lines = [request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}}),
                 {"jsonrpc": "2.0", "method": "notifications/initialized"}, request("tools/list", id=2),
                 script_call()]
        with tempfile.TemporaryDirectory() as home:
            done = subprocess.run(
                [sys.executable, os.path.join(ROOT, "fusion_mcp.py")], cwd=home, timeout=30,
                input="".join(json.dumps(m) + "\n" for m in lines), capture_output=True, text=True,
                env={**os.environ, "CAMKIT_HOME": home, "TOOLPATH_FUSION": "camkit"})
        replies = [json.loads(line) for line in done.stdout.splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 1])
        self.assertIn("result", replies[0])
        self.assertEqual([t["name"] for t in replies[1]["result"]["tools"]], AUTODESK_TOOLS)
        self.assertEqual(replies[2]["result"], fusion_transport.tool_result(fusion_transport.NOT_RUNNING, True))
        self.assertEqual(done.returncode, 0)


class Plugin(unittest.TestCase):
    def test_the_plugins_fusion_server_is_this_helper(self):
        with open(os.path.join(ROOT, ".mcp.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"mcpServers": {"fusion": {
                "command": "python3", "args": ["-B", "${CLAUDE_PLUGIN_ROOT}/fusion_mcp.py"]}}})

    def test_the_kits_commands_write_no_bytecode_into_the_kit(self):
        """Run from a plugin's cache, the entry scripts leave no __pycache__ beside the kit's modules."""
        with tempfile.TemporaryDirectory() as tmp:
            kit = os.path.join(tmp, "kit")
            shutil.copytree(ROOT, kit, ignore=shutil.ignore_patterns(
                ".git", "__pycache__", "tests", "docs", "addin", "fusion_tests", "devtools"))
            env = {k: v for k, v in os.environ.items() if k not in ("PYTHONDONTWRITEBYTECODE", "PYTHONPATH")}
            for script in ("fusion_run.py", os.path.join("engine", "toolpath.py"), "verify_report.py"):
                subprocess.run([sys.executable, os.path.join(kit, script), "--help"], cwd=tmp, env=env,
                               capture_output=True, timeout=60)
            self.assertEqual([d for d, _, _ in os.walk(kit) if os.path.basename(d) == "__pycache__"], [])


if __name__ == "__main__":
    unittest.main()
