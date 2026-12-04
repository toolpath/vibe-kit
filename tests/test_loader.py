"""The loader's checks around its steps, without Fusion: a step that ends in another document says
so, a packaged tool writes its refusal instead of raising, and a library's tools are matched to a
run's plan.

    python3 -m unittest discover tests
"""

import json
import os
import tempfile
import unittest
import zipfile
from unittest import mock

import loader


class Documents:
    """The active document's name as each read finds it."""

    def __init__(self, *names):
        self.names = list(names)

    def __call__(self):
        return self.names.pop(0) if len(self.names) > 1 else self.names[0]


class KeepsDocument(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "result.json")

    def step(self, result):
        @loader.keeps_document
        def step(result_path):
            return loader.write(result_path, dict(result))
        return step

    def test_a_step_ending_in_its_own_document_is_left_alone(self):
        with mock.patch.object(loader, "active_document_name", Documents("Plate v2", "Plate v2")):
            self.assertEqual(self.step({"done": 1})(self.path), {"done": 1})

    def test_a_step_ending_in_another_document_says_so_in_its_result_and_file(self):
        with mock.patch.object(loader, "active_document_name", Documents("Plate", "Frame")):
            result = self.step({"done": 1})(result_path=self.path)
        self.assertEqual(result["documentChanged"], {"from": "Plate", "to": "Frame"})
        self.assertIn("Stop", result["error"])
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(json.load(f), result)

    def test_a_new_document_made_on_purpose_is_no_change(self):
        with mock.patch.object(loader, "active_document_name", Documents("Plate", "cron run-11")):
            self.assertNotIn("error", self.step({"newDocument": "cron run-11"})(self.path))

    def test_a_step_with_no_result_to_carry_it_raises(self):
        @loader.keeps_document
        def clear():
            return 3
        with mock.patch.object(loader, "active_document_name", Documents("Plate", "Frame")):
            with self.assertRaises(loader.Refusal) as caught:
                clear()
        # The sentence a step with a result puts in its `error`, and what changed.
        with mock.patch.object(loader, "active_document_name", Documents("Plate", "Frame")):
            error = self.step({})(self.path)
        self.assertEqual(str(caught.exception), error["error"])
        self.assertEqual(caught.exception.details, {"documentChanged": {"from": "Plate", "to": "Frame"}})
        with mock.patch.object(loader, "active_document_name", Documents("Plate", "Plate")):
            self.assertEqual(clear(), 3)


class Refusing(unittest.TestCase):
    def test_a_refusal_is_written_with_its_details_and_not_raised(self):
        path = os.path.join(tempfile.mkdtemp(), "out.json")

        @loader.refusing
        def tool(name, result_path):
            raise loader.Refusal(f"no library named {name!r}", choices=["local://a"])

        self.assertEqual(tool("x", path), {"error": "no library named 'x'", "choices": ["local://a"]})
        with open(path, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["choices"], ["local://a"])

        @loader.refusing
        def broken(result_path):
            raise RuntimeError("3 : export failed")

        self.assertEqual(broken(path), {"error": "RuntimeError: 3 : export failed"})


class LibraryToolsFor(unittest.TestCase):
    def test_a_library_file_is_matched_to_the_plan_beside_the_export(self):
        run = tempfile.mkdtemp()
        with open(os.path.join(run, "plan.json"), "w", encoding="utf-8") as f:
            json.dump({"tools": {"k1": {"source": {"kind": "fusion", "guid": "G1"}},
                                 "k2": {"source": {"kind": "synthesized"},
                                        "assembly": {"tool": {"name": "FlatSynth d3"}}}}}, f)
        library = os.path.join(run, "library.json")
        with open(library, "w", encoding="utf-8") as f:
            json.dump({"data": [{"guid": "g1", "type": "flat end mill"}]}, f)
        tools, report = loader.library_tools_for(os.path.join(run, "cam-export.zip"), library)
        self.assertEqual(tools, {"k1": {"guid": "g1", "type": "flat end mill"}})
        self.assertEqual(report, {"matched": 1, "rebuilt": ["FlatSynth d3"]})
        self.assertEqual(loader.library_tools_for("x.zip", None), (None, None))
        with self.assertRaises(ValueError):
            loader.library_tools_for(os.path.join(tempfile.mkdtemp(), "cam-export.zip"), library)

    def test_the_report_lists_library_tools_renumbered(self):
        export = os.path.join(tempfile.mkdtemp(), "cam-export.zip")
        with zipfile.ZipFile(export, "w") as z:
            z.writestr("manifest.json", json.dumps({"artifact": "cam_export", "format_version": 2}))
            z.writestr("job.json", json.dumps({"tools": {"k1": {"name": "A"}, "k2": {"name": "B"}},
                                               "actions": [{"tool": "k2"}, {"tool": "k1"}]}))
        tools = {k: {"post-process": {"number": 3}} for k in ("k1", "k2")}
        self.assertEqual(loader.library_report(export, tools, {"matched": 2, "rebuilt": []}),
                         {"libraryTools": {"matched": 2, "rebuilt": [], "renumbered": [{"tool": "A", "was": 3, "now": 4}]}})
        self.assertEqual(tools["k1"], {"post-process": {"number": 3}})
        self.assertEqual(loader.library_report(export, None, None), {})


