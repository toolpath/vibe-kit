"""`fusion_run.py` through the transport: loader calls on each backend, the wait for a result file
after a timeout, the commands, and `check`. Fake servers and a fake transport stand in for Fusion."""

import ast
import contextlib
import functools
import io
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
import fusion_run  # noqa: E402
import fusion_transport as ft  # noqa: E402
from test_fusion_transport import (AUTODESK_TOOLS, ESSENTIALS_TOOLS, FakeBridge, FakeServer, record,  # noqa: E402
                                   text_result, tool_reply)

CALL = re.compile(r"^    loader\.(\w+)\((.*)\)$", re.M)


def loader_args(script):
    """The loader function a `loader_call` script calls, and its arguments."""
    name, args = CALL.search(script).groups()
    call = ast.parse(f"f({args})").body[0].value
    return name, [ast.literal_eval(a) for a in call.args], {k.arg: ast.literal_eval(k.value) for k in call.keywords}


class FakeFusion:
    """A transport that runs each loader call as `loader(name, args, kwargs)` would: it writes the
    call's result file, then answers with `outcome` (ok by default), or with the Outcome `loader` returns."""

    def __init__(self, loader=None, outcome=None):
        self.loader = loader or (lambda name, args, kwargs: None)
        self.outcome = outcome
        self.runs = []

    def run(self, script, read_only=False, document=None, timeout=ft.CALL_S):
        self.runs.append((script, read_only))
        answer = self.loader(*loader_args(script)) if CALL.search(script) else None
        return answer or self.outcome or ft.Outcome(True, "", "fake")

    def describe(self):
        return "fake: a test"


def write(path, value):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(value, f)


