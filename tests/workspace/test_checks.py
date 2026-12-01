"""Shop machine-limit check: pure records in, findings out."""

from __future__ import annotations

import math

import pytest

from camkit.engine import (
    Action,
    Features,
    FusionToolSource,
    Issue,
    Plan,
    PlanTool,
    Records,
    Region,
    Report,
    Setup,
    ToolAssembly,
)
from camkit.errors import InvalidInput
from camkit.geometry import Vec3
from camkit.ids import (
    ActionId,
    FeatureTag,
    JobId,
    PartId,
    PlanId,
    RegionIndex,
    ReportId,
    ToolKey,
    ToolLibraryId,
)
from camkit.workspace.checks import (
    MISSING_SPINDLE_SPEED,
    RULE_MACHINE_SPINDLE_LIMIT,
    RULES_VERSION,
    Findings,
    MachineLimitFinding,
    MissingMeasurementFinding,
    blocked_action_ids,
    check_action,
    machine_limit_findings,
)

CAP = 8000


def action(
    n: int, rpm: float | None, *, setup: int = 0, tool: str | None = "t1"
) -> Action:
    return Action(
        action_id=ActionId(f"a{n}"),
        idx=n,
        setup_idx=setup,
        intent="drill",
        tool_name="Drill",
        feature_tags=(FeatureTag("ab"),),
        tool_key=None if tool is None else ToolKey(tool),
        spindle_speed_rpm=rpm,
        cutting_feed_rate_mm_per_min=300.0,
        stepdown_mm=None,
        stepover_mm=None,
    )


