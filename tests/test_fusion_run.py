"""`fusion_run.py` through the transport: loader calls on each backend, the wait for a result file
after a timeout, the commands, and `check`. Fake servers and a fake transport stand in for Fusion."""

import contextlib
import functools
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
import fusion_run  # noqa: E402
import fusion_transport as ft  # noqa: E402
from fusion_fakes import FakeFusion, loader_args  # noqa: E402
from test_fusion_transport import (AUTODESK_TOOLS, ESSENTIALS_TOOLS, FakeBridge, FakeServer, record,  # noqa: E402
                                   text_result, tool_reply)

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


class LoaderScript(unittest.TestCase):
    def test_one_script_runs_one_loader_step(self):
        loader = os.path.join(ROOT, "loader.py")
        self.assertEqual(fusion_run.loader_script("status('/x')"), (
            "import importlib.util\n\n"
            "def run(_context):\n"
            f"    spec = importlib.util.spec_from_file_location('loader', {loader!r})\n"
            "    loader = importlib.util.module_from_spec(spec)\n"
            "    spec.loader.exec_module(loader)\n"
            "    loader.status('/x')\n"))
        fusion = FakeFusion()
        fusion_run.loader_call(fusion, "start_generation()")
        self.assertEqual(fusion.runs, [(fusion_run.loader_script("start_generation()"), False)])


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

    def test_mark(self):
        calls = []

        def loader(name, args, kwargs):
            calls.append((name, args, kwargs))
            write(args[0], {"marked": {"setups": kwargs["setups"], "operations": kwargs["operations"]},
                            "document": "d"})
        code, value = self.cli(["mark", "--setup", " Agent rough", "--setup", "Op3", "--operation", "1 +Z/a", "Bore 1/4 in"],
                               FakeFusion(loader))
        self.assertEqual((code, value["marked"]), (0, {"setups": [" Agent rough", "Op3"],
                                                       "operations": [["1 +Z/a", "Bore 1/4 in"]]}))
        [(name, [result], kwargs)] = calls
        self.assertEqual(name, "mark_made")
        self.assertFalse(os.path.exists(os.path.dirname(result)))  # its own folder, removed after
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.cli(["mark", "--operation", "Bore"], FakeFusion(loader))
        self.assertEqual(self.cli(["mark"], FakeFusion(loader))[0], 1)
        self.assertEqual(len(calls), 1)

    def test_unmark(self):
        calls = []

        def loader(name, args, kwargs):
            calls.append((name, kwargs))
            write(args[0], {"unmarked": {"setups": kwargs["setups"], "operations": []}, "document": "d"})
        code, value = self.cli(["mark", "--unmark", "--setup", "Agent rough"], FakeFusion(loader))
        self.assertEqual((code, calls), (0, [("unmark", {"setups": ["Agent rough"], "operations": None})]))

    def test_a_mark_refused_is_an_error(self):
        def loader(name, args, kwargs):
            write(args[0], {"error": "nothing was marked: no setups named 'Op7'"})
        self.assertEqual(self.cli(["mark", "--setup", "Op7"], FakeFusion(loader)),
                         (1, {"error": "nothing was marked: no setups named 'Op7'"}))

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
        # The document as the load named it: the loader holds it against the active one, version aside.
        self.assertEqual(seen, [("status", [status]), ("fix_warnings", [fixes_path, "bracket v3"])])
        report = json.loads(out.getvalue())
        self.assertEqual((report["operations"], report["clean"]), (1, 1))

    def test_check_failure_is_json_on_stdout_as_every_commands_is(self):
        folder = os.path.join(self.dir, "run-1", "fusion")
        write(os.path.join(folder, "import.json"), {"document": "bracket v3"})
        fusion = FakeFusion(outcome=ft.Outcome(False, "boom", "autodesk"))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(self.cli(["check", os.path.join(self.dir, "run-1")], fusion), (1, {"error": "boom"}))
        self.assertEqual(err.getvalue(), "")
        # A run never loaded has no import.json to name its document.
        self.assertIn("import.json", self.cli(["check", os.path.join(self.dir, "run-2")], fusion)[1]["error"])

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
        code, out, err, elapsed = self.run_check_with_post_fix_status(3)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out), {"error": f"{ft.DROPPED} (asked 3 times)"})
        self.assertIn("transport: camkit status", err)  # progress stays on stderr
        self.assertLess(elapsed, 60)  # the deadline is 600 s