class Progress(unittest.TestCase):
    def test_at_most_once_a_second_and_always_the_last_step(self):
        record = loader.progress_record(3, 10, "Making 1 +Z, 3 Pocket", 1000.0, None)
        self.assertEqual({k: record[k] for k in ("done", "total", "on")}, {"done": 3, "total": 10, "on": "Making 1 +Z, 3 Pocket"})
        self.assertRegex(record["updated"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d$")
        self.assertIsNone(loader.progress_record(4, 10, "x", 1000.5, 1000.0))
        self.assertIsNotNone(loader.progress_record(5, 10, "x", 1001.0, 1000.0))
        self.assertIsNotNone(loader.progress_record(10, 10, "x", 1000.1, 1000.0))

    def test_the_file_is_replaced_whole_and_throttled(self):
        folder = tempfile.mkdtemp()
        report = loader.progress_writer(os.path.join(folder, "fusion", "import.json"))
        path = os.path.join(folder, "fusion", "progress.json")
        with open(path, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["on"], "Starting")  # written as soon as it is made
        for done in range(1, 4):
            report(done, 5, f"step {done}")
        with open(path, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["on"], "Starting")  # the steps within the second
        report(5, 5, "last")
        with open(path, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["on"], "last")
        self.assertEqual(os.listdir(os.path.dirname(path)), ["progress.json"])

    def test_every_result_is_written_whole_through_a_file_beside_it(self):
        path = os.path.join(tempfile.mkdtemp(), "fusion", "status.json")
        replaced = []
        real = os.replace
        with mock.patch.object(loader.os, "replace", lambda a, b: (replaced.append((a, b)), real(a, b))):
            self.assertEqual(loader.write(path, {"operations": ["−Z"]}), {"operations": ["−Z"]})
        [(tmp, target)] = replaced
        self.assertEqual((os.path.dirname(tmp), target), (os.path.dirname(path), path))
        self.assertTrue(os.path.basename(tmp).startswith("status.json.") and tmp.endswith(".tmp"), tmp)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"operations": ["−Z"]})
        self.assertEqual(os.listdir(os.path.dirname(path)), ["status.json"])

    def test_a_held_result_is_replaced_after_a_retry_and_a_failed_write_leaves_no_temp_file(self):
        path = os.path.join(tempfile.mkdtemp(), "status.json")
        real, tries = os.replace, []

        def held(a, b, times):
            tries.append(a)
            if len(tries) <= times:
                raise PermissionError("held by a reader")
            return real(a, b)
        with mock.patch.object(loader, "REPLACE_WAIT_S", 0):
            with mock.patch.object(loader.os, "replace", lambda a, b: held(a, b, 2)):
                loader.write(path, {"a": 1})
            self.assertEqual(len(tries), 3)
            self.assertEqual(len(set(tries)), 1)  # one temp file, tried again
            tries.clear()
            with mock.patch.object(loader.os, "replace", lambda a, b: held(a, b, loader.REPLACE_TRIES)):
                with self.assertRaises(PermissionError):
                    loader.write(path, {"a": 2})
            self.assertEqual(len(tries), loader.REPLACE_TRIES)
        with mock.patch.object(loader.json, "dump", mock.Mock(side_effect=ValueError("no"))):
            with self.assertRaises(ValueError):
                loader.write(path, {"a": 3})
        self.assertEqual(os.listdir(os.path.dirname(path)), ["status.json"])
        with open(path, encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"a": 1})

    def test_a_write_that_fails_does_not_stop_the_load(self):
        folder = tempfile.mkdtemp()
        with open(os.path.join(folder, "fusion"), "w") as f:
            f.write("a file where the folder would be")
        loader.progress_writer(os.path.join(folder, "fusion", "import.json"))(1, 1, "x")


if __name__ == "__main__":
    unittest.main()