def make_plan(
    *rpms: float | None, issues: tuple[Issue, ...] = (), unmachined: bool = False
) -> Plan:
    """A plan with one setup per two actions, from a Fusion library preset tool."""
    actions = [action(i, rpm, setup=i // 2) for i, rpm in enumerate(rpms)]
    setups = [
        Setup(
            idx=s,
            direction=Vec3(0, 0, 1),
            actions=Records(
                [a for a in actions if a.setup_idx == s],
                key=lambda a: a.action_id,
                label="action",
            ),
            unmachined=(FeatureTag("cd"),) if unmachined and s == 0 else (),
        )
        for s in sorted({a.setup_idx for a in actions} or {0})
    ]
    tool = PlanTool(
        key=ToolKey("t1"),
        source=FusionToolSource(ToolLibraryId("lib"), 0, None),
        assembly=ToolAssembly(
            "Drill", "drill", "drill", 6.0, 20.0, 2, None, 40.0, None, 1
        ),
    )
    report = Report(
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
        candidate_directions=(Vec3(0, 0, 1),),
        added_directions=(),
        discovered_directions=(),
        bounding_box_mm=None,
    )
    return Plan(
        plan_id=PlanId("plan"),
        part_id=PartId("p"),
        job_id=JobId("j"),
        report=report,
        kernel_version="k",
        preparation_id="prep",
        level="planned",
        material="Aluminum",
        workholding="thinAir",
        setups=Records(setups, key=lambda s: s.idx, label="setup"),
        tools=Records([tool], key=lambda t: t.key, label="tool"),
        unreadable_tool_keys=(),
        trimmed_features=Records([], key=lambda t: t.tag, label="trimmed feature"),
        trimmed_features_known=True,
        issues=Records(issues, key=lambda i: i.issue_id, label="issue"),
        skipped_regions=(),
        tool_library_ids=(),
    )


def test_over_cap_blocks_with_observed_and_allowed() -> None:
    found = machine_limit_findings(make_plan(12000.0), CAP)
    assert found.status == "blocked"
    (f,) = found.machine_limits
    assert isinstance(f, MachineLimitFinding)
    assert (f.observed_rpm, f.allowed_rpm) == (12000.0, CAP)
    assert f.rule_id == RULE_MACHINE_SPINDLE_LIMIT == "shop.machine.spindle_limit"
    assert f.rules_version == RULES_VERSION
    assert f.severity == "blocks_action"
    assert (f.plan_id, f.setup_idx, f.action_id, f.tool_key) == (
        "plan",
        0,
        "a0",
        "t1",
    )
    assert {m.name: m.value for m in f.measurements} == {
        "spindle_speed_rpm": 12000.0,
        "machine_max_rpm": float(CAP),
    }
    assert blocked_action_ids(found) == {"a0"}
    assert "12000 rpm > allowed 8000 rpm" in found.summary()


def test_at_and_under_cap_pass() -> None:
    found = machine_limit_findings(make_plan(8000.0, 7999.9, 500.0), CAP)
    assert found.status == "passed"
    assert found.checked
    assert not found
    assert len(found) == 0
    assert blocked_action_ids(found) == frozenset()


def test_preset_derived_spindle_is_checked_and_source_recorded() -> None:
    plan = make_plan(24000.0)
    assert isinstance(plan.tools[ToolKey("t1")].source, FusionToolSource)
    found = machine_limit_findings(
        plan, CAP, sources={ActionId("a0"): "library_preset"}
    )
    assert found.machine_limits[0].source == "library_preset"
    unknown = machine_limit_findings(plan, CAP)
    assert unknown.machine_limits[0].source == "unrecorded"


@pytest.mark.parametrize(
    ("rpm", "problem"),
    [
        (None, "missing"),
        (0.0, "zero"),
        (-100.0, "negative"),
        (math.nan, "nonfinite"),
        (math.inf, "nonfinite"),
        (-math.inf, "nonfinite"),
    ],
)
def test_bad_spindle_is_its_own_finding(rpm: float | None, problem: str) -> None:
    found = machine_limit_findings(make_plan(rpm), CAP)
    assert found.status == "blocked"
    assert not found.machine_limits
    (f,) = found.missing_measurements
    assert isinstance(f, MissingMeasurementFinding)
    assert f.code == MISSING_SPINDLE_SPEED == "missing_spindle_speed"
    assert f.problem == problem
    assert f.allowed_rpm == CAP
    assert f.rule_id != RULE_MACHINE_SPINDLE_LIMIT
    assert blocked_action_ids(found) == {"a0"}
    assert "missing_spindle_speed" in found.summary()


def test_no_cap_is_not_checked_even_for_bad_values() -> None:
    found = machine_limit_findings(make_plan(99999.0, None, 0.0), None)
    assert found.status == "not_checked"
    assert not found.checked
    assert found.allowed_rpm is None
    assert len(found) == 0
    assert blocked_action_ids(found) == frozenset()
    assert "not_checked" in found.summary()
    assert check_action(action(0, 99999.0), None).status == "not_checked"


def test_invalid_cap_is_rejected() -> None:
    for bad in (0, -1, True):
        with pytest.raises(InvalidInput) as err:
            machine_limit_findings(make_plan(100.0), bad)
        assert err.value.code == "invalid_machine"


def test_several_actions_some_blocked() -> None:
    plan = make_plan(5000.0, 9000.0, 8000.0, None, 12000.0)
    found = machine_limit_findings(plan, CAP)
    assert found.status == "blocked"
    assert len(found) == 3
    assert blocked_action_ids(found) == {"a1", "a3", "a4"}
    assert [f.setup_idx for f in found] == [0, 1, 2]
    assert found.ids() == (
        "shop.machine.spindle_limit:a1",
        "shop.machine.spindle_measurement:a3",
        "shop.machine.spindle_limit:a4",
    )
    assert isinstance(found["shop.machine.spindle_limit:a4"], MachineLimitFinding)
    assert found.get("shop.machine.spindle_limit:a0") is None
    assert "a2" not in {f.action_id for f in found}


def test_summary_is_bounded() -> None:
    found = machine_limit_findings(make_plan(*([9000.0] * 12)), CAP)
    text = found.summary(limit=3)
    assert "12 findings:" in text
    assert "... 9 more" in text
    assert len(text.splitlines()) == 1 + 1 + 3 + 1


def test_check_action() -> None:
    over = check_action(action(1, 9000.0), CAP, source="explicit_parameter")
    assert over.status == "blocked"
    assert over.plan_id is None
    assert over.machine_limits[0].source == "explicit_parameter"
    assert check_action(action(1, 8000.0), CAP).status == "passed"
    assert (
        check_action(action(1, None, tool=None), CAP).missing_measurements[0].tool_key
        is None
    )


def test_findings_stay_distinct_from_plan_shortfalls() -> None:
    plan = make_plan(12000.0, unmachined=True)
    before = plan.shortfalls.ids()
    assert before  # the kernel reports an unmachined feature
    found = machine_limit_findings(plan, CAP)
    assert isinstance(found, Findings)
    assert not isinstance(found, type(plan.shortfalls))
    assert plan.shortfalls.ids() == before
    assert len(plan.issues) == 0
    assert all(not f.finding_id.startswith("unmachined") for f in found), (
        "machine findings never appear as shortfalls"
    )
    assert not any(s.shortfall_id in found for s in plan.shortfalls)