def run_folder(root):
    """`<root>/bracket/run-3` with an export of a top and a bottom setup."""
    run = os.path.join(root, "bracket", "run-3")
    os.makedirs(run)
    wcs = {"origin": [0, 0, 0], "x_axis": [1, 0, 0], "z_axis": [0, 0, 1]}
    setups = [{"process": "Milling", "direction": [0, 0, 1], "wcs": wcs},
              {"process": "Milling", "direction": [0, 0, -1], "wcs": dict(wcs, x_axis=[-1, 0, 0], z_axis=[0, 0, -1])}]
    with zipfile.ZipFile(os.path.join(run, "cam-export.zip"), "w") as z:
        z.writestr("manifest.json", json.dumps({"artifact": "cam_export", "format_version": 2}))
        z.writestr("job.json", json.dumps({"setups": setups, "tools": {}, "actions": []}))
    return run


SUMMARY = [{"setup": "1 +Z", "fusion_setup": "Op1", "hold": None, "passes": [
    {"name": "1 Face", "kind": "face", "operations": [{"name": "1 Face", "strategy": "face"}]},
    {"name": "2 Chamfer", "kind": "chamfer", "failed": "shaft", "operations": [
        {"name": "2 Chamfer (note)", "strategy": "manual", "note": "x"}]}]}]