class Folder(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.cwd = os.getcwd()
        self.addCleanup(os.chdir, self.cwd)

    def cli(self, argv, fusion):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = fusion_run.main(argv, fusion)
        return code, json.loads(out.getvalue())


class LoaderCallOnEachBackend(Folder):
    def test_autodesk(self):
        answers = iter([json.dumps({"success": True}), json.dumps({"success": False, "error": "boom"})])
        server = FakeServer(AUTODESK_TOOLS, lambda body: text_result(next(answers)))
        self.addCleanup(server.close)
        fusion = ft.Fusion({}, [server.url], self.dir)
        fusion_run.loader_call(fusion, "status('/x')", read_only=True)
        script = server.calls()[0]["arguments"]["object"]["script"]
        self.assertIn("def run(_context):\n", script)
        self.assertIn("    loader.status('/x')\n", script)
        with self.assertRaisesRegex(fusion_run.Failed, "^boom$"):
            fusion_run.loader_call(fusion, "status('/x')", read_only=True)

    def test_essentials(self):
        answers = iter([text_result(""), text_result("Traceback...\nValueError: boom", True)])
        server = FakeServer(ESSENTIALS_TOOLS, lambda body: next(answers))
        self.addCleanup(server.close)
        fusion = ft.Fusion({}, [server.url], self.dir)
        fusion_run.loader_call(fusion, "status('/x')", read_only=True)
        self.assertEqual(server.calls()[0]["arguments"]["read_only"], True)
        with self.assertRaisesRegex(fusion_run.Failed, "ValueError: boom"):
            fusion_run.loader_call(fusion, "status('/x')")

    def test_camkit(self):
        bridge = FakeBridge()
        self.addCleanup(bridge.close)
        record(os.path.join(self.dir, "runtime", "instances", "x.json"), pid=os.getpid(), port=bridge.port)
        fusion = ft.Fusion({}, [], self.dir)
        fusion_run.loader_call(fusion, "status('/x')", read_only=True)
        self.assertIn("loader.status('/x')", bridge.calls()[-1]["params"]["arguments"]["code"])
        bridge.python = tool_reply({"error": "boom", "code": "python_error", "python_error": {"traceback": "Boom"}}, True)
        with self.assertRaisesRegex(fusion_run.Failed, "Boom"):
            fusion_run.loader_call(fusion, "status('/x')", read_only=True)


class WaitAfterATimeout(Folder):
    def setUp(self):
        super().setUp()
        self.poll = fusion_run.POLL_S
        fusion_run.POLL_S = 0.05
        self.addCleanup(setattr, fusion_run, "POLL_S", self.poll)
        self.result = os.path.join(self.dir, "import.json")
        write(self.result, {"old": True})  # a result from before the call does not count
        self.timed_out = ft.Outcome(False, ft.TIMED_OUT.format(180), "essentials", True)

    def test_a_result_written_late_is_success(self):
        fusion = FakeFusion(outcome=self.timed_out)
        later = threading.Timer(0.3, write, (self.result, {"document": "bracket v1"}))
        later.start()
        self.addCleanup(later.cancel)
        fusion_run.loader_call(fusion, "load('/z', 'n', '/r')", result=self.result, wait_s=5)
        self.assertEqual(fusion_run.read(self.result), {"document": "bracket v1"})
        self.assertEqual(len(fusion.runs), 1)

    def test_no_result_is_the_timeout_sentence(self):
        fusion = FakeFusion(outcome=self.timed_out)
        start = time.monotonic()
        with self.assertRaises(fusion_run.Failed) as caught:
            fusion_run.loader_call(fusion, "load('/z', 'n', '/r')", result=self.result, wait_s=0.3)
        self.assertEqual(str(caught.exception), ft.TIMED_OUT.format(180))
        self.assertGreaterEqual(time.monotonic() - start, 0.3)
        self.assertEqual(len(fusion.runs), 1)

    def test_a_failure_that_was_answered_is_not_waited_for(self):
        fusion = FakeFusion(outcome=ft.Outcome(False, "ValueError: boom", "essentials"))
        start = time.monotonic()
        with self.assertRaisesRegex(fusion_run.Failed, "boom"):
            fusion_run.loader_call(fusion, "load('/z', 'n', '/r')", result=self.result, wait_s=5)
        self.assertLess(time.monotonic() - start, 1)


    def test_a_timeout_before_the_script_went_out_is_not_waited_for(self):
        bridge = FakeBridge()
        self.addCleanup(bridge.close)
        bridge.context_delay = 0.6
        record(os.path.join(self.dir, "runtime", "instances", "x.json"), pid=os.getpid(), port=bridge.port)
        fusion = ft.Fusion({}, [], self.dir)
        fusion.run = functools.partial(fusion.run, timeout=0.2)
        start = time.monotonic()
        with self.assertRaisesRegex(fusion_run.Failed, "did not answer"), contextlib.redirect_stderr(io.StringIO()):
            fusion_run.loader_call(fusion, "load('/z', 'n', '/r')", result=self.result, wait_s=5)
        self.assertLess(time.monotonic() - start, 1)


class Clock:
    """Stands in for `fusion_run.time`: sleeping moves it on, at once."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


DROPPED = ft.Outcome(False, ft.DROPPED, "camkit", True,
                     "RemoteDisconnected('Remote end closed connection without response')")


class UnansweredReadsAreAskedAgain(Folder):
    def setUp(self):
        super().setUp()
        self.clock = Clock()
        fusion_run.time, time_module = self.clock, fusion_run.time
        self.addCleanup(setattr, fusion_run, "time", time_module)
        self.result = os.path.join(self.dir, "status.json")
        self.err = io.StringIO()
        redirect = contextlib.redirect_stderr(self.err)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

    def answers(self, *outcomes):
        """A transport whose calls answer with `outcomes` in turn, writing the result when ok."""
        outcomes = iter(outcomes)

        def loader(name, args, kwargs):
            outcome = next(outcomes)
            if outcome.ok:
                write(args[0], {"n": 1})
            return outcome
        return FakeFusion(loader)

    def test_a_dropped_read_is_sent_again(self):
        fusion = self.answers(DROPPED, ft.Outcome(True, "", "camkit"))
        fusion_run.loader_call(fusion, f"status({self.result!r})", True, self.result, wait_s=600)
        self.assertEqual([r[1] for r in fusion.runs], [True, True])
        self.assertEqual(self.clock.now, fusion_run.POLL_S)

    def test_a_read_whose_result_comes_late_is_not_sent_again(self):
        def loader(name, args, kwargs):
            self.clock.sleep = lambda s: (Clock.sleep(self.clock, s), write(args[0], {"late": True}))
            return DROPPED
        fusion = FakeFusion(loader)
        fusion_run.loader_call(fusion, f"status({self.result!r})", True, self.result, wait_s=600)
        self.assertEqual(len(fusion.runs), 1)

    def test_three_unanswered_reads_fail_fast(self):
        fusion = self.answers(DROPPED, DROPPED, DROPPED)
        with self.assertRaises(fusion_run.Failed) as caught:
            fusion_run.loader_call(fusion, f"status({self.result!r})", True, self.result, wait_s=600)
        self.assertEqual(str(caught.exception), ft.DROPPED + " (asked 3 times)")
        self.assertEqual((len(fusion.runs), self.clock.now), (3, 3 * fusion_run.POLL_S))

    def test_an_unanswered_write_is_watched_and_says_so(self):
        fusion = self.answers(DROPPED)
        with self.assertRaises(fusion_run.Failed) as caught:
            fusion_run.loader_call(fusion, f"fix_warnings({self.result!r}, 'b')", False, self.result, wait_s=65)
        self.assertEqual(str(caught.exception), ft.DROPPED)
        self.assertEqual(len(fusion.runs), 1)
        notes = [line for line in self.err.getvalue().splitlines() if line.startswith("Fusion has not")]
        self.assertEqual(notes, ["Fusion has not answered fix_warnings; watching for its result (30 s so far)",
                                 "Fusion has not answered fix_warnings; watching for its result (60 s so far)"])

    def test_a_transport_failure_is_recorded(self):
        fusion = self.answers(DROPPED, ft.Outcome(True, "", "camkit"))
        fusion_run.loader_call(fusion, f"status({self.result!r})", True, self.result, wait_s=600)
        self.assertEqual(self.err.getvalue(), f"transport: camkit status {DROPPED.error} (sent=True)\n")
        with open(os.path.join(self.dir, "transport-errors.jsonl"), encoding="utf-8") as f:
            [line] = [json.loads(line) for line in f]
        self.assertEqual({k: v for k, v in line.items() if k != "at"},
                         {"call": "status", "backend": "camkit", "error": DROPPED.error, "unanswered": True,
                          "readOnly": True})
        self.assertTrue(line["at"])

    def test_a_record_that_cannot_be_written_does_not_stop_the_call(self):
        os.makedirs(os.path.join(self.dir, "transport-errors.jsonl"))  # a folder: appending to it fails
        fusion_run.recorded(DROPPED, "status", True, self.result)
        self.assertIn("transport: camkit status", self.err.getvalue())


class StaleResults(Folder):
    """A result file counts only if the call wrote it."""

    def setUp(self):
        super().setUp()
        self.result = os.path.join(self.dir, "fusion-look.json")
        write(self.result, {"document": "old"})

    def test_success_with_the_old_file_untouched_is_a_failure(self):
        seen = []
        fusion = FakeFusion(lambda name, args, kwargs: seen.append(fusion_run.read(self.result)),
                            ft.Outcome(True, "printed this", "autodesk"))
        with self.assertRaises(fusion_run.Failed) as caught:
            fusion_run.loader_call(fusion, f"look({self.result!r})", True, self.result)
        self.assertEqual(str(caught.exception), "Fusion reported success but wrote no result; the output was: printed this")
        self.assertEqual(seen, [{"document": "old"}])  # left in place during the call
        self.assertEqual(fusion_run.read(self.result), {"document": "old"})

    def test_success_with_no_file_is_a_failure(self):
        os.remove(self.result)
        with self.assertRaisesRegex(fusion_run.Failed, "^Fusion reported success but wrote no result"):
            fusion_run.loader_call(FakeFusion(), f"look({self.result!r})", True, self.result)

    def test_the_look_command_does_not_report_an_old_result(self):
        code, value = self.cli(["look", "--out", self.result], FakeFusion())
        self.assertEqual(code, 1)
        self.assertTrue(value["error"].startswith("Fusion reported success but wrote no result"))

    def test_a_rewrite_of_the_same_size_counts(self):
        before = fusion_run.state(self.result)
        os.utime(self.result, ns=(before[0] + 1000, before[0] + 1000))
        self.assertTrue(fusion_run.rewritten(self.result, before))
        self.assertFalse(fusion_run.rewritten(self.result, fusion_run.state(self.result)))


class Commands(Folder):
    def test_look(self):
        def loader(name, args, kwargs):
            self.assertEqual(name, "look")
            write(args[0], {"document": "bracket v3", "bodies": 1})
        os.chdir(self.dir)
        fusion = FakeFusion(loader)
        self.assertEqual(self.cli(["look"], fusion), (0, {"document": "bracket v3", "bodies": 1}))
        name, args, _ = loader_args(fusion.runs[0][0])
        self.assertEqual(args, [os.path.join(os.path.realpath(self.dir), "fusion-look.json")])
        self.assertTrue(fusion.runs[0][1])  # read-only

    def test_export_step(self):
        calls = []

        def loader(name, args, kwargs):
            calls.append((name, args, kwargs))
            write(args[1], {"path": args[0]})
        os.chdir(self.dir)
        code, value = self.cli(["export-step", "out/part.step", "--part", "Part:1/Rail_Bottom"], FakeFusion(loader))
        here = os.path.realpath(self.dir)
        step = os.path.join(here, "out", "part.step")
        self.assertEqual((code, value), (0, {"path": step}))
        self.assertEqual(calls, [("export_step", [step, os.path.join(here, "out", "fusion-export-step.json")],
                                  {"part": "Part:1/Rail_Bottom"})])

    def test_library(self):
        def loader(name, args, kwargs):
            self.assertEqual((name, args[0]), ("read_library", "BTL/Drills"))
            write(args[1], {"data": [{"guid": "a"}, {"guid": "b"}]})
            write(args[2], {"library": args[1], "url": "cloud://BTL/Drills", "tools": 2, "kinds": {"drill": 2}})
        os.chdir(self.dir)
        code, value = self.cli(["library", "BTL/Drills", "--out", "lib.json"], FakeFusion(loader))
        path = os.path.join(os.path.realpath(self.dir), "lib.json")
        self.assertEqual(code, 0)
        self.assertEqual((value["tools"], value["library"]), (2, path))
        self.assertIn("engine/toolpath.py library " + path, value["next"])

    def test_a_loader_error_is_an_error(self):
        def loader(name, args, kwargs):
            write(args[-1], {"error": "Name the part.", "choices": ["Part:1/Rail_Bottom"]})
        code, value = self.cli(["export-step", os.path.join(self.dir, "p.step")], FakeFusion(loader))
        self.assertEqual((code, value), (1, {"error": "Name the part.", "choices": ["Part:1/Rail_Bottom"]}))

    def test_a_call_that_did_not_run_is_an_error(self):
        fusion = FakeFusion(outcome=ft.Outcome(False, ft.NOT_FOUND, ""))
        self.assertEqual(self.cli(["look", "--out", os.path.join(self.dir, "l.json")], fusion),
                         (1, {"error": ft.NOT_FOUND}))

    def test_which(self):
        self.assertEqual(self.cli(["which"], FakeFusion()), (0, {"server": "fake: a test"}))
        self.assertEqual(self.cli(["which"], ft.Fusion({}, [], self.dir)), (1, {"error": ft.NOT_FOUND}))

    def test_script(self):
        path = os.path.join(self.dir, "s.py")
        with open(path, "w", encoding="utf-8") as f:
            f.write("def run(_context):\n    print('hi')\n")
        fusion = FakeFusion(outcome=ft.Outcome(True, "hi", "essentials"))
        self.assertEqual(self.cli(["script", path, "--read-only"], fusion), (0, {"backend": "essentials", "output": "hi"}))
        self.assertEqual(fusion.runs, [("def run(_context):\n    print('hi')\n", True)])
        fusion = FakeFusion(outcome=ft.Outcome(False, "ValueError: no", "essentials"))
        self.assertEqual(self.cli(["script", path], fusion), (1, {"error": "ValueError: no"}))


class Check(Folder):
    def test_check_unchanged(self):
        folder = os.path.join(self.dir, "run-1", "fusion")
        write(os.path.join(folder, "import.json"), {"document": "bracket v3"})
        row = {"setup": "Setup1", "name": "1 Face", "hasToolpath": True, "isToolpathValid": True,
               "isGenerating": False, "warning": ""}
        seen = []

        def loader(name, args, kwargs):
            seen.append((name, args))
            if name == "status":
                write(args[0], {"operations": [row]})
            elif name == "fix_warnings":
                write(args[0], {"changed": []})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = fusion_run.main(["check", os.path.join(self.dir, "run-1")], FakeFusion(loader))
        self.assertEqual(code, 0)
        status, fixes_path = os.path.join(folder, "status.json"), os.path.join(folder, "fixes.json")
        self.assertEqual(seen, [("status", [status]), ("fix_warnings", [fixes_path, "bracket"])])
        report = json.loads(out.getvalue())
        self.assertEqual((report["operations"], report["clean"]), (1, 1))

    def test_check_failure_is_worded_as_before(self):
        folder = os.path.join(self.dir, "run-1", "fusion")
        write(os.path.join(folder, "import.json"), {"document": "bracket v3"})
        fusion = FakeFusion(outcome=ft.Outcome(False, "boom", "autodesk"))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = fusion_run.main(["check", os.path.join(self.dir, "run-1")], fusion)
        self.assertEqual((code, err.getvalue()), (1, "error: Fusion did not run the step: boom\n"))

    def run_check_with_post_fix_status(self, unanswered):
        """`check` where the first `unanswered` status calls after the fix are dropped; its exit, stderr and time."""
        folder = os.path.join(self.dir, "run-1", "fusion")
        write(os.path.join(folder, "import.json"), {"document": "bracket v3"})
        row = {"setup": "Setup1", "name": "1 Face", "hasToolpath": True, "isToolpathValid": True,
               "isGenerating": False, "warning": ""}
        clock = Clock()
        fusion_run.time, time_module = clock, fusion_run.time
        self.addCleanup(setattr, fusion_run, "time", time_module)
        statuses = []

        def loader(name, args, kwargs):
            if name == "status":
                statuses.append(1)
                if 1 < len(statuses) <= 1 + unanswered:
                    return DROPPED
                write(args[0], {"operations": [row]})
            elif name == "fix_warnings":
                write(args[0], {"changed": ["Setup1/1 Face"]})
            else:
                write(args[0], {"kept": ["Setup1/1 Face"], "reverted": []})
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = fusion_run.main(["check", os.path.join(self.dir, "run-1")], FakeFusion(loader))
        return code, out.getvalue(), err.getvalue(), clock.now

    def test_check_after_one_dropped_status_carries_on(self):
        code, out, _, _ = self.run_check_with_post_fix_status(1)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["operations"], 1)

    def test_check_after_three_dropped_statuses_fails_fast(self):
        code, _, err, elapsed = self.run_check_with_post_fix_status(3)
        self.assertEqual(code, 1)
        self.assertTrue(err.endswith(f"error: Fusion did not run the step: {ft.DROPPED} (asked 3 times)\n"), err)
        self.assertLess(elapsed, 60)  # the deadline is 600 s


if __name__ == "__main__":
    unittest.main()
