"""Pure record behavior: direction matching, shortfalls, collections."""

from __future__ import annotations

import math

import pytest

from camkit.engine import (
    Features,
    Issue,
    Plan,
    Records,
    Region,
    Report,
    Setup,
)
from camkit.errors import InvalidInput
from camkit.geometry import Vec3
from camkit.ids import FeatureTag, JobId, PartId, PlanId, RegionIndex, ReportId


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
