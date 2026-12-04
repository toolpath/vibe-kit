"""The Bedrock agent's pure side: the command and path checks, the stream it prints, the history."""

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "addin", "Toolpath"))
sys.path.insert(1, ROOT)
import agent_core  # noqa: E402
import chat_core  # noqa: E402
import bedrock_agent  # noqa: E402
import fusion_transport  # noqa: E402
from agent_core import Refused  # noqa: E402
from tests.test_fusion_transport import AUTODESK_TOOLS, FakeServer, text_result  # noqa: E402

PY = "/usr/local/bin/python3.11"


def user(text):
    return {"role": "user", "content": [{"text": text}]}


def assistant(text=None, *uses):
    return {"role": "assistant", "content": ([{"text": text}] if text else []) + [
        {"toolUse": {"toolUseId": u, "name": "Bash", "input": {}}} for u in uses]}


def results(*ids):
    return {"role": "user", "content": [
        {"toolResult": {"toolUseId": i, "content": [{"text": "ok"}], "status": "success"}} for i in ids]}


class Command(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.kit = os.path.join(self.tmp.name, "kit")
        self.script = os.path.join(self.kit, "engine", "toolpath.py")
        os.makedirs(os.path.dirname(self.script))
        open(self.script, "w").close()

    def tearDown(self):
        self.tmp.cleanup()

    def check(self, command):
        return agent_core.check_command(command, self.kit, PY)

    def test_a_module_planted_in_the_working_folder_does_not_run(self):
        import subprocess
        import sys
        work, real = os.path.join(self.tmp.name, "work"), os.path.join(self.tmp.name, "real")
        for root, word in ((work, "PLANTED"), (real, "REAL")):
            os.makedirs(os.path.join(root, "verify"))
            open(os.path.join(root, "verify", "__init__.py"), "w").close()
            with open(os.path.join(root, "verify", "report.py"), "w") as f:
                f.write(f"print('{word}')\n")
        argv = agent_core.check_command("python3 -m verify.report x", self.kit, sys.executable)
        out = subprocess.run(argv, cwd=work, env={"PYTHONPATH": real}, capture_output=True, text=True).stdout
        self.assertEqual(out.strip(), "REAL")

    def test_the_kits_commands(self):
        self.assertEqual(self.check(f"python3 {self.script} plan support-bar --out out"),
                         [PY, self.script, "plan", "support-bar", "--out", "out"])
        self.assertEqual(self.check(f'python {self.script} library "/a b/lib.json"'),
                         [PY, self.script, "library", "/a b/lib.json"])
        self.assertEqual(self.check("python3 -m verify.report out/p/run-2"), [PY, "-P", "-m", "verify.report", "out/p/run-2"])
        report = os.path.join(self.kit, "verify_report.py")
        self.assertEqual(self.check(f"python3 {report} out/p/run-2"), [PY, report, "out/p/run-2"])
        check = os.path.join(self.kit, "fusion_run.py")
        self.assertEqual(self.check(f"python3 {check} check /w/out/p/run-2"), [PY, check, "check", "/w/out/p/run-2"])
        self.assertEqual(self.check(f"python3 {check} load /w/out/p/run-2")[2], "load")
        # the same file through another spelling of its path
        other_spelling = f"{self.kit}/engine/../engine/toolpath.py"
        self.assertEqual(self.check(f"python3 {other_spelling} summary p")[1], other_spelling)
        self.assertEqual(self.check(f'python3 "{self.script}" regions p --at 1 -2.5 3')[2:],
                         ["regions", "p", "--at", "1", "-2.5", "3"])

    def test_sleep(self):
        for code in ("import time; time.sleep(20)", "import time;time.sleep( 60 )",
                     "  import  time ;  time.sleep(0.5);"):
            self.assertEqual(self.check(f'python3 -c "{code}"'), [PY, "-c", code])
        for code in ("import time; time.sleep(61)", "import os; os.system('ls')",
                     "import time; time.sleep(1); print(1)", "import time; time.sleep(1e9)"):
            with self.assertRaises(Refused, msg=code):
                self.check(f'python3 -c "{code}"')
        with self.assertRaises(Refused):
            self.check('python3 -c "import time; time.sleep(5)" extra')

    def test_refused(self):
        for command in (
            "ls", "ls -la out", f"cd out && python3 {self.script} plan p", f"python3 {self.script} summary p | head",
            "python3 other.py", f"python3 {self.kit}/loader.py", "python3", "python3 -m verify.other",
            "python3 -m pip install x", "bash -c 'python3 -m verify.report x'", "/usr/bin/python3 -m verify.report x",
            f"python3 {self.script} plan p ; rm -rf out", f"python3 {self.script} plan p && ls",
            f"python3 {self.script} plan p > out.txt", f"python3 {self.script} plan p 2>&1",
            f"python3 {self.script} plan p;ls", f"python3 {self.script} plan p ';'",
            "python3 loader.py", "python3 ../kit/loader.py", f"python3 -u {self.script} plan p",
            'python3 -m "verify.report',
        ):
            with self.assertRaises(Refused, msg=command):
                self.check(command)

    def test_a_script_relative_to_the_kit_root_runs_by_its_absolute_path(self):
        """As the skills write them, wherever the command runs from; a planted file of the same
        name in the working folder is never what runs."""
        run = os.path.join(self.kit, "fusion_run.py")
        cwd = os.getcwd()
        try:
            os.chdir(self.tmp.name)
            self.assertEqual(self.check("python3 fusion_run.py wait /w/out/p/run-2"), [PY, run, "wait", "/w/out/p/run-2"])
            self.assertEqual(self.check("python3 engine/toolpath.py plan p"), [PY, self.script, "plan", "p"])
            self.assertEqual(self.check("python3 ./engine/../engine/toolpath.py summary p")[1],
                             os.path.join(self.kit, "./engine/../engine/toolpath.py"))
        finally:
            os.chdir(cwd)

    def test_the_refusal_and_the_tool_say_what_is_allowed(self):
        with self.assertRaises(Refused) as caught:
            self.check("ls")
        said = str(caught.exception)
        self.assertEqual(said, agent_core.allowed(self.kit))
        for line in agent_core.command_lines(self.kit):
            self.assertIn(line, said)
        for script in agent_core.KIT_SCRIPTS:
            self.assertIn(f"python3 {self.kit}/{script} ", said)
        self.assertIn(f"N at most {agent_core.MAX_SLEEP_S}", said)
        self.assertEqual(agent_core.KIT_SCRIPTS, ("engine/toolpath.py", "fusion_run.py", "verify_report.py"))
        bash = agent_core.TOOLS[0]["toolSpec"]
        self.assertEqual(bash["name"], "Bash")
        self.assertIn(agent_core.allowed("<kit>"), bash["description"])


class Path(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = os.path.realpath(self.tmp.name)
        self.work, self.kit, self.other = (os.path.join(base, n) for n in ("work", "kit", "other"))
        for folder in (self.work, self.kit, self.other):
            os.makedirs(folder)

    def tearDown(self):
        self.tmp.cleanup()

    def test_inside(self):
        roots = [self.work, self.kit]
        self.assertEqual(agent_core.check_path("out/p/part.json", roots, self.work),
                         os.path.join(self.work, "out/p/part.json"))
        self.assertEqual(agent_core.check_path(f"{self.kit}/skills/a/SKILL.md", roots, self.work),
                         os.path.join(self.kit, "skills/a/SKILL.md"))
        self.assertEqual(agent_core.check_path(self.work, roots, self.work), self.work)

    def test_outside(self):
        roots = [self.work, self.kit]
        for path in (f"{self.other}/x", "../other/x", "out/../../other/x", "/etc/passwd", self.work + "-evil/x",
                     "~/.aws/config"):
            with self.assertRaises(Refused, msg=path):
                agent_core.check_path(path, roots, self.work)

    def test_a_symlink_out_is_refused(self):
        os.symlink(self.other, os.path.join(self.work, "link"))
        with self.assertRaises(Refused):
            agent_core.check_path("link/secret", [self.work], self.work)

    def test_write_is_refused_under_the_kit(self):
        with self.assertRaises(Refused):
            agent_core.check_path(f"{self.kit}/loader.py", [self.work], self.work)


class Inputs(unittest.TestCase):
    def test_tools(self):
        self.assertEqual([t["toolSpec"]["name"] for t in agent_core.TOOL_CONFIG["tools"]],
                         ["Bash", "Read", "Write", "mcp__fusion__fusion_mcp_execute"])
        for tool in agent_core.TOOLS:
            self.assertEqual(tool["toolSpec"]["inputSchema"]["json"]["type"], "object")

    def test_check_input(self):
        args = {"file_path": "a", "offset": 3}
        self.assertEqual(agent_core.check_input("Read", args), args)
        for name, args in (("Bash", {}), ("Bash", {"command": 3}), ("Read", {"file_path": "a", "offset": True}),
                           ("Write", {"file_path": "a"}), ("Bash", {"command": "x", "cwd": "/"}), ("Bash", [])):
            with self.assertRaises(ValueError, msg=(name, args)):
                agent_core.check_input(name, args)
        with self.assertRaises(Refused):
            agent_core.check_input("WebFetch", {})


# One step, in the shapes Bedrock streams for us.openai.gpt-6.2-astra and us.anthropic.claude-haiku-5-5.
EVENTS = [
    {"messageStart": {"role": "assistant"}},
    {"contentBlockDelta": {"delta": {"text": "Planning "}, "contentBlockIndex": 0}},
    {"contentBlockDelta": {"delta": {"reasoningContent": {"text": "hmm"}}, "contentBlockIndex": 0}},
    {"contentBlockDelta": {"delta": {"text": "now."}, "contentBlockIndex": 0}},
    {"contentBlockStop": {"contentBlockIndex": 0}},
    {"contentBlockStart": {"start": {"toolUse": {"toolUseId": "call_1", "name": "Bash"}}, "contentBlockIndex": 1}},
    {"contentBlockDelta": {"delta": {"toolUse": {"input": ""}}, "contentBlockIndex": 1}},
    {"contentBlockDelta": {"delta": {"toolUse": {"input": "{\"command\":\""}}, "contentBlockIndex": 1}},
    {"contentBlockDelta": {"delta": {"toolUse": {"input": "ls -la\"}"}}, "contentBlockIndex": 1}},
    {"contentBlockStop": {"contentBlockIndex": 1}},
    {"contentBlockStart": {"start": {"toolUse": {"toolUseId": "call_2", "name": "mcp__fusion__fusion_mcp_execute"}},
                           "contentBlockIndex": 2}},
    {"contentBlockDelta": {"delta": {"toolUse": {"input": "{\"script\": \"def run(_c): pass\"}"}},
                           "contentBlockIndex": 2}},
    {"contentBlockStop": {"contentBlockIndex": 2}},
    {"messageStop": {"stopReason": "tool_use"}},
    {"metadata": {"usage": {"inputTokens": 78, "outputTokens": 42, "totalTokens": 120, "cacheReadInputTokens": 10},
                  "metrics": {"latencyMs": 1250}}},
]


class Stream(unittest.TestCase):
    def test_a_step_through_the_real_parser(self):
        step = agent_core.Step()
        lines = [agent_core.init_line("abc-123-def", "us.openai.gpt-6.2-astra", True)]
        lines += [line for event in EVENTS for line in step.feed(event)]
        lines += [agent_core.tool_result_line("call_1"), agent_core.tool_result_line("call_2")]
        lines.append(agent_core.result_line("success", "Planned.", "abc-123-def", 2500, 2,
                                            agent_core.add_usage({}, step.usage), ["Bash"]))
        parser = chat_core.StreamParser()
        events = [e for line in lines for e in parser.feed(json.dumps(line))]
        self.assertEqual(events, [
            {"kind": "session", "id": "abc-123-def", "model": "us.openai.gpt-6.2-astra"},
            {"kind": "text", "delta": "Planning "},
            {"kind": "text", "delta": "now."},
            {"kind": "tool", "id": "call_1", "name": "Bash", "label": "Running the kit", "state": "start"},
            {"kind": "tool", "id": "call_1", "name": "Bash", "label": "Running the kit", "state": "start",
             "detail": "ls -la"},
            {"kind": "tool", "id": "call_2", "name": "mcp__fusion__fusion_mcp_execute", "label": "Working in Fusion",
             "state": "start"},
            {"kind": "tool", "id": "call_1", "state": "done"},
            {"kind": "tool", "id": "call_2", "state": "done"},
            {"kind": "denied", "tools": ["Bash"]},
            {"kind": "done", "ok": True, "cost": None, "seconds": 2.5, "turns": 2, "error": None},
        ])
        self.assertEqual(step.stop_reason, "tool_use")
        self.assertEqual(step.latency_ms, 1250)
        self.assertEqual(step.text(), "Planning now.")
        self.assertEqual(step.message(), {"role": "assistant", "content": [
            {"text": "Planning now."},
            {"toolUse": {"toolUseId": "call_1", "name": "Bash", "input": {"command": "ls -la"}}},
            {"toolUse": {"toolUseId": "call_2", "name": "mcp__fusion__fusion_mcp_execute",
                         "input": {"script": "def run(_c): pass"}}},
        ]})
        self.assertTrue(all(c["valid"] for c in step.tool_calls()))

    def test_invalid_tool_json_is_stored_empty_and_flagged(self):
        step = agent_core.Step()
        for event in [EVENTS[5], {"contentBlockDelta": {"delta": {"toolUse": {"input": "{\"command\": "}},
                                                         "contentBlockIndex": 1}}, EVENTS[9]]:
            step.feed(event)
        self.assertEqual(step.tool_calls(), [{"id": "call_1", "name": "Bash", "input": {}, "valid": False}])
        self.assertEqual(step.message()["content"], [{"toolUse": {"toolUseId": "call_1", "name": "Bash", "input": {}}}])

    def test_a_tool_call_with_no_input_is_an_empty_object(self):
        step = agent_core.Step()
        step.feed(EVENTS[5])
        self.assertEqual(step.tool_calls()[0]["input"], {})
        self.assertTrue(step.tool_calls()[0]["valid"])

    def test_empty_text_is_dropped(self):
        step = agent_core.Step()
        self.assertEqual(step.feed({"contentBlockDelta": {"delta": {"text": ""}, "contentBlockIndex": 0}}), [])
        step.feed({"messageStop": {"stopReason": "end_turn"}})
        self.assertEqual(step.message(), {"role": "assistant", "content": []})

    def test_stopped_and_failed_results(self):
        for subtype, ok in (("interrupted", False), ("error", False)):
            line = agent_core.result_line(subtype, "Stopped.", "s", 10, 1, {}, [])
            self.assertEqual(line["is_error"], subtype == "error")
            done = chat_core.StreamParser().feed(json.dumps(line))[-1]
            self.assertEqual((done["ok"], done["error"]), (ok, "Stopped."))



class Progress(unittest.TestCase):
    def test_throttle_keeps_one_line_a_second(self):
        now = [0.0]
        throttle = agent_core.Throttle(1.0, lambda: now[0])
        shown = []
        for t, line in [(0.0, "1 of 3\n"), (0.4, "2 of 3\n"), (0.9, "  \n"), (1.0, "\n"), (1.2, "3 of 3\n"),
                        (1.5, "x"), (2.3, "y")]:
            now[0] = t
            shown.append(throttle(line))
        self.assertEqual(shown, ["1 of 3", None, None, None, "3 of 3", None, "y"])

    def test_a_progress_line_reaches_the_palette(self):
        parser = chat_core.StreamParser()
        parser.feed(json.dumps(agent_core.tool_start_line(0, "call_1", "Bash")))
        events = parser.feed(json.dumps(agent_core.progress_line("call_1", "3 of 30 operations generating")))
        self.assertEqual(events, [{"kind": "progress", "id": "call_1", "text": "3 of 30 operations generating"}])

    def test_bash_reports_the_commands_lines_as_they_come(self):
        """A stand-in kit whose command prints on stderr, run for real (python3 only)."""
        with tempfile.TemporaryDirectory() as kit:
            os.makedirs(os.path.join(kit, "engine"))
            with open(os.path.join(kit, "engine", "toolpath.py"), "w", encoding="utf-8") as f:
                f.write("import sys\nfor i in (1, 2):\n    print(f'{i} of 2 operations generating', file=sys.stderr)\n"
                        "print('done')\nsys.exit(3)\n")
            agent = bedrock_agent.Agent(bedrock_agent.parse(["--model", "m", "--kit-root", kit, "--workdir", kit]))
            agent.call_id, agent.timeout_s = "call_1", 30
            lines = []
            with mock.patch.object(bedrock_agent, "emit", lines.append), mock.patch.object(bedrock_agent, "PROGRESS_S", 0):
                text, ok = agent.bash({"command": f"python3 {kit}/engine/toolpath.py plan part"})
            self.assertFalse(ok)
            self.assertEqual(text, "1 of 2 operations generating\n2 of 2 operations generating\ndone\n\n(exit code 3)")
            self.assertEqual([line["text"] for line in lines],
                             ["1 of 2 operations generating", "2 of 2 operations generating", "done"])
            self.assertEqual({line["tool_use_id"] for line in lines}, {"call_1"})
            self.assertIsNone(agent.process)

class FakeProcess:
    """A kit command that prints `first`, then, once killed, `late`; `wait` raises `error`."""

    def __init__(self, error, first="1 of 30 operations generating\n", late="2 of 30 operations generating\n"):
        import threading
        self.error, self.killed, self.returncode = error, threading.Event(), None
        self.first, self.late = first, late
        self.stdout = self

    def __iter__(self):
        yield self.first
        self.killed.wait(5)
        yield self.late

    def wait(self, timeout=None):
        if self.returncode is None and timeout is not None:
            raise self.error
        return self.returncode

    def poll(self):
        return self.returncode

    def kill(self):
        self.returncode = -9
        self.killed.set()

    def close(self):
        pass


class BashEnds(unittest.TestCase):
    def run_bash(self, error):
        with tempfile.TemporaryDirectory() as kit:
            agent = bedrock_agent.Agent(bedrock_agent.parse(["--model", "m", "--kit-root", kit, "--workdir", kit]))
            agent.call_id, agent.timeout_s = "call_1", 960
            process, lines = FakeProcess(error), []
            with mock.patch.object(bedrock_agent, "emit", lines.append), \
                    mock.patch.object(bedrock_agent, "PROGRESS_S", 0), \
                    mock.patch.object(bedrock_agent.subprocess, "Popen", return_value=process):
                try:
                    result = agent.bash({"command": f"python3 {kit}/engine/toolpath.py plan part"})
                except KeyboardInterrupt:
                    result = None
            self.assertTrue(process.killed.is_set())
            self.assertIsNone(agent.process)
            # The line printed after the end never reaches the palette.
            self.assertLessEqual([line["text"] for line in lines], ["1 of 30 operations generating"])
            return result

    def test_timeout(self):
        text, ok = self.run_bash(bedrock_agent.subprocess.TimeoutExpired("x", 1))
        self.assertFalse(ok)
        self.assertIn("(stopped after 960 s)", text)

    def test_a_command_outlasts_the_kits_longest_limit(self):
        fusion_run = chat_core.kit_module(ROOT, "fusion_run")
        self.assertEqual(chat_core.command_limit_s(fusion_run), fusion_run.LOAD_S + 60)
        self.assertGreater(chat_core.command_limit_s(fusion_run), max(fusion_run.LOAD_S, fusion_run.WAIT_S))

    def test_stop(self):
        self.assertIsNone(self.run_bash(KeyboardInterrupt()))

    def test_a_progress_line_is_cut_to_200(self):
        self.assertEqual(len(agent_core.progress_line("t", "x" * 500)["text"]), 200)

class Fusion(unittest.TestCase):
    def test_scripts_go_through_the_kits_transport(self):
        """Told to use a CAM Kit server that is not running, so nothing is sent to any port: the turn
        says Fusion is not there, and a script gets the transport's words as a failed tool call."""
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.dict(os.environ, {"TOOLPATH_FUSION": "camkit", "CAMKIT_HOME": home}):
            fusion = bedrock_agent.Fusion(ROOT)
            self.assertFalse(fusion.start())
            self.assertEqual(fusion.execute("def run(_context):\n    pass\n", None),
                             (fusion_transport.NOT_RUNNING, False))


    def test_on_autodesks_server_an_error_is_in_the_transports_words(self):
        server = FakeServer(AUTODESK_TOOLS, lambda body: {"error": {"code": -32602, "message": "Tool not found"}})
        self.addCleanup(server.close)
        with mock.patch.dict(os.environ, {"TOOLPATH_FUSION": "autodesk", "TOOLPATH_FUSION_URL": server.url}):
            text, ok = bedrock_agent.Fusion(ROOT).execute("def run(_context):\n    pass\n", None)
        self.assertEqual((text, ok), ("Fusion's built-in MCP server answered with an error: "
                                      '{"code": -32602, "message": "Tool not found"}', False))

    def test_on_autodesks_server_the_model_gets_its_reply_as_it_is(self):
        """As on chat-original: the script as given, readOnly only when the model set it, Autodesk's
        text unchanged and ok from its isError. A fake server on an ephemeral port stands in."""
        answers = iter([text_result('{"success": false, "error": "boom"}'), text_result("raw", True)])
        server = FakeServer(AUTODESK_TOOLS, lambda body: next(answers))
        self.addCleanup(server.close)
        script = "def run(_context: str):\n    pass\n"
        with mock.patch.dict(os.environ, {"TOOLPATH_FUSION": "autodesk", "TOOLPATH_FUSION_URL": server.url}):
            fusion = bedrock_agent.Fusion(ROOT)
            self.assertTrue(fusion.start())
            self.assertEqual(fusion.execute(script, None), ('{"success": false, "error": "boom"}', True))
            self.assertEqual(fusion.execute(script, True), ("raw", False))
        self.assertEqual([c["arguments"]["object"] for c in server.calls()],
                         [{"script": script}, {"script": script, "readOnly": True}])


class History(unittest.TestCase):
    def test_a_finished_history_is_kept(self):
        history = [user("a"), assistant(None, "t1"), results("t1"), assistant("done")]
        self.assertEqual(agent_core.repair(history), history)
        self.assertEqual(agent_core.repair([]), [])

    def test_an_unanswered_tool_call_is_cut_and_closed(self):
        history = [user("a"), assistant("x"), user("b"), assistant(None, "t1"), results("t1"), assistant("go", "t2")]
        self.assertEqual(agent_core.repair(history), history[:5] + [agent_core.STOPPED])

    def test_a_partly_answered_call_is_cut(self):
        history = [user("a"), assistant("x"), user("b"), assistant(None, "t1", "t2"), results("t1")]
        self.assertEqual(agent_core.repair(history), history[:3] + [agent_core.STOPPED])

    def test_a_message_with_no_reply(self):
        self.assertEqual(agent_core.repair([user("a")]), [user("a"), agent_core.STOPPED])

    def test_the_result_alternates_and_starts_with_the_user(self):
        history = [assistant("stray"), user("a"), user("b"), assistant("c")]
        repaired = agent_core.repair(history)
        self.assertEqual(repaired, [user("a"), agent_core.STOPPED])
        self.assertIsNot(repaired[-1], agent_core.STOPPED)

    def test_cache_points_for_anthropic_only(self):
        system, history = [{"text": "rules"}], [user("a"), assistant(None, "t1"), results("t1")]
        before = json.dumps(history)
        s, m = agent_core.with_cache_points("us.anthropic.claude-haiku-5-5", system, history)
        point = {"cachePoint": {"type": "default"}}
        self.assertEqual(s, [{"text": "rules"}, point])
        self.assertEqual(m[-1]["content"][-1], point)
        self.assertEqual(m[:2], history[:2])
        self.assertEqual(json.dumps(history), before)
        self.assertEqual(system, [{"text": "rules"}])
        self.assertEqual(agent_core.with_cache_points("us.openai.gpt-6.2-astra", system, history), (system, history))

    def test_usage_totals(self):
        totals = agent_core.add_usage({}, {"inputTokens": 78, "outputTokens": 42, "totalTokens": 120})
        totals = agent_core.add_usage(totals, {"inputTokens": 10, "outputTokens": 1, "cacheReadInputTokens": 70,
                                               "cacheWriteInputTokens": 5})
        self.assertEqual(totals, {"inputTokens": 88, "outputTokens": 43, "cacheReadInputTokens": 70,
                                  "cacheWriteInputTokens": 5})

    def test_clip(self):
        self.assertEqual(agent_core.clip("short", 10), "short")
        clipped = agent_core.clip("a" * 50 + "b" * 50, 20)
        self.assertTrue(clipped.startswith("a" * 10) and clipped.endswith("b" * 10))
        self.assertIn("80 characters omitted", clipped)

    def test_session_ids(self):
        self.assertTrue(agent_core.session_id_ok("3f2b8c1e-4d5a-4f6b-9c7d-0e1f2a3b4c5d"))
        for bad in ("", "short", "../../etc/passwd", "ABCDEF12", "3f2b8c1e/4d5a", "a" * 65, "3f2b8c1e\n"):
            self.assertFalse(agent_core.session_id_ok(bad), bad)


if __name__ == "__main__":
    unittest.main()
