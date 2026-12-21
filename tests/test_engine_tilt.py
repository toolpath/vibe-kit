"""Native 3+2: the part's tilt, a setup's actions by tool direction, features stated from a
direction, vise fixtures, and gzip-encoded downloads.

    python3 -m unittest discover tests
"""

from __future__ import annotations

import contextlib
import gzip
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "engine"))

import api  # noqa: E402
import toolpath  # noqa: E402

UP, TOP, LEFT, RIGHT = {"x": 0, "y": 1, "z": 0}, {"x": 0, "y": 0, "z": 1}, {"x": -1, "y": 0, "z": 0}, {"x": 1, "y": 0, "z": 0}
PART = {"partId": "p", "regions": [{"idx": 0, "shapeKind": "Plane", "area": 4.0}],
        "features": [{"featureTag": "a1", "featureType": "face", "regionIdxs": [0], "machiningDirection": UP}]}


class Patched(api.Client):
    """A client that answers a part PATCH and its analysis, and keeps the PATCH bodies."""

    def __init__(self, part: api.Json) -> None:
        super().__init__("key", "http://localhost:0")
        self.served, self.bodies = part, []

    def _json(self, method: str, path: str, body: api.Json | None = None, **kw: object) -> api.Json:
        self.bodies.append(body)
        return {"jobId": "j", "partId": "p", "status": "queued"}

    def wait_for_job(self, job_id: str, on_update: object = None) -> api.Json:
        return {"jobUuid": job_id, "status": "succeeded"}

    def part(self, part_id: str, job_id: str | None = None) -> api.Json:
        return self.served

    def features(self, part_id: str, ids: list[str]) -> api.Json:
        return {"datasheets": [], "notFound": []}

    def thumbnail(self, part_id: str, job_id: str | None = None) -> bytes:
        return b""


