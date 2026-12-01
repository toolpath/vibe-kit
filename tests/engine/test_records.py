"""Pure record behavior: direction matching, shortfalls, collections, plan
metrics."""

from __future__ import annotations

import math
from dataclasses import replace

import pytest

from camkit.engine import (
    Action,
    CalculatedAction,
    Feature,
    Features,
    Issue,
    Plan,
    Records,
    Region,
    Report,
    Setup,
    ToolpathResult,
)
from camkit.errors import EngineError, InvalidInput
from camkit.geometry import Vec3
from camkit.ids import (
    ActionId,
    FeatureId,
    FeatureTag,
    JobId,
    PartId,
    PlanId,
    RegionIndex,
    ReportId,
    ToolKey,
)


def report(*directions: Vec3) -> Report:
    return Report(
        part_id=PartId("p"),
        report_id=ReportId("r"),
        job_id=JobId("j"),
        kernel_version="k",
        preparation_id="prep",
        source_digest="d",
        filename=None,
        features=Features([]),
        regions=Records(
            [Region(RegionIndex(0), "Plane", 1.0, 0)],
            key=lambda g: g.idx,
            label="region",
        ),
        candidate_directions=directions,
        added_directions=(),
        discovered_directions=(),
        bounding_box_mm=None,
    )


def plan(unmachined: tuple[str, ...] = (), issues: tuple[Issue, ...] = ()) -> Plan:
    setup = Setup(
        idx=0,
        direction=Vec3(0, 0, 1),
        actions=Records([], key=lambda a: a.action_id, label="action"),
        unmachined=tuple(FeatureTag(t) for t in unmachined),
    )
    return Plan(
        plan_id=PlanId("plan"),
        part_id=PartId("p"),
        job_id=JobId("j"),
        report=report(Vec3(0, 0, 1)),
        kernel_version="k",
        preparation_id="prep",
        level="planned",
        material="Aluminum",
        workholding="thinAir",
        setups=Records([setup], key=lambda s: s.idx, label="setup"),
        tools=Records([], key=lambda t: t.key, label="tool"),
        unreadable_tool_keys=(),
        trimmed_features=Records([], key=lambda t: t.tag, label="trimmed feature"),
        trimmed_features_known=True,
        issues=Records(issues, key=lambda i: i.issue_id, label="issue"),
        skipped_regions=(),
        tool_library_ids=(),
    )


def test_direction_along_returns_exact_served_vector() -> None:
    served = Vec3(0.0, 1e-12, 1.0)
    r = report(served, Vec3(1, 0, 0))
    assert r.direction_along(Vec3(0, 0, 7)) is served


def test_direction_along_none_and_ambiguous() -> None:
    a = math.radians(0.05)
    r = report(Vec3(0, 0, 1), Vec3(0, math.sin(a), math.cos(a)), Vec3(1, 0, 0))
    with pytest.raises(InvalidInput) as e:
        r.direction_along(Vec3(0, 0, 1))
    assert e.value.code == "direction_ambiguous"
    assert len(e.value.choices) == 3
    assert r.direction_along(Vec3(0, 0, 1), tolerance_deg=0.01) == Vec3(0, 0, 1)
    with pytest.raises(InvalidInput) as e:
        r.direction_along(Vec3(0, 1, 0))
    assert e.value.code == "direction_not_candidate"
    assert "directions=" in e.value.message


def test_directions_a_plan_can_state_and_what_can_be_added() -> None:
    # vibe-kit f634300's known answer: a discovered direction that is already a
    # candidate is not offered again.
    up, down, side = Vec3(0, 1, 0), Vec3(0, -1, 0), Vec3(1, 0, 0)
    r = replace(
        report(down, up), added_directions=(up,), discovered_directions=(down, side, up)
    )
    d = r.directions()
    assert (d.preparation_id, d.candidates, d.added, d.can_add) == (
        "prep",
        (down, up),
        (up,),
        (side,),
    )
    assert report().directions().can_add == ()
    near = replace(report(up), discovered_directions=(Vec3(0, 1, 1e-7),))
    assert near.directions().can_add == ()
    assert "can add: 1\n  (1, 0, 0)" in d.summary()


