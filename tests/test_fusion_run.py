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
import zipfile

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
    call's result file, then answers with `outcome` (ok by default)."""

    def __init__(self, loader=None, outcome=None):
        self.loader = loader or (lambda name, args, kwargs: None)
        self.outcome = outcome
        self.runs = []

    def run(self, script, read_only=False, document=None, timeout=ft.CALL_S):
        self.runs.append((script, read_only))
        if CALL.search(script):
            self.loader(*loader_args(script))
        return self.outcome or ft.Outcome(True, "", "fake")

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
        with self.assertRaisesRegex(fusion_run.Failed, "did not answer"):
            fusion_run.loader_call(fusion, "load('/z', 'n', '/r')", result=self.result, wait_s=5)
        self.assertLess(time.monotonic() - start, 1)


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
                                      "setups": [{"name": "Op1", "made": True}], "summary": SUMMARY,
                                      "overlay": {"made": True, "regions": 9}})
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
                                 "setups": [{"name": "Op1", "made": True}], "overlay": True, "result": result,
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
        code, value = self.cli(["load", self.run], self.fusion({"error": "setup 'Op2': off", "summary": SUMMARY,
                                                                "overlay": {"made": False}}))
        self.assertEqual(code, 1)
        self.assertEqual((value["error"], value["overlay"], value["summary"][0]["operations"]),
                         ("setup 'Op2': off", False, 1))
        code, value = self.cli(["load", self.run], self.fusion({"error": "Name the part.", "choices": ["A", "B"]}))
        self.assertEqual((code, value), (1, {"error": "Name the part.", "choices": ["A", "B"], "result": self.result}))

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


if __name__ == "__main__":
    unittest.main()
