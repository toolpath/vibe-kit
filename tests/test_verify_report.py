"""The report's own decisions on small hand-built inputs: Fusion operations matched to actions,
Fusion findings against tp-rs's, the plan's unmachined regions against the measurements, and
actions without a toolpath."""

import json
import os
import subprocess
import sys
import tempfile
import unittest

import numpy as np

from verify import report

WCS_Z = {"origin": [0.0, 0.0, 0.0], "x_axis": [1.0, 0.0, 0.0], "z_axis": [0.0, 0.0, 1.0]}
# Machining from +X: the WCS's y is z × x = +Z of the part.
WCS_X = {"origin": [1.0, 2.0, 3.0], "x_axis": [0.0, 1.0, 0.0], "z_axis": [1.0, 0.0, 0.0]}
JOB = {
    "setups": [
        {"process": "Milling", "direction": [0, 0, 1], "wcs": WCS_Z},
        {"process": "Milling", "direction": [1, 0, 0], "wcs": WCS_X},
    ],
    "actions": [
        {"setup": 0, "intent": "Rough", "tool": "t", "radial_stock_to_leave": 0.127, "axial_stock_to_leave": 0.127},
        {"setup": 0, "intent": "Finish", "tool": "t"},
        {"setup": 1, "intent": "Rough", "tool": "t", "radial_stock_to_leave": 0.127, "axial_stock_to_leave": 0.127},
    ],
}
GCODE = "G90\nG0 X0 Y0 Z10\nG1 Z5 F100\nG1 X1\n"


def ops(*names):
    return [{"name": n, "operations": [{"name": n}]} for n in names]