def test_shortfalls_truthiness() -> None:
    assert not plan().shortfalls
    assert plan(unmachined=("00ab",)).shortfalls
    issue = Issue(0, "Unseen", 3.0, 1, (), 1)
    only_issue = plan(issues=(issue,))
    assert only_issue.shortfalls
    assert only_issue.shortfalls.issues == (issue,)
    both = plan(unmachined=("00ab",), issues=(issue,))
    assert len(both.shortfalls) == 2
    assert both.shortfalls.ids() == ("unmachined-0-00ab", "issue-0")
    assert "2 shortfalls" in both.shortfalls.summary()


def test_collection_contract() -> None:
    regions = Records(
        [Region(RegionIndex(i), "Plane", 1.0, i) for i in range(12)],
        key=lambda g: g.idx,
        label="region",
    )
    assert len(regions) == 12 and regions[RegionIndex(3)].idx == 3
    text = regions.summary(limit=2)
    assert text.startswith("12 regions:") and "10 more" in text
    assert repr(regions) == "<12 regions: 0, 1, 2, ...>"
    with pytest.raises(KeyError):
        regions[RegionIndex(99)]
    with pytest.raises(ValueError, match="duplicate"):
        Records([regions.at(0), regions.at(0)], key=lambda g: g.idx, label="region")


# -- plan metrics ----------------------------------------------------------------
# A part of four regions (mm²) and three features, planned from +Z then -Z:
#   region 0 Plane 100, 1 Cylinder 30, 2 Plane 12.5, 3 Plane 990;
#   abc face [0] +Z, 1f through hole [1] -Z, 2e wall [2, 3] +X.
# Setup 0 cuts abc twice with T1; setup 1 cuts 1f with T1, then "dead" (a tag
# in no feature) with T2. So regions 2 and 3 (1002.5 mm²) are untouched, and
# there are two tool changes: the setup change and T1 -> T2.

UP, DOWN = Vec3(0, 0, 1), Vec3(0, 0, -1)


def metrics_report() -> Report:
    regions = [
        Region(RegionIndex(i), kind, area, i)
        for i, (kind, area) in enumerate(
            [("Plane", 100.0), ("Cylinder", 30.0), ("Plane", 12.5), ("Plane", 990.0)]
        )
    ]
    features = [
        Feature(FeatureId("f-abc"), FeatureTag("abc"), "face", (RegionIndex(0),), UP),
        Feature(
            FeatureId("f-1f"), FeatureTag("1f"), "through_hole", (RegionIndex(1),), DOWN
        ),
        Feature(
            FeatureId("f-2e"),
            FeatureTag("2e"),
            "wall",
            (RegionIndex(2), RegionIndex(3)),
            Vec3(1, 0, 0),
        ),
    ]
    return replace(
        report(UP, DOWN),
        features=Features(features),
        regions=Records(regions, key=lambda g: g.idx, label="region"),
    )


type Step = tuple[str, str | None, tuple[str, ...]]


def metrics_plan(
    *setups: tuple[Vec3, list[Step]], kernel: str = "k", plan_id: str = "plan"
) -> Plan:
    """Each setup is (direction, [(tool name, tool key, feature tags), ...])."""
    built = []
    for s_idx, (direction, steps) in enumerate(setups):
        actions = [
            Action(
                action_id=ActionId(f"{plan_id}-{s_idx}-{i}"),
                idx=i,
                setup_idx=s_idx,
                intent="Rough",
                tool_name=name,
                feature_tags=tuple(FeatureTag(t) for t in tags),
                tool_key=None if key is None else ToolKey(key),
                spindle_speed_rpm=None,
                cutting_feed_rate_mm_per_min=None,
                stepdown_mm=None,
                stepover_mm=None,
            )
            for i, (name, key, tags) in enumerate(steps)
        ]
        built.append(
            Setup(
                idx=s_idx,
                direction=direction,
                actions=Records(actions, key=lambda a: a.action_id, label="action"),
                unmachined=(),
            )
        )
    return replace(
        plan(),
        plan_id=PlanId(plan_id),
        report=metrics_report(),
        kernel_version=kernel,
        setups=Records(built, key=lambda s: s.idx, label="setup"),
    )


