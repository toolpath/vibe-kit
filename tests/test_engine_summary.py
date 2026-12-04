"""The runner's offline commands (summary, diff, regions) over small hand-built runs.

    python3 -m unittest discover tests
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "engine"))

import toolpath  # noqa: E402

PART = {
    "partId": "p",
    "regions": [
        {"idx": 0, "shapeKind": "Plane", "area": 100.0},
        {"idx": 1, "shapeKind": "Cylinder", "area": 30.0},
        {"idx": 2, "shapeKind": "Plane", "area": 12.5},
        {"idx": 3, "shapeKind": "Plane", "area": 990.0},
    ],
    "features": [
        {"featureTag": "abc", "featureType": "face", "regionIdxs": [0], "machiningDirection": {"x": 0, "y": 0, "z": 1}},
        {"featureTag": "1f", "featureType": "through_hole", "regionIdxs": [1], "machiningDirection": {"x": 0, "y": 0, "z": -1}},
        {"featureTag": "2e", "featureType": "wall", "regionIdxs": [2, 3], "machiningDirection": {"x": 1, "y": 0, "z": 0}},
    ],
}

PLAN = {
    "setups": [
        {"idx": 0, "direction": {"x": 0, "y": 0, "z": 1}, "unmachined": []},
        {"idx": 1, "direction": {"x": 0, "y": 0, "z": -1}, "unmachined": ["2e"]},
    ],
    "issues": [
        {"kind": "OutOfPlay", "area": 12.5, "regionCount": 1, "features": [{"featureTag": "2e", "cause": "ToolsRefused", "rejections": ["DiameterTooSmall"]}]}
    ],
}


def action(idx: int, tool: str, tags: list, seconds: float, empty: bool = False) -> dict:
    return {"idx": idx, "intent": "Rough", "toolName": tool, "featureTags": tags, "machiningTime": seconds, "empty": empty}


MACHINING = {
    "totalMachiningTimeSeconds": 16.0,
    "setupCount": 2,
    "actionCount": 4,
    "refusedCount": 0,
    "stock": {"resolved": {"lower": {"x": -1, "y": -1, "z": -2}, "upper": {"x": 9, "y": 4, "z": 3}}},
    "setups": [
        # Zero-padded as in the CAM export; the part writes it "abc".
        {"idx": 0, "actions": [action(0, "T1", ["0000000000000abc"], 5.0), action(1, "T1", ["abc"], 1.0)]},
        # Same tool across the setup change still counts as a change; "dead" is in no part feature.
        {"idx": 1, "actions": [action(0, "T1", ["1F"], 8.0), action(1, "T2", ["dead"], 2.0, empty=True)]},
    ],
}


class SummaryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.s = toolpath.summarize(PART, PLAN, MACHINING)

    def test_totals_and_setups(self) -> None:
        self.assertEqual(self.s["machiningSeconds"], 16.0)
        self.assertEqual(self.s["actionCount"], 4)
        self.assertEqual(
            self.s["setups"],
            [{"index": 0, "direction": "+Z", "actions": 2, "seconds": 6.0}, {"index": 1, "direction": "-Z", "actions": 2, "seconds": 10.0}],
        )
        self.assertEqual(self.s["stock"], {"x": 10, "y": 5, "z": 5})

    def test_tag_normalisation(self) -> None:
        self.assertEqual(toolpath.tag("0000000000000ABC"), "abc")
        self.assertEqual(toolpath.tag("0000"), "0")

    def test_tool_changes_count_setup_changes(self) -> None:
        self.assertEqual(self.s["tools"], ["T1", "T2"])
        self.assertEqual(self.s["toolChanges"], 2)

    def test_untouched_regions(self) -> None:
        untouched = self.s["untouchedRegions"]
        self.assertEqual([r["idx"] for r in untouched["regions"]], [2, 3])
        self.assertEqual(untouched["totalArea"], 1002.5)

    def test_unknown_tag_is_counted_not_fatal(self) -> None:
        self.assertEqual(self.s["unknownFeatureTags"], 1)

    def test_issues_unmachined_empty_longest(self) -> None:
        self.assertEqual(
            self.s["issues"][0]["features"],
            [{"featureTag": "2e", "type": "wall", "direction": "+X", "cause": "ToolsRefused", "rejections": ["DiameterTooSmall"]}],
        )
        self.assertEqual(self.s["unmachined"], [{"setup": 1, "features": [{"type": "wall", "regions": [2, 3]}]}])
        self.assertEqual(self.s["emptyActions"], [{"setup": 1, "idx": 1, "intent": "Rough", "tool": "T2"}])
        self.assertEqual([a["seconds"] for a in self.s["longestActions"]], [8.0, 5.0, 2.0, 1.0])


class BeforeLoading(unittest.TestCase):
    def test_actions_are_grouped_per_setup_by_intent_and_tool_largest_first(self):
        self.assertEqual(self.summary()["actionGroups"], [
            {"setup": 0, "direction": "+Z", "groups": [{"intent": "Rough", "tool": "T1", "actions": 2, "seconds": 6.0}],
             "groupsNotListed": 0},
            {"setup": 1, "direction": "-Z", "groups": [{"intent": "Rough", "tool": "T1", "actions": 1, "seconds": 8.0},
                                                       {"intent": "Rough", "tool": "T2", "actions": 1, "seconds": 2.0}],
             "groupsNotListed": 0},
        ])

    def summary(self, machining=MACHINING, plan=PLAN):
        return toolpath.summarize(PART, plan, machining)

    def many(self, walls: int, others: int) -> dict:
        """A run whose +Z setup finishes `walls` walls with one tool, then `others` actions each its own."""
        actions = [dict(action(i, "1/8 YG1", ["abc"], 1.0), intent="FinishWall") for i in range(walls)]
        actions += [dict(action(walls + i, f"T{i}", ["abc"], 1.0), intent=f"Kind{i}") for i in range(others)]
        return dict(MACHINING, actionCount=len(actions), setups=[{"idx": 0, "actions": actions}])

    def test_a_large_group_and_a_large_plan_are_flagged_before_loading(self):
        s = self.summary(self.many(36, 30), dict(PLAN, issues=[]))
        [group, plan] = s["flags"]
        self.assertEqual(group, "Setup 1 (+Z) has 36 FinishWall actions with tool 1/8 YG1: loading makes at least one "
                                "Fusion operation per action, so the import and generation will be slow.")
        self.assertEqual(plan, "The plan has 66 actions: loading makes at least one Fusion operation per action, so "
                               "the import and generation will be slow.")
        # Every group counts toward the flags; the listing is capped.
        listed = s["actionGroups"][0]
        self.assertEqual((len(listed["groups"]), listed["groupsNotListed"]), (toolpath.GROUPS_PER_SETUP, 23))
        self.assertEqual(listed["groups"][0], {"intent": "FinishWall", "tool": "1/8 YG1", "actions": 36, "seconds": 36.0})

    def test_a_group_at_the_limit_is_not_flagged(self):
        s = self.summary(self.many(toolpath.MANY_GROUP_ACTIONS, 0), dict(PLAN, issues=[]))
        self.assertEqual(s["flags"], [])

    def test_features_no_tool_could_cut_offer_the_fallback_tools_probe(self):
        # As plan.json states them: "ToolsRefused", with the reasons given or none.
        refused = {"kind": "OutOfPlay", "area": 1.0, "regionCount": 1,
                   "features": [{"featureTag": "1f", "cause": "ToolsRefused", "rejections": []}]}
        [flag] = self.summary(plan=dict(PLAN, issues=[*PLAN["issues"], refused]))["flags"]
        self.assertEqual(flag, "No tool in the library can cut 2 feature(s): through_hole -Z, wall +X "
                               "(ToolsRefused: DiameterTooSmall). A plan-only run with fallbackTools: true would name "
                               "the tools the Engine needs; it is a billed plan, so offer it to the person rather than "
                               "running it.")
        [flag] = self.summary(plan=dict(PLAN, issues=[refused]))["flags"]
        self.assertIn("(ToolsRefused). A plan-only run", flag)

    def test_long_runs_of_back_to_back_actions_with_one_tool_are_listed_per_setup(self):
        def run(tool, intents):
            return [dict(action(0, tool, ["abc"], 1.0), intent=i) for i in intents]

        first = run("T2", ["TraditionalRough"] * 5 + ["FinishWall"] * 4 + ["AdaptiveRough"])
        # One action with another tool ends the run; the same tool again starts a new one, too short.
        actions = first + run("T3", ["FinishFloor"]) + run("T2", ["FinishWall"] * 7)
        second = run("T2", ["FinishFloor"] * toolpath.SAME_TOOL_RUN)  # a setup change ends a run too
        machining = dict(MACHINING, setups=[{"idx": 0, "actions": actions}, {"idx": 1, "actions": second}])
        self.assertEqual(self.summary(machining)["sameToolRuns"], [
            {"setup": 0, "tool": "T2", "actions": 10, "kinds": {"TraditionalRough": 5, "FinishWall": 4, "AdaptiveRough": 1}},
            {"setup": 1, "tool": "T2", "actions": toolpath.SAME_TOOL_RUN, "kinds": {"FinishFloor": toolpath.SAME_TOOL_RUN}},
        ])

    def test_no_long_run_leaves_the_key_out(self):
        short = [dict(action(i, "T1", ["abc"], 1.0)) for i in range(toolpath.SAME_TOOL_RUN - 1)]
        self.assertNotIn("sameToolRuns", self.summary())
        self.assertNotIn("sameToolRuns", self.summary(dict(MACHINING, setups=[{"idx": 0, "actions": short}])))


class DiffTest(unittest.TestCase):
    def test_diff(self) -> None:
        a = toolpath.summarize(PART, PLAN, MACHINING)
        faster = dict(MACHINING, totalMachiningTimeSeconds=12.0, setups=[{"idx": 0, "actions": [action(0, "T3", ["abc", "1f", "2e"], 12.0)]}], setupCount=1, actionCount=1)
        b = toolpath.summarize(PART, dict(PLAN, setups=PLAN["setups"][:1], issues=[]), faster)
        d = toolpath.diff({"material": "Aluminum", "machine": {"maxRpm": 10000}}, {"material": "Aluminum", "machine": {"maxRpm": 12000}}, a, b)
        self.assertEqual(d["request"], {"machine": {"old": {"maxRpm": 10000}, "new": {"maxRpm": 12000}}})
        self.assertEqual(d["machiningSeconds"], {"old": 16.0, "new": 12.0, "delta": -4.0})
        self.assertEqual(d["setups"], {"old": ["+Z", "-Z"], "new": ["+Z"]})
        self.assertEqual(d["tools"], {"added": ["T3"], "removed": ["T1", "T2"]})
        self.assertEqual(d["untouchedArea"], {"old": 1002.5, "new": 0})
        self.assertNotIn("toolChanges", toolpath.diff({}, {}, a, a))
        self.assertEqual(toolpath.diff({}, {}, a, a), {})


class RegionsTest(unittest.TestCase):
    def test_kind_and_near_area(self) -> None:
        found = toolpath.regions(PART, kind="plane", near_area=20)
        self.assertEqual([r["idx"] for r in found], [2, 0, 3])

    def test_features_on_region(self) -> None:
        found = toolpath.regions(PART, region=3)
        self.assertEqual([f["featureTag"] for f in found], ["2e"])
        self.assertEqual(found[0]["regionIdxs"], [2, 3])




class PlanOnly(unittest.TestCase):
    def test_a_run_planned_alone_is_summarized_from_its_plan_without_times(self):
        part = {"features": [{"featureTag": "a1", "featureType": "face", "regionIdxs": [0]}],
                "regions": [{"idx": 0, "shapeKind": "Plane", "area": 4.0}, {"idx": 1, "shapeKind": "Plane", "area": 2.0}]}
        plan = {"setups": [{"idx": 0, "direction": {"x": 0, "y": 0, "z": 1},
                            "actions": [{"idx": 0, "intent": "Rough", "toolName": "T1", "featureTags": ["a1"]}]}]}
        s = toolpath.summarize(part, plan, None)
        self.assertTrue(s["toolpaths"].startswith("not calculated"))
        self.assertIsNone(s["machiningSeconds"])
        self.assertEqual((s["setupCount"], s["actionCount"], s["tools"]), (1, 1, ["T1"]))
        self.assertEqual(s["setups"], [{"index": 0, "direction": "+Z", "actions": 1}])
        self.assertEqual((s["longestActions"], s["untouchedRegions"]["totalArea"]), ([], 2.0))
        timed = toolpath.summarize(part, plan, {"totalMachiningTimeSeconds": 9.0, "setups": [
            {"idx": 0, "actions": [{"idx": 0, "toolName": "T1", "featureTags": ["a1"], "machiningTime": 9.0}]}]})
        self.assertEqual((timed["toolpaths"], timed["machiningSeconds"], timed["setups"][0]["seconds"]), ("calculated", 9.0, 9.0))
        self.assertEqual(toolpath.diff({}, {}, s, timed)["machiningSeconds"], {"old": None, "new": 9.0})



class Restate(unittest.TestCase):
    X, BACK = {"x": 1, "y": 0, "z": 0}, {"x": -1, "y": 0, "z": 0}

    def spec(self):
        return {"preparationId": "ab", "skippedRegions": [], "additionalDirections": None, "setups": [
            {"direction": self.X, "exclusiveRegions": [], "features": [
                {"regions": [0, 1, 2], "featureType": "profile"}, {"regions": [9], "featureType": "through_hole"}]},
            {"direction": self.BACK, "exclusiveRegions": [], "features": [
                {"regions": [4, 6, 65], "featureType": "open_pocket"}]},
        ]}

    def test_regions_grouped_into_one_feature_leave_the_features_they_came_from(self):
        spec, notes = toolpath.restate(self.spec(), features=[("auto", [0, 1, 4, 6, 65], None)])
        first, second = spec["setups"]
        # the setup that held most of them takes the feature; what is left of the profile is the planner's
        self.assertEqual(first["features"], [{"regions": [9], "featureType": "through_hole"}])
        self.assertEqual(second["features"], [{"regions": [0, 1, 4, 6, 65]}])
        self.assertEqual(len(notes), 3)
        self.assertIn("setup 2 (-X) must machine one feature of regions [0, 1, 4, 6, 65]", notes[-1])
        typed, _ = toolpath.restate(self.spec(), features=[("1", [9, 4], "pocket")])
        self.assertEqual(typed["setups"][0]["features"][-1], {"regions": [4, 9], "featureType": "pocket"})
        self.assertEqual(typed["setups"][1]["features"], [])

    def test_skipping_exclusive_and_added_setups(self):
        spec, notes = toolpath.restate(self.spec(), skip=[9, 4], exclusive=[("2", [6])],
                                       add_setups=[{"x": 0, "y": 1, "z": 0}])
        self.assertEqual(spec["skippedRegions"], [4, 9])
        self.assertEqual(spec["setups"][0]["features"], [{"regions": [0, 1, 2], "featureType": "profile"}])
        self.assertEqual((spec["setups"][1]["features"], spec["setups"][1]["exclusiveRegions"]), ([], [6]))
        self.assertEqual((len(spec["setups"]), spec["setups"][2]["direction"]), (3, {"x": 0, "y": 1, "z": 0}))
        back, _ = toolpath.restate(spec, unskip=[9], features=[("3", [4], None)])
        self.assertEqual((back["skippedRegions"], back["setups"][2]["features"]), ([], [{"regions": [4]}]))
        self.assertEqual(self.spec(), self.spec())   # the spec passed in is not changed
        with self.assertRaises(SystemExit):
            toolpath.restate(self.spec(), features=[("5", [0], None)])
        with self.assertRaises(SystemExit):
            toolpath.restate(self.spec(), features=[("auto", [77], None)])

    def test_the_restated_request_keeps_everything_but_what_it_stated_about_the_plan(self):
        request = {"machine": {"maxRpm": 1}, "setupPlan": {}, "doneRegions": {}, "planSpec": {"old": 1}}
        self.assertEqual(toolpath.restated_request(request, {"new": 1}), {"machine": {"maxRpm": 1}, "planSpec": {"new": 1}})
        self.assertEqual(toolpath.spec_outline(self.spec())["setups"][1],
                         {"setup": 2, "direction": "-X", "exclusiveRegions": [], "features": ["open_pocket regions 4, 6, 65"]})


class Directions(unittest.TestCase):
    def test_what_a_plan_can_state_and_what_can_be_added(self):
        up, down, side = {"x": 0, "y": 1, "z": 0}, {"x": 0, "y": -1, "z": 0}, {"x": 1, "y": 0, "z": 0}
        part = {"preparationId": "ab", "candidateDirections": [down, up], "addedDirections": [up],
                "discoveredDirections": [down, side, up]}
        self.assertEqual(toolpath.directions(part),
                         {"preparationId": "ab", "candidates": [down, up], "added": [up], "canAdd": [side]})
        self.assertEqual(toolpath.directions({})["canAdd"], [])

    def test_a_direction_of_any_length_is_made_unit(self):
        self.assertEqual(toolpath.unit([0, 2, 0]), {"x": 0.0, "y": 1.0, "z": 0.0})
        with self.assertRaises(SystemExit):
            toolpath.unit([0, 0, 0])


class Timings(unittest.TestCase):
    def test_a_command_with_a_part_notes_its_timing_in_the_parts_folder(self) -> None:
        out = tempfile.mkdtemp()
        part = os.path.join(out, "bracket")
        os.makedirs(part)
        with open(os.path.join(part, "part.json"), "w", encoding="utf-8") as f:
            json.dump(PART, f)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(toolpath.main(["--out", out, "directions", "bracket"]), 0)
            with self.assertRaises(SystemExit):
                toolpath.main(["--out", out, "summary", "bracket"])  # no runs
        with open(os.path.join(part, "timings.jsonl"), encoding="utf-8") as f:
            lines = [json.loads(line) for line in f]
        self.assertEqual([(t["command"], t["ok"]) for t in lines], [("directions", True), ("summary", False)])
        self.assertEqual(toolpath.timings_path(toolpath.parser().parse_args(["--out", out, "library", "l.json"])),
                         None)
        self.assertEqual(toolpath.timings_path(toolpath.parser().parse_args(["--out", out, "analyze", "a/b.step"])),
                         os.path.join(out, "b", "timings.jsonl"))


if __name__ == "__main__":
    unittest.main()