class FusionMatching(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        for name in ("a.nc", "b.nc", "c.nc"):
            with open(os.path.join(self.tmp.name, name), "w") as f:
                f.write(GCODE)

    def tearDown(self):
        self.tmp.cleanup()

    def post(self, setups, rows):
        """Posted rows `(setup index, name, file)`, the setups named as `setups`."""
        return {"out_dir": self.tmp.name, "operations": [{"setup": setups[s], "name": n, "file": f} for s, n, f in rows]}

    def test_a_tilted_action_matches_through_the_summary_and_is_mapped_from_its_tool_frame(self):
        # One 3+2 setup along +Z: its third action tilted to a tool frame machining from +X.
        frames = [{"direction": [0, 0, 1], "frame": WCS_Z}, {"direction": [1, 0, 0], "frame": WCS_X}]
        job = {"setups": JOB["setups"][:1], "tool_frames": frames,
               "actions": [dict(a, setup=0, tool_frame=a["setup"]) for a in JOB["actions"]]}
        summary = [{"setup": "1 +Z", "fusion_setup": "1 +Z", "passes": [
            {"name": "Not calculated", "kind": None, "operations": [{"name": "Not calculated", "strategy": "manual"}]},
            *ops("1 Rough", "2 Finish", "3 Rough"),
        ]}]
        post = self.post(["1 +Z"], [(0, "1 Rough", "a.nc"), (0, "2 Finish", None), (0, "3 Rough (2)", "b.nc"), (0, "9 Extra", "c.nc")])
        post["operations"].insert(0, {"setup": "1 +Z", "name": "Not calculated", "strategy": "manual", "file": None})
        motions, skipped = report.fusion_motions(self.tmp.name, job, post, summary)
        self.assertEqual([(m.action, m.setup) for m in motions], [(0, 0), (2, 0)])
        self.assertEqual((motions[1].radial_stock, motions[1].axial_stock), (0.127, 0.127))
        # The tilted "3 Rough", renamed by Fusion, is posted along its tool frame's axes about the
        # setup's origin, as Fusion's G68.2 plane is, not its frame's own origin.
        np.testing.assert_allclose(motions[1].polylines[0].points, [[10, 0, 0], [5, 0, 0], [5, 1, 0]])
        np.testing.assert_allclose(motions[1].axis, [1, 0, 0])
        np.testing.assert_allclose(motions[0].polylines[0].points, [[0, 0, 10], [0, 0, 5], [1, 0, 5]])
        self.assertEqual(skipped, [
            {"operation": "1 +Z / 2 Finish", "reason": "no posted toolpath"},
            {"operation": "1 +Z / 9 Extra", "reason": "no matching action"},
        ])

    def test_a_summary_without_fusion_setups_names_its_own(self):
        summary = [{"setup": "1 +Z", "passes": ops("1 Rough", "2 Finish")}, {"setup": "2 +X", "passes": ops("1 Rough")}]
        motions, skipped = report.fusion_motions(self.tmp.name, JOB, self.post(["1 +Z", "2 +X"], [(1, "1 Rough", "b.nc")]), summary)
        self.assertEqual([m.action for m in motions], [2])
        self.assertEqual(skipped, [])

    def test_without_a_summary_by_setup_name_and_pass_number(self):
        post = self.post(["1 +Z", "2 +X", "3 −Y"], [(0, "2 Finish", "a.nc"), (1, "1 Rough", "b.nc"), (1, "2 Rough", "c.nc"), (2, "1 Rough", "c.nc")])
        post["operations"][0]["error"] = "refused"
        motions, skipped = report.fusion_motions(self.tmp.name, JOB, post)
        self.assertEqual([m.action for m in motions], [2])
        self.assertEqual([s["reason"] for s in skipped], ["post failed", "no matching action", "no matching action"])


def finding(check, region, value, within=0.05, side="toolpath"):
    return {"side": side, "check": check, "region": region, "detail": "d", "value": value, "within": within}


class AgainstTpRs(unittest.TestCase):
    def test_what_tp_rs_shows_too_is_left_out_unless_fusion_is_worse(self):
        tp_rs = [finding("gouge", 3, 0.10), finding("unmachined", 4, 2.0)]
        fusion = [finding("gouge", 3, 0.12, side="importer"), finding("unmachined", 4, 2.0, side="importer"),
                  finding("gouge", 5, 0.2, side="importer")]
        self.assertEqual([(f["check"], f["region"]) for f in report.against_tp_rs(fusion, tp_rs)], [("gouge", 5)])
        worse = report.against_tp_rs([finding("gouge", 3, 0.3, side="importer")], tp_rs)
        self.assertEqual([(f["side"], f["check"], f["region"]) for f in worse], [("importer", "worse in Fusion", 3)])


class PlanComparison(unittest.TestCase):
    def test_machined_after_all_only_where_the_measurements_say_so(self):
        result = {"regions": [
            {"region": 1, "uncut_fraction": 0.0, "rough_fraction": 0.0},
            # Under the least area, so in no list, but uncut.
            {"region": 2, "uncut_fraction": 0.01, "rough_fraction": 0.0},
            {"region": 3, "uncut_fraction": 0.0, "rough_fraction": 0.5},
        ]}
        out = report.plan_findings({1: "why", 2: "why", 3: "why", 4: "why"}, result)
        self.assertEqual([(f["detail"].split(":")[0], f["regions"]) for f in out],
                         [("machined after all", [1]), ("not checked", [4])])

    def test_nothing_without_a_check(self):
        self.assertEqual(report.plan_findings({1: "why"}, None), [])


class NoToolpath(unittest.TestCase):
    def test_an_action_with_no_points_is_a_finding_and_named_on_its_regions(self):
        with tempfile.TemporaryDirectory() as tmp:
            export = os.path.join(tmp, "part", "run-1", "cam-export")
            os.makedirs(export)
            columns = [{"name": n, "type": t, "width": w, "count": 0} for n, t, w in (("points", "f64", 3), ("feed_rate", "f64", 1), ("rapid", "u32", 1))]
            job = {
                "setups": [{"process": "Milling", "direction": [0, 0, 1], "wcs": WCS_Z}],
                "tools": {}, "initial_stock": {},
                "actions": [{"setup": 0, "intent": "Finish", "tool": "t", "features": ["f"],
                             "toolpath": {"file": "toolpaths/0.bin", "columns": columns, "sections": []}}],
            }
            with open(os.path.join(export, "job.json"), "w") as f:
                json.dump(job, f)
            with open(os.path.join(tmp, "part", "part.json"), "w") as f:
                json.dump({"features": [{"featureTag": "f", "regionIdxs": [7]}]}, f)
            out = report.report(os.path.join(tmp, "part", "run-1"))
        self.assertEqual([(f["side"], f["check"], f["operation"]) for f in out["findings"]], [("toolpath", "no toolpath", "0 Finish")])
        self.assertEqual(report.action_regions(job, {"features": [{"featureTag": "f", "regionIdxs": [7]}]}, [0]), {7: [0]})

    def test_an_unmachined_region_names_the_action_without_a_toolpath(self):
        row = {"region": 7, "uncut_mm": 2.0, "uncut_area_mm2": 5.0, "area_mm2": 5.0}
        result = {"parameters": {"gouge_tol_mm": 0.05, "uncut_tol_mm": 0.08}, "gouges": [], "unmachined": [row],
                  "left_at_stock": [], "shank_hits": [], "not_checked": []}
        [f] = report.surface_findings(result, "toolpath", {}, {}, {7: ["0 Finish"]})
        self.assertEqual((f["check"], f["operation"]), ("unmachined", "0 Finish"))



class FusionStatus(unittest.TestCase):
    def test_every_operation_but_a_note_or_a_suppressed_one_is_held_to_its_toolpath(self):
        ops = [{"name": n, "strategy": "face", **flags} for n, flags in (
            ("1 Face", {}), ("2 (note)", {"strategy": "manual"}), ("3 Off", {"isSuppressed": True}),
            ("4 (MW)", {"isProtected": True}),
            ("5 (MW)", {"isProtected": True, "hasToolpath": True, "isToolpathValid": True, "hasError": True,
                        "error": "bad"}))]
        found = report.import_findings(None, {"operations": ops}, None)
        self.assertEqual([(f["operation"], f["detail"]) for f in found],
                         [("1 Face", "no valid toolpath"), ("4 (MW)", "no valid toolpath"), ("5 (MW)", "hasError; bad")])


KIT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENTRY = os.path.join(KIT, "verify_report.py")


class FromAnyDirectory(unittest.TestCase):
    """`verify_report.py` runs from the person's project, with no PYTHONPATH."""

    def run_entry(self, *args, code=None):
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        command = [sys.executable, "-c", code, ENTRY, *args] if code else [sys.executable, ENTRY, *args]
        return subprocess.run(command, cwd=tempfile.mkdtemp(), env=env, capture_output=True, text=True)

    def test_it_runs_from_another_directory(self):
        done = self.run_entry("--help")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("run_dir", done.stdout)

    def test_a_missing_package_is_one_line_saying_how_to_install(self):
        # As the script runs, its folder first on the path, but with trimesh not found.
        hide = ("import importlib.util as u, os, runpy, sys; real = u.find_spec; "
                "u.find_spec = lambda n, *a: None if n == 'trimesh' else real(n, *a); "
                "sys.path.insert(0, os.path.dirname(sys.argv[1])); runpy.run_path(sys.argv[1], run_name='__main__')")
        done = self.run_entry("x", code=hide)
        self.assertEqual(done.returncode, 2)
        self.assertEqual(done.stderr, f"verify needs trimesh, not installed for this Python: "
                                      f"pip install -r {os.path.join(KIT, 'requirements.txt')}\n")
        # the module's own entry says the same; importing the package does not stop
        as_module = hide.replace("runpy.run_path(sys.argv[1], run_name='__main__')",
                                 "runpy.run_module('verify.report', run_name='__main__')")
        done = self.run_entry("x", code=as_module)
        self.assertEqual((done.returncode, done.stderr.startswith("verify needs trimesh")), (2, True))
        done = self.run_entry(code=hide.replace("runpy.run_path(sys.argv[1], run_name='__main__')",
                                                "import verify; print('imported')"))
        self.assertEqual((done.returncode, done.stdout), (0, "imported\n"), done.stderr)


if __name__ == "__main__":
    unittest.main()