class LoadCommand(Folder):
    def setUp(self):
        super().setUp()
        self.run = run_folder(self.dir)
        self.result = os.path.join(self.run, "fusion", "import.json")
        self.calls = []

    def fusion(self, result=None):
        def loader(name, args, kwargs):
            self.calls.append((name, args, kwargs))
            write(args[2], result or {"document": "plate v2", "reused": True, "part": "Part:1/Rail",
                                      "setups": [{"name": "Op1", "made": True}], "summary": SUMMARY})
        return FakeFusion(loader)

    def setups_file(self, value):
        path = os.path.join(self.dir, f"setups-{len(os.listdir(self.dir))}.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write(value if isinstance(value, str) else json.dumps(value))
        return path

    def test_a_load_sends_absolute_paths_and_prints_the_result_compactly(self):
        os.chdir(self.dir)
        entries = [{"direction": [0, 0, 1], "name": "Op1", "stock": "Stock", "fixtures": ["Vise:1"]}]
        code, value = self.cli(["load", os.path.join("bracket", "run-3"), "--part", "Part:1/Rail",
                                "--local-copy", "--setups", self.setups_file(entries), "--library", "lib.json"],
                               self.fusion())
        here = os.path.realpath(self.dir)
        result = os.path.join(here, "bracket", "run-3", "fusion", "import.json")
        self.assertEqual(code, 0)
        name, args, kwargs = self.calls[0]
        self.assertEqual((name, args), ("load", [os.path.join(here, "bracket", "run-3", "cam-export.zip"),
                                                 "bracket run-3", result]))
        self.assertEqual(kwargs, {"holds": None, "library": os.path.join(here, "lib.json"), "part": "Part:1/Rail",
                                  "local_copy": True, "setups": entries})
        self.assertEqual(value, {"document": "plate v2", "reused": True, "part": "Part:1/Rail",
                                 "setups": [{"name": "Op1", "made": True}], "result": result,
                                 "summary": [{"setup": "1 +Z", "fusionSetup": "Op1", "passes": 2, "operations": 1,
                                              "notes": 1, "failed": 1}]})

    def test_by_default_it_is_todays_load_named_for_the_run(self):
        code, _ = self.cli(["load", self.run, "--local-copy", "Fixtures:1", "--name", "mine"], self.fusion())
        self.assertEqual(code, 0)
        _, args, kwargs = self.calls[0]
        self.assertEqual(args[1], "mine")
        self.assertEqual(kwargs["local_copy"], "Fixtures:1")
        self.cli(["load", self.run], self.fusion())
        _, args, kwargs = self.calls[1]
        self.assertEqual(args[1], "bracket run-3")
        self.assertEqual(kwargs, {"holds": None, "library": None, "part": None, "local_copy": None, "setups": None})

    def test_holds_are_parsed(self):
        self.assertEqual(fusion_run.parse_hold("0,1:0,-1,0"), {"setups": [0, 1], "direction": [0.0, -1.0, 0.0]})
        self.assertEqual(fusion_run.parse_hold("1"), {"setups": [1], "direction": None})
        self.assertEqual(fusion_run.parse_hold("1:0,0,-5")["direction"], [0.0, 0.0, -1.0])
        with self.assertRaisesRegex(ValueError, "the direction has no length"):
            fusion_run.parse_hold("1:0,0,0")
        for bad in ("a:0,0,1", "0,1:0,1", "", "0:x,y,z"):
            with self.assertRaisesRegex(ValueError, "is not SETUPS:DIRECTION"):
                fusion_run.parse_hold(bad)
        self.cli(["load", self.run, "--hold", "0,1:0,0,1"], self.fusion())
        self.assertEqual(self.calls[0][2]["holds"], [{"setups": [0, 1], "direction": [0.0, 0.0, 1.0]}])

    def test_what_is_wrong_with_the_arguments_is_said_before_fusion_is_called(self):
        missing = os.path.join(self.dir, "nowhere")
        cases = [
            (["load", missing], "no cam-export.zip in"),
            (["load", self.run, "--hold", "0:1"], "is not SETUPS:DIRECTION"),
            (["load", self.run, "--hold", "0,7"], "names setup 7"),
            (["load", self.run, "--setups", os.path.join(self.dir, "none.json")], "--setups: "),
            (["load", self.run, "--setups", self.setups_file("[{")], "is not JSON"),
            (["load", self.run, "--setups", self.setups_file([{"direction": [0, 1, 0], "name": "x"}])],
             "the plan has no setup in direction [0, 1, 0]"),
            (["load", self.run, "--hold", "0,1", "--setups", self.setups_file([{"direction": [0, 0, 1], "name": "x"}])],
             "holds cannot go into the setups you stated"),
        ]
        for argv, said in cases:
            code, value = self.cli(argv, self.fusion())
            self.assertEqual(code, 1, argv)
            self.assertIn(said, value["error"])
        self.assertEqual(self.calls, [])

    def test_a_refusal_is_printed_compactly_with_a_non_zero_exit(self):
        code, value = self.cli(["load", self.run], self.fusion({"error": "setup 'Op2': off", "summary": SUMMARY}))
        self.assertEqual(code, 1)
        self.assertEqual((value["error"], value["summary"][0]["operations"]), ("setup 'Op2': off", 1))
        code, value = self.cli(["load", self.run], self.fusion({"error": "Name the part.", "choices": ["A", "B"]}))
        self.assertEqual((code, value), (1, {"error": "Name the part.", "choices": ["A", "B"], "result": self.result}))

    def test_the_operations_counted_are_those_the_kit_reports_on_and_what_went_with_a_setup_is_printed(self):
        summary = [dict(SUMMARY[0], passes=SUMMARY[0]["passes"] + [
            {"name": "3 Pocket", "kind": "pocket", "operations": [
                {"name": "3 Pocket", "strategy": "pocket2d", "isSuppressed": True},
                {"name": "3 Pocket (MW)", "strategy": "cld", "isProtected": True}]}])]
        removed = [{"setup": "1 +Z", "operations": ["agent drill"]}]
        code, value = self.cli(["load", self.run], self.fusion({"document": "d", "summary": summary,
                                                                "removedOwn": removed}))
        self.assertEqual(code, 0)
        # the protected one counts, as `check` counts it; the suppressed one and the note do not
        self.assertEqual((value["summary"][0]["operations"], value["summary"][0]["notes"]), (2, 1))
        self.assertEqual(value["removedOwn"], removed)

    def test_the_workholding_fact_is_printed(self):
        held = {"consideredByToolpath": False, "setupsWithFixtures": ["Op1"], "personSetups": ["Op1"], "note": "n"}
        code, value = self.cli(["load", self.run], self.fusion({"document": "d", "summary": SUMMARY,
                                                                "workholding": held}))
        self.assertEqual((code, value["workholding"]), (0, held))

    def test_frame_notes_are_printed_and_an_error_exits_non_zero(self):
        rows = [{"name": "2 −Z", "made": True, "frameNote": "setup '2 −Z': Fusion reads its WCS as ..."},
                {"name": "1 +Z", "made": True}]
        code, value = self.cli(["load", self.run], self.fusion({"document": "d", "setups": rows, "summary": []}))
        self.assertEqual((code, value["frameNotes"]), (0, [rows[0]["frameNote"]]))
        code, value = self.cli(["load", self.run], self.fusion({"document": "d", "setups": rows, "summary": [],
                                                                "error": "setup 'Op1': its stock was not set"}))
        self.assertEqual((code, value["error"]), (1, "setup 'Op1': its stock was not set"))

    def test_it_waits_for_the_result_fifteen_minutes_unless_told(self):
        waits = []
        original = fusion_run.loader_call

        def call(fusion, expression, read_only=False, result=None, wait_s=0):
            waits.append(wait_s)
            return original(fusion, expression, read_only, result, wait_s)
        fusion_run.loader_call = call
        self.addCleanup(setattr, fusion_run, "loader_call", original)
        self.cli(["load", self.run], self.fusion())
        self.cli(["load", self.run, "--timeout", "60"], self.fusion())
        self.assertEqual(waits, [900, 60])


class Document:
    """The operations of a document as `loader.status` and `loader.start_generation` see them:
    `(setup, name, strategy)`. An operation started reads as idle for `late` status reads, then
    as generating for `reads`; one of a setup in `stuck` generates for ever, one in `protected`
    reads so and is never started, and one in `refused` is never started though it reads as one
    Fusion generates (protected since the status read). The kit's calls in order are in `calls`."""

    def __init__(self, ops, reads=2, late=0, stuck=(), warned=(), protected=(), refused=()):
        self.ops, self.reads, self.late = ops, reads, late
        self.stuck, self.warned, self.protected = set(stuck), set(warned), set(protected)
        self.refused = set(refused)
        self.left = {}
        self.calls = []

    def __call__(self, name, args, kwargs):
        self.calls.append((name, args))
        if name == "start_generation":
            setup, path = args
            started = [n for s, n, k in self.ops
                       if s == setup and k != "manual" and n not in self.protected | self.refused]
            for op in started:
                self.left[op] = [False] * self.late + [True] * (10 ** 6 if setup in self.stuck else self.reads)
            write(path, {"generating": started, "started": len(started)})
        elif name == "status":
            rows = []
            for setup, op, strategy in self.ops:
                schedule = self.left.get(op)
                busy = bool(schedule) and schedule.pop(0)
                rows.append({"setup": setup, "name": op, "strategy": strategy, "isGenerating": busy,
                             "hasToolpath": schedule == [] or op in self.protected, "hasWarning": op in self.warned,
                             "isProtected": op in self.protected})
            write(args[0], {"operations": rows})

    def started(self):
        return [args[0] for name, args in self.calls if name == "start_generation"]


OPS = [("Op2", "1 Face", "face"), ("Op2", "2 Pocket", "pocket"), ("Op2", "3 Drill", "drill"),
       ("Op1", "4 Face", "face"), ("Op1", "5 Chamfer (note)", "manual"),
       ("Op3", "6 Bore", "bore"), ("Op3", "7 Contour", "contour2d")]


class Generating(Folder):
    def setUp(self):
        super().setUp()
        self.poll = fusion_run.POLL_S
        fusion_run.POLL_S = 0.01
        self.addCleanup(setattr, fusion_run, "POLL_S", self.poll)
        self.part = os.path.join(self.dir, "bracket")
        self.run = os.path.join(self.part, "run-3")
        self.fusion_dir = os.path.join(self.run, "fusion")
        os.makedirs(self.fusion_dir)

    def lines(self, argv, document):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = fusion_run.main(argv, FakeFusion(document))
        return code, [json.loads(line) for line in out.getvalue().splitlines()]

    def jsonl(self, path):
        with open(path, encoding="utf-8") as f:
            return [json.loads(line) for line in f]

    def test_the_order_is_the_documents_notes_suppressed_and_protected_aside_protected_counted(self):
        rows = [{"setup": s, "name": n, "strategy": k} for s, n, k in OPS]
        rows.append({"setup": "Op4", "name": "8 Off", "strategy": "face", "isSuppressed": True})
        rows.append({"setup": "Op5", "name": "9 Note", "strategy": "manual"})
        rows.append({"setup": "Op6", "name": "10 (MW)", "strategy": "cld", "isProtected": True})
        self.assertEqual(fusion_run.generation_order(rows), ["Op2", "Op1", "Op3"])
        self.assertEqual(fusion_run.tally(rows)["operations"], 7)  # the protected one counts (`fixes.counted`)

    def test_generate_reports_each_setup_as_it_finishes_then_a_summary(self):
        document = Document(OPS, warned={"7 Contour"})
        code, lines = self.lines(["generate", self.run], document)
        self.assertEqual(code, 0)
        self.assertEqual(document.started(), ["Op2", "Op1", "Op3"])
        self.assertEqual([(line["setup"], line["operations"], line["warnings"], line["noToolpath"])
                          for line in lines[:3]], [("Op2", 3, 0, 0), ("Op1", 1, 0, 0), ("Op3", 2, 1, 0)])
        self.assertTrue(all("started" not in line for line in lines))
        self.assertTrue(all(isinstance(line["seconds"], float) for line in lines[:3]))
        self.assertEqual({k: v for k, v in lines[3].items() if k != "seconds"},
                         {"setups": 3, "operations": 6, "warnings": 1, "noToolpath": 0})
        # The start of each setup is its own short call, after a status read showed the one before done.
        names = [name for name, _ in document.calls]
        self.assertEqual(names[:2], ["status", "start_generation"])
        self.assertEqual(document.calls[1][1][1], os.path.join(self.fusion_dir, "generate.json"))
        history = self.jsonl(os.path.join(self.fusion_dir, "status-history.jsonl"))
        self.assertEqual(len(history), names.count("status"))
        self.assertEqual({k: v for k, v in history[-1].items() if k != "at"},
                         {"generating": 0, "warnings": 1, "noToolpath": 0, "operations": 6})
        [timing] = self.jsonl(os.path.join(self.part, "timings.jsonl"))
        self.assertEqual((timing["command"], timing["ok"]), ("generate", True))
        self.assertEqual(set(timing), {"command", "started", "seconds", "ok"})

    def test_a_setup_still_generating_at_the_timeout_stops_generate(self):
        document = Document(OPS, stuck={"Op1"})
        code, lines = self.lines(["generate", self.run, "--timeout", "0.2"], document)
        self.assertEqual(code, 1)
        self.assertEqual(document.started(), ["Op2", "Op1"])  # Op3 not started
        self.assertEqual(lines[0]["setup"], "Op2")
        self.assertRegex(lines[1]["error"], r"^time ran out: setup 'Op1' has been generating for \d+ s and is not finished$")
        self.assertEqual((lines[1]["stillGenerating"], lines[1]["finished"], lines[1]["notStarted"]),
                         (["Op1 / 4 Face"], ["Op2"], ["Op3"]))
        self.assertEqual(self.jsonl(os.path.join(self.part, "timings.jsonl"))[0]["ok"], False)

    def test_the_last_setup_running_out_of_time_has_nothing_not_started(self):
        code, lines = self.lines(["generate", self.run, "--timeout", "0.2"], Document(OPS, stuck={"Op3"}))
        self.assertEqual((code, lines[-1]["setup"], lines[-1]["notStarted"]), (1, "Op3", []))

    def test_no_setup_is_started_once_the_time_is_up(self):
        fusion_run.POLL_S = 0.06  # Op2 is done at its third read, 0.12 s in, past the 0.1 s
        document = Document(OPS, reads=2)
        code, lines = self.lines(["generate", self.run, "--timeout", "0.1"], document)
        self.assertEqual(code, 1)
        self.assertEqual(document.started(), ["Op2"])
        self.assertEqual(lines[0]["setup"], "Op2")
        self.assertEqual(lines[-1], {"error": "time ran out before 'Op1' was started", "finished": ["Op2"],
                                     "notStarted": ["Op1", "Op3"]})

    def test_a_setup_fusion_has_not_begun_is_not_taken_for_finished(self):
        document = Document(OPS, late=1, reads=2)
        code, lines = self.lines(["generate", self.run], document)
        self.assertEqual(code, 0)
        statuses = [name for name, _ in document.calls]
        # After each start: idle, generating, generating, then idle.
        self.assertEqual(statuses[:6], ["status", "start_generation", "status", "status", "status", "status"])
        self.assertEqual([line["noToolpath"] for line in lines[:3]], [0, 0, 0])

    def test_a_setup_seen_idle_twice_after_its_start_is_finished(self):
        document = Document(OPS, reads=0)
        code, lines = self.lines(["generate", self.run], document)
        self.assertEqual(code, 0)
        self.assertEqual([name for name, _ in document.calls][:4], ["status", "start_generation", "status", "status"])

    def test_a_setup_of_protected_operations_is_not_started_or_counted(self):
        document = Document(OPS, protected={"4 Face"})
        code, lines = self.lines(["generate", self.run], document)
        self.assertEqual(code, 0)
        self.assertEqual(document.started(), ["Op2", "Op3"])
        self.assertEqual([line["setup"] for line in lines[:2]], ["Op2", "Op3"])
        self.assertEqual((lines[2]["setups"], lines[2]["operations"]), (2, 5))

    def test_a_setup_where_nothing_could_be_started_is_not_waited_for(self):
        document = Document(OPS, refused={"4 Face"})
        code, lines = self.lines(["generate", self.run], document)
        self.assertEqual(code, 0)
        self.assertEqual((lines[1]["setup"], lines[1]["started"]), ("Op1", 0))
        names = [name for name, _ in document.calls]
        op1 = [i for i, (name, args) in enumerate(document.calls) if name == "start_generation" and args[0] == "Op1"][0]
        self.assertEqual(names[op1 + 1], "start_generation")  # straight on to Op3

    def test_a_setup_refused_is_printed_with_a_non_zero_exit(self):
        def document(name, args, kwargs):
            if name == "status":
                write(args[0], {"operations": [{"setup": "Op1", "name": "1 Face", "strategy": "face"}]})
            else:
                write(args[1], {"error": "no setup is named 'Op1'", "setups": []})
        code, lines = self.lines(["generate", self.run], document)
        self.assertEqual((code, lines), (1, [{"error": "no setup is named 'Op1'", "setups": []}]))

    def test_wait_returns_once_nothing_is_generating(self):
        document = Document(OPS, reads=3)
        document.left = {"1 Face": [True] * 3, "6 Bore": [True]}
        code, [line] = self.lines(["wait", self.run], document)
        self.assertEqual((code, line["generating"]), (0, 0))
        self.assertEqual([name for name, _ in document.calls], ["status"] * 4)
        self.assertEqual(len(self.jsonl(os.path.join(self.fusion_dir, "status-history.jsonl"))), 4)

    def test_wait_says_what_is_still_generating_at_the_timeout(self):
        document = Document(OPS)
        document.left = {"1 Face": [True] * 10 ** 6}
        code, [line] = self.lines(["wait", self.run, "--timeout", "0.1"], document)
        self.assertEqual(code, 1)
        self.assertEqual((line["generating"], line["stillGenerating"]), (1, ["Op2 / 1 Face"]))
        self.assertIn("still generating after", line["error"])


class Journal(Folder):
    def test_check_notes_its_status_reads_and_its_timing(self):
        folder = os.path.join(self.dir, "bracket", "run-1", "fusion")
        write(os.path.join(folder, "import.json"), {"document": "bracket v3"})

        def loader(name, args, kwargs):
            if name == "status":
                write(args[0], {"operations": [{"setup": "Op1", "name": "1 Face", "strategy": "face",
                                                "hasToolpath": True}]})
            elif name == "fix_warnings":
                write(args[0], {"changed": []})
        with contextlib.redirect_stdout(io.StringIO()):
            fusion_run.main(["check", os.path.dirname(folder)], FakeFusion(loader))
        with open(os.path.join(folder, "status-history.jsonl"), encoding="utf-8") as f:
            [line] = [json.loads(x) for x in f]
        self.assertEqual(set(line), {"at", "generating", "warnings", "noToolpath", "operations"})
        with open(os.path.join(self.dir, "bracket", "timings.jsonl"), encoding="utf-8") as f:
            self.assertEqual(json.loads(f.read())["command"], "check")

    def test_a_run_given_as_dot_notes_its_timing_beside_the_parts_runs(self):
        folder = os.path.join(self.dir, "bracket", "run-1", "fusion")
        os.makedirs(folder)
        os.chdir(os.path.dirname(folder))
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            fusion_run.main(["wait", ".", "--timeout", "0"],
                            FakeFusion(lambda name, args, kwargs: write(args[0], {"operations": []})))
        self.assertTrue(os.path.isfile(os.path.join(self.dir, "bracket", "timings.jsonl")))
        self.assertTrue(os.path.isfile(os.path.join(folder, "status-history.jsonl")))

    def test_a_command_with_no_run_notes_no_timing(self):
        os.chdir(self.dir)
        self.cli(["which"], FakeFusion())
        self.assertEqual(os.listdir(self.dir), [])

    def test_a_load_that_fails_says_how_far_it_got(self):
        run = run_folder(self.dir)
        progress = os.path.join(run, "fusion", "progress.json")
        write(progress, {"done": 1, "total": 9, "on": "old load"})

        def loader(name, args, kwargs):
            write(progress, {"done": 40, "total": 90, "on": "Making 1 +Z, 7 Pocket"})
        code, value = self.cli(["load", run], FakeFusion(loader, ft.Outcome(False, "boom", "autodesk")))
        self.assertEqual(code, 1)
        self.assertEqual(value["error"], 'boom The load\'s last progress: '
                                         '{"done": 40, "total": 90, "on": "Making 1 +Z, 7 Pocket"}')
        code, value = self.cli(["load", run], FakeFusion(outcome=ft.Outcome(False, "boom", "autodesk")))
        self.assertEqual(value["error"], "boom")  # a progress file from before is not this load's

    def test_appends_never_fail(self):
        from engine import journal
        journal.append(os.path.join(self.dir, "missing", "x.jsonl"), {"a": 1})
        journal.append(self.dir, {"a": 1})  # a folder
        journal.append(None, {"a": 1})
        self.assertEqual(journal.timed(os.path.join(self.dir, "missing", "t.jsonl"), "x", lambda: 3), 3)
        self.assertEqual(os.listdir(self.dir), [])

    def test_a_command_that_raises_is_noted_as_failed(self):
        from engine import journal
        path = os.path.join(self.dir, "timings.jsonl")

        def boom():
            raise SystemExit("no runs")
        with self.assertRaises(SystemExit):
            journal.timed(path, "summary", boom)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(json.loads(f.read())["ok"], False)


if __name__ == "__main__":
    unittest.main()