def two_setups(kernel: str = "k") -> Plan:
    return metrics_plan(
        (UP, [("T1", "t1", ("abc",)), ("T1", "t1", ("abc",))]),
        (DOWN, [("T1", "t1", ("1f",)), ("T2", "t2", ("dead",))]),
        kernel=kernel,
    )


def test_untouched_regions_are_those_no_action_names() -> None:
    untouched = two_setups().untouched_regions
    assert untouched
    assert untouched.regions.ids() == (2, 3)
    assert untouched.area_mm2 == 1002.5
    assert untouched.unresolved_tags == ("dead",)
    text = untouched.summary()
    assert text.startswith("2 untouched regions: (1002 mm² no action names)")
    assert "1 action tag(s) unresolved" in text and "dead" in text


def test_untouched_regions_need_tags_that_join_the_report() -> None:
    with pytest.raises(EngineError) as e:
        _ = two_setups(kernel="other").untouched_regions
    assert e.value.code == "kernel_mismatch"


def test_tool_changes_count_new_tools_and_new_setups() -> None:
    assert two_setups().tool_changes == 2
    # The same name with another key (e.g. another stickout) is another tool;
    # an action without a key is known by its name.
    plan_ = metrics_plan(
        (
            UP,
            [
                ("T1", "t1", ()),
                ("T1", "t1-long", ()),
                ("T9", None, ()),
                ("T9", None, ()),
            ],
        )
    )
    assert plan_.tool_changes == 2
    assert metrics_plan((UP, [])).tool_changes == 0


def test_compare_reports_untouched_area_tool_changes_and_tools() -> None:
    one_pass = metrics_plan((UP, [("T3", "t3", ("abc", "1f", "2e"))]), plan_id="other")
    c = two_setups().compare(one_pass)
    assert (c.base_untouched, c.other_untouched) == ((2, 3), ())
    assert (c.base_untouched_area_mm2, c.other_untouched_area_mm2) == (1002.5, 0.0)
    assert (c.base_tool_changes, c.other_tool_changes) == (2, 0)
    assert (c.tools_added, c.tools_removed) == (("T3",), ("T1", "T2"))
    text = c.summary()
    assert "untouched regions: 2 (1002 mm²) -> 0 (0 mm²)" in text
    assert "tool changes: 2 -> 0" in text
    assert "tools added: T3; removed: T1, T2" in text


def calculated(
    setup: int,
    idx: int,
    seconds: float | None,
    *,
    empty: bool = False,
    refused: str | None = None,
) -> CalculatedAction:
    return CalculatedAction(
        action_id=ActionId(f"a-{setup}-{idx}"),
        setup_idx=setup,
        idx=idx,
        intent="Rough",
        tool_name="T1",
        feature_tags=(),
        machining_time_s=seconds,
        cutting_length_mm=None,
        path_length_mm=None,
        empty=empty,
        refused_reason=refused,
    )


def test_toolpath_result_time_refused_empty_and_longest() -> None:
    actions = [
        calculated(0, 0, 5.0),
        calculated(0, 1, 1.0),
        calculated(1, 0, 8.0),
        calculated(1, 1, 2.0, empty=True),
        calculated(1, 2, None, empty=True, refused="shaft_collision"),
    ]
    result = ToolpathResult(
        plan_id=PlanId("plan"),
        part_id=PartId("p"),
        job_id=JobId("j"),
        kernel_version="k",
        actions=Records(actions, key=lambda a: a.action_id, label="action"),
        cam_export_available=True,
    )
    assert result.machining_time_s == 16.0
    assert result.setup_times_s() == {0: 6.0, 1: 10.0}
    assert [a.action_id for a in result.refused] == ["a-1-2"]
    # A refused action is listed as refused, not also as empty.
    assert [a.action_id for a in result.empty] == ["a-1-1"]
    assert [a.machining_time_s for a in result.longest()] == [8.0, 5.0, 2.0, 1.0]
    assert [a.action_id for a in result.longest(2)] == ["a-1-0", "a-0-0"]
    text = result.summary()
    assert text.startswith("5 actions, 16 s machining (tool changes")
    assert "  setup 1: 10 s" in text
    assert "refused: 1" in text and "refused (shaft_collision)" in text
    assert "empty (no cutting move): 1" in text
    assert "refused=1" in repr(result)