class Tilt(unittest.TestCase):
    def test_the_tilt_goes_in_the_part_patch_beside_added_directions_and_zero_clears_it(self) -> None:
        client = Patched({})
        client.analyze("p", max_tilt_deg=0)
        client.analyze("p", directions=[RIGHT], max_tilt_deg=45.0)
        client.analyze("p", directions=[RIGHT])
        self.assertEqual(client.bodies, [{"maxTiltDeg": 0}, {"directions": [RIGHT], "maxTiltDeg": 45.0}, {"directions": [RIGHT]}])

    def test_directions_tilt_shows_the_tilt_and_the_directions_it_reaches(self) -> None:
        out = tempfile.mkdtemp()
        os.makedirs(os.path.join(out, "cron"))
        with open(os.path.join(out, "cron", "part.json"), "w", encoding="utf-8") as f:
            json.dump({"partId": "p"}, f)
        client = Patched({"partId": "p", "candidateDirections": [UP], "maxTiltDeg": 90, "tiltDirections": [LEFT]})
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            toolpath.add_directions(client, out, "cron", None, 90.0)
        self.assertEqual(client.bodies[0], {"maxTiltDeg": 90.0})
        shown = json.loads(printed.getvalue())
        self.assertEqual((shown["maxTiltDeg"], shown["tiltDirections"]), (90, [LEFT]))
        with open(os.path.join(out, "cron", "part.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["tiltDirections"], [LEFT])
        with self.assertRaises(SystemExit):
            toolpath.add_directions(client, out, "cron", None, 181.0)
        args = toolpath.parser().parse_args(["directions", "cron", "--tilt", "0"])
        self.assertEqual((args.tilt, args.add), (0.0, None))


def act(idx: int, tool: str, seconds: float, direction: dict | None = None) -> dict:
    return {"idx": idx, "intent": "Rough", "toolName": tool, "featureTags": ["a1"], "machiningTime": seconds,
            **({"direction": direction} if direction else {})}


# One +Y setup on a vise, machined from three tool directions: the plan's actions carry them,
# machining-time.json's do not.
DIRECTIONS = [LEFT, TOP, TOP, UP, LEFT, UP]
TILTED_PLAN = {
    "setups": [{"idx": 0, "direction": UP, "statedSetup": 0, "workholding": "syntheticVise",
                "viseGrip": {"min": 3, "max": 10}, "unmachined": [], "pinchPoints": [],
                "actions": [act(i, "T1", 0, d) for i, d in enumerate(DIRECTIONS)]}],
    "issues": [{"kind": "OutOfPlay", "area": 9.0, "regionCount": 4, "unattributedRegionCount": 2,
                "features": [{"featureTag": "a1", "cause": "ToolsRefused", "owed": ["Finish"], "rejections": []}]}],
}
TILTED_TIMES = {"totalMachiningTimeSeconds": 21.0, "setupCount": 1, "actionCount": 6,
                "setups": [{"idx": 0, "actions": [act(i, "T1", float(i + 1)) for i in range(6)]}]}


class TiltSummary(unittest.TestCase):
    def test_a_tilted_setup_lists_its_tool_directions_in_first_use_order_and_its_reorientations(self) -> None:
        s = toolpath.summarize(PART, TILTED_PLAN, TILTED_TIMES)
        self.assertEqual(s["setups"], [{
            "index": 0, "direction": "+Y", "statedSetup": 0, "actions": 6, "seconds": 21.0,
            "workholding": "syntheticVise", "viseGrip": {"min": 3, "max": 10},
            "tilts": [{"direction": "-X", "actions": 2, "seconds": 6.0}, {"direction": "+Z", "actions": 2, "seconds": 5.0},
                      {"direction": "+Y", "actions": 2, "seconds": 10.0}],
            "reorientations": 4,
        }])
        self.assertEqual(s["toolChanges"], 0)
        issue = s["issues"][0]
        self.assertEqual((issue["unattributedRegionCount"], issue["features"][0]["owed"]), (2, ["Finish"]))

    def test_a_plan_alone_reads_the_directions_off_its_own_actions(self) -> None:
        s = toolpath.summarize(PART, dict(TILTED_PLAN, setups=[dict(TILTED_PLAN["setups"][0], pinchPoints=[{"a": 1}])]), None)
        setup = s["setups"][0]
        self.assertEqual(setup["tilts"], [{"direction": "-X", "actions": 2}, {"direction": "+Z", "actions": 2},
                                          {"direction": "+Y", "actions": 2}])
        self.assertEqual((setup["reorientations"], setup["pinchPoints"]), (4, [{"a": 1}]))

    def test_an_untilted_setup_shows_no_tilts_with_or_without_directions_on_its_actions(self) -> None:
        for directions in ([UP, UP], [None, None]):
            plan = {"setups": [{"idx": 0, "direction": UP, "unmachined": [], "pinchPoints": [],
                                "actions": [act(i, "T1", 0, d) for i, d in enumerate(directions)]}]}
            times = {"setups": [{"idx": 0, "actions": [act(0, "T1", 1.0), act(1, "T2", 2.0)]}]}
            s = toolpath.summarize(PART, plan, times)
            self.assertEqual(s["setups"], [{"index": 0, "direction": "+Y", "actions": 2, "seconds": 3.0}])
            self.assertNotIn("unattributedRegionCount", json.dumps(s))

    def test_an_empty_action_between_two_of_one_direction_adds_no_reorientation(self) -> None:
        plan = {"setups": [{"idx": 0, "direction": UP, "actions": [act(i, "T1", 0, d) for i, d in enumerate([LEFT, UP, LEFT])]}]}
        times = {"setups": [{"idx": 0, "actions": [act(0, "T1", 1.0), dict(act(1, "T1", 0.0), empty=True), act(2, "T1", 2.0)]}]}
        self.assertEqual(toolpath.summarize(PART, plan, times)["setups"][0]["reorientations"], 0)

    def test_diff_reads_tilted_runs(self) -> None:
        a = toolpath.summarize(PART, {"setups": [{"idx": 0, "direction": UP}]}, None)
        b = toolpath.summarize(PART, TILTED_PLAN, TILTED_TIMES)
        self.assertEqual(toolpath.diff({}, {}, a, b)["actionCount"], {"old": 0, "new": 6})


# A completed spec as a tilted plan serves it, with a setup's own settings as a request may state them.
SPEC = {"preparationId": "ab", "skippedRegions": [], "regionThreading": [], "additionalDirections": [], "setups": [
    {"direction": UP, "exclusiveRegions": [], "machine": {"name": "M", "maxTiltDeg": 90}, "workholding": "syntheticVise",
     "viseGrip": {"min": 3, "max": 10}, "fallbackTools": True, "toolCrib": [{"kind": "implicit"}], "spoilboardHeight": None,
     "features": [{"regions": [32, 33], "featureType": "open_pocket", "direction": LEFT},
                  {"regions": [39], "featureType": "through_hole"},
                  {"regions": [29], "featureType": "face", "direction": RIGHT}]}]}


class StatedDirection(unittest.TestCase):
    def test_restating_keeps_feature_directions_and_setup_settings(self) -> None:
        spec, _ = toolpath.restate(SPEC, skip=[39], exclusive=[("1", [29])])
        self.assertEqual(spec["setups"][0]["features"], [SPEC["setups"][0]["features"][0], SPEC["setups"][0]["features"][2]])
        kept = {k: v for k, v in spec["setups"][0].items() if k not in ("features", "exclusiveRegions")}
        self.assertEqual(kept, {k: v for k, v in SPEC["setups"][0].items() if k not in ("features", "exclusiveRegions")})
        self.assertEqual(spec["regionThreading"], [])

    def test_spec_direction_states_the_features_of_the_same_invocation_from_it(self) -> None:
        part_dir = tempfile.mkdtemp()
        run = os.path.join(part_dir, "run-1")
        os.makedirs(run)
        for name, value in (("plan.json", {"planSpec": SPEC}), ("request.json", {"material": "Aluminum"})):
            with open(os.path.join(run, name), "w", encoding="utf-8") as f:
                json.dump(value, f)

        def spec(*argv: str) -> api.Json:
            return toolpath.spec_command(part_dir, None, toolpath.parser().parse_args(["spec", "cron", *argv]))

        result = spec("--feature", "1", "12", "22", "--type", "open_pocket", "--direction", "0", "0", "2")
        self.assertIn("setup 1 (+Y) must machine open_pocket of regions [12, 22] from +Z", result["changes"])
        with open(result["overrides"], encoding="utf-8") as f:
            features = json.load(f)["planSpec"]["setups"][0]["features"]
        self.assertEqual(features[-1], {"regions": [12, 22], "featureType": "open_pocket", "direction": {"x": 0.0, "y": 0.0, "z": 1.0}})
        self.assertEqual(features[0]["direction"], LEFT)
        self.assertEqual(spec()["setups"][0]["features"][0], "open_pocket regions 32, 33 from -X")
        with self.assertRaises(SystemExit):
            spec("--skip", "39", "--direction", "0", "0", "1")


class Served(api.Client):
    def __init__(self, setups: list) -> None:
        super().__init__("key", "http://localhost:0")
        self.setups = setups

    def machining_time(self, plan_id: str) -> api.Json:
        return {"setups": [{"idx": s["idx"]} for s in self.setups]}

    def toolpaths(self, plan_id: str) -> api.Json:
        return {"setups": self.setups, "camExports": []}


class Fixtures(unittest.TestCase):
    def test_each_vise_setup_saves_its_fixture(self) -> None:
        run, saved = tempfile.mkdtemp(), []
        setups = [{"idx": 0, "fixtureUrl": "f0"}, {"idx": 1, "fixtureUrl": None}, {"idx": 2, "fixtureUrl": "f2"}]
        with mock.patch.object(api, "download", lambda url, path: saved.append((url, os.path.basename(path)))), \
                contextlib.redirect_stderr(io.StringIO()):
            toolpath.save_toolpaths(Served(setups), run, "p")
        self.assertEqual(saved, [("f0", "fixture-setup-0.glb"), ("f2", "fixture-setup-2.glb")])

    def test_a_fixture_that_fails_to_download_is_a_warning_and_the_stock_is_still_saved(self) -> None:
        run, saved, err = tempfile.mkdtemp(), [], io.StringIO()

        def download(url: str, path: str) -> None:
            if url == "f0":
                raise api.ApiError("download fixture-setup-0.glb: 403 Forbidden", 403)
            saved.append(os.path.basename(path))

        client = Served([{"idx": 0, "fixtureUrl": "f0"}])
        client.toolpaths = lambda plan_id: {"setups": client.setups, "camExports": [], "initialStockUrl": "s.glb?sig"}  # type: ignore[method-assign]
        with mock.patch.object(api, "download", download), contextlib.redirect_stderr(err):
            toolpath.save_toolpaths(client, run, "p")
        self.assertEqual(saved, ["initial-stock.glb"])
        self.assertIn("warning: fixture-setup-0.glb not saved: download fixture-setup-0.glb: 403 Forbidden", err.getvalue())


class Response(io.BytesIO):
    def __init__(self, body: bytes, headers: dict) -> None:
        super().__init__(body)
        self.headers = headers


class Download(unittest.TestCase):
    def fetch(self, body: bytes, headers: dict) -> bytes:
        path = os.path.join(tempfile.mkdtemp(), "fixture-setup-0.glb")
        with mock.patch("urllib.request.urlopen", lambda url, timeout: Response(body, headers)):
            api.download("https://example.invalid/f", path)
        self.assertEqual(os.listdir(os.path.dirname(path)), ["fixture-setup-0.glb"])
        with open(path, "rb") as f:
            return f.read()

    def test_a_gzip_encoded_file_is_saved_decoded(self) -> None:
        packed = gzip.compress(b"glTF data")
        for encoding in ("gzip", "X-Gzip"):
            self.assertEqual(self.fetch(packed, {"Content-Encoding": encoding, "Content-Length": str(len(packed))}),
                             b"glTF data")

    def test_a_stream_that_does_not_decode_raises_naming_the_file_and_leaves_nothing(self) -> None:
        packed = gzip.compress(b"glTF data" * 50)
        corrupt = packed[:12] + bytes(b ^ 0xFF for b in packed[12:-8]) + packed[-8:]
        for body in (packed[: len(packed) // 2], corrupt, b"not gzip at all"):
            folder = tempfile.mkdtemp()
            served = Response(body, {"Content-Encoding": "gzip", "Content-Length": str(len(body))})
            with mock.patch("urllib.request.urlopen", lambda url, timeout: served), self.assertRaises(api.ApiError) as raised:
                api.download("https://example.invalid/f", os.path.join(folder, "fixture-setup-0.glb"))
            self.assertIn("download fixture-setup-0.glb: does not decode as gzip", str(raised.exception))
            self.assertEqual(os.listdir(folder), [])

    def test_a_plain_file_is_saved_as_served(self) -> None:
        self.assertEqual(self.fetch(b"PK zip", {"Content-Length": "6"}), b"PK zip")


class JobError(unittest.TestCase):
    def test_a_long_refused_plan_spec_error_is_kept_whole(self) -> None:
        error = ("refused_plan_spec: 1 statement of the plan spec refused: setup 0: feature 0 is machined from direction "
                 "[0, -1, 0], which is not one its setup, along [0, 1, 0], machines: beyond the `maxTiltDeg` of the "
                 "machine the setup runs on, or on a vacuum table, which does not tilt")
        failed = {"jobUuid": "j", "status": "failed", "error": error}
        client = Patched({})
        client.wait_for_job = mock.Mock(side_effect=api.JobFailed(failed))  # type: ignore[method-assign]
        path = os.path.join(tempfile.mkdtemp(), "error.json")
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            toolpath.wait(client, "j", path)
        self.assertEqual(json.loads(printed.getvalue())["error"], error)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["error"], error)


if __name__ == "__main__":
    unittest.main()
