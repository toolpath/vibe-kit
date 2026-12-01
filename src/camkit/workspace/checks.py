"""Shop checks run in Python before a plan is applied. Pure: no I/O.

The first check is the machine spindle limit. The cap is the machine limit from
``shop.toml`` ``[machine].max_rpm`` (``MachineLimits.max_rpm``, rpm), never a
tool or preset value. An action whose planned spindle exceeds it is blocked,
including an action whose spindle came from a library preset. A zero, missing
or nonfinite spindle is a finding of its own, so a required measurement is
never silently passed.

Findings are shop findings. They are distinct from part DFM findings and from
kernel-reported ``plan.issues`` and ``plan.shortfalls``: separate types, never
merged into ``Shortfalls``. Every finding names a versioned rule
(``rule_id`` and ``RULES_VERSION``) and the measurements it used.

``Findings.status`` separates "passed" from "not_checked": with no cap supplied
nothing is checked and the result says so.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Final, Literal

from camkit.engine import Action, Plan, Records
from camkit.errors import InvalidInput
from camkit.ids import ActionId, PlanId, ToolKey

RULES_VERSION: Final = "1"
"""Version of the shop rules in this module; bump when a rule's meaning changes."""

RULE_MACHINE_SPINDLE_LIMIT: Final = "shop.machine.spindle_limit"
"""Planned spindle exceeds the machine's ``[machine].max_rpm``."""

RULE_MACHINE_SPINDLE_MEASUREMENT: Final = "shop.machine.spindle_measurement"
"""Spindle speed is zero, negative, missing or nonfinite, so it cannot be checked."""

MISSING_SPINDLE_SPEED: Final = "missing_spindle_speed"

type Severity = Literal["blocks_action"]
type SpindleSource = Literal["explicit_parameter", "library_preset", "unrecorded"]
"""Where the observed spindle came from. A plan does not record this, so the
default is ``unrecorded``; a caller that knows (for example the apply stage)
passes it."""
type MeasurementProblem = Literal["missing", "zero", "negative", "nonfinite"]
type Status = Literal["passed", "blocked", "not_checked"]


@dataclass(frozen=True, slots=True)
class Measurement:
    """One value a rule read, with its unit. ``value`` None means absent."""

    name: str
    value: float | None
    unit: str

    def text(self) -> str:
        v = "missing" if self.value is None else f"{self.value:g}"
        return f"{self.name}={v} {self.unit}"


@dataclass(frozen=True, slots=True)
class MachineLimitFinding:
    """An action's spindle exceeds the machine limit. Blocks that action."""

    plan_id: PlanId | None
    setup_idx: int
    action_id: ActionId
    tool_key: ToolKey | None
    observed_rpm: float
    allowed_rpm: int
    source: SpindleSource
    measurements: tuple[Measurement, ...]
    rule_id: str = RULE_MACHINE_SPINDLE_LIMIT
    rules_version: str = RULES_VERSION
    severity: Severity = "blocks_action"

    @property
    def finding_id(self) -> str:
        return f"{self.rule_id}:{self.action_id}"

    def line(self) -> str:
        return (
            f"{self.finding_id} setup {self.setup_idx} tool={self.tool_key} "
            f"observed {self.observed_rpm:g} rpm > allowed {self.allowed_rpm} rpm "
            f"(source {self.source}) blocks action"
        )


@dataclass(frozen=True, slots=True)
class MissingMeasurementFinding:
    """A required spindle measurement is zero, negative, missing or nonfinite,
    so the action cannot be checked against the cap. Blocks that action."""

    plan_id: PlanId | None
    setup_idx: int
    action_id: ActionId
    tool_key: ToolKey | None
    problem: MeasurementProblem
    allowed_rpm: int
    source: SpindleSource
    measurements: tuple[Measurement, ...]
    code: str = MISSING_SPINDLE_SPEED
    rule_id: str = RULE_MACHINE_SPINDLE_MEASUREMENT
    rules_version: str = RULES_VERSION
    severity: Severity = "blocks_action"

    @property
    def finding_id(self) -> str:
        return f"{self.rule_id}:{self.action_id}"

    def line(self) -> str:
        used = ", ".join(m.text() for m in self.measurements)
        return (
            f"{self.finding_id} setup {self.setup_idx} tool={self.tool_key} "
            f"{self.code} ({self.problem}; {used}) blocks action"
        )


type Finding = MachineLimitFinding | MissingMeasurementFinding


class Findings(Records[str, Finding]):
    """Shop findings of one check run, by ``finding_id``.

    Truthy when any finding exists. ``checked`` is False when no machine cap was
    supplied: an empty, unchecked result is not a pass.
    """

    __slots__ = ("allowed_rpm", "checked", "plan_id")

    def __init__(
        self,
        items: Iterable[Finding],
        *,
        allowed_rpm: int | None,
        plan_id: PlanId | None = None,
    ) -> None:
        super().__init__(items, key=lambda f: f.finding_id, label="finding")
        self.allowed_rpm = allowed_rpm
        self.checked = allowed_rpm is not None
        self.plan_id = plan_id

    @property
    def status(self) -> Status:
        if not self.checked:
            return "not_checked"
        return "blocked" if self else "passed"

    @property
    def machine_limits(self) -> tuple[MachineLimitFinding, ...]:
        return tuple(f for f in self if isinstance(f, MachineLimitFinding))

    @property
    def missing_measurements(self) -> tuple[MissingMeasurementFinding, ...]:
        return tuple(f for f in self if isinstance(f, MissingMeasurementFinding))

    def summary(self, limit: int = 10) -> str:
        head = f"shop machine check: {self.status}"
        if not self.checked:
            return head + " (no [machine].max_rpm supplied)"
        return f"{head} (allowed {self.allowed_rpm} rpm)\n" + super().summary(limit)


def blocked_action_ids(findings: Findings) -> frozenset[ActionId]:
    """Ids of the actions a finding blocks (all findings here block)."""
    return frozenset(f.action_id for f in findings if f.severity == "blocks_action")


def _validated_cap(max_rpm: int | None) -> int | None:
    if max_rpm is None:
        return None
    if isinstance(max_rpm, bool) or max_rpm <= 0:
        raise InvalidInput(
            "invalid_machine", "machine max_rpm must be a positive integer"
        )
    return max_rpm


def _check(
    action: Action,
    cap: int,
    plan_id: PlanId | None,
    source: SpindleSource,
) -> Finding | None:
    rpm = action.spindle_speed_rpm
    measurements = (
        Measurement("spindle_speed_rpm", rpm, "rpm"),
        Measurement("machine_max_rpm", float(cap), "rpm"),
    )
    problem: MeasurementProblem | None
    if rpm is None:
        problem = "missing"
    elif not math.isfinite(rpm):
        problem = "nonfinite"
    elif rpm == 0:
        problem = "zero"
    elif rpm < 0:
        problem = "negative"
    else:
        problem = None
    if problem is not None:
        return MissingMeasurementFinding(
            plan_id=plan_id,
            setup_idx=action.setup_idx,
            action_id=action.action_id,
            tool_key=action.tool_key,
            problem=problem,
            allowed_rpm=cap,
            source=source,
            measurements=measurements,
        )
    if rpm is not None and rpm > cap:
        return MachineLimitFinding(
            plan_id=plan_id,
            setup_idx=action.setup_idx,
            action_id=action.action_id,
            tool_key=action.tool_key,
            observed_rpm=rpm,
            allowed_rpm=cap,
            source=source,
            measurements=measurements,
        )
    return None


def check_action(
    action: Action,
    max_rpm: int | None,
    *,
    plan_id: PlanId | None = None,
    source: SpindleSource = "unrecorded",
) -> Findings:
    """Check one action against the machine cap (``[machine].max_rpm``).

    An observed spindle equal to the cap passes. ``max_rpm=None`` checks
    nothing and the result's status is ``not_checked``.
    """
    cap = _validated_cap(max_rpm)
    found = None if cap is None else _check(action, cap, plan_id, source)
    return Findings(() if found is None else (found,), allowed_rpm=cap, plan_id=plan_id)


def machine_limit_findings(
    plan: Plan,
    machine_max_rpm: int | None,
    *,
    sources: Mapping[ActionId, SpindleSource] | None = None,
) -> Findings:
    """Check every action of ``plan`` against the machine spindle cap.

    ``machine_max_rpm`` is ``[machine].max_rpm`` from shop.toml. The check reads
    the plan's effective spindle, so a spindle that came from a library preset
    is held to the same cap. ``sources`` optionally says where each action's
    spindle came from; absent entries are ``unrecorded``. Findings are separate
    from ``plan.issues`` and ``plan.shortfalls`` and never added to them.
    """
    cap = _validated_cap(machine_max_rpm)
    if cap is None:
        return Findings((), allowed_rpm=None, plan_id=plan.plan_id)
    known = sources or {}
    out: list[Finding] = []
    for action in plan.actions:
        found = _check(
            action, cap, plan.plan_id, known.get(action.action_id, "unrecorded")
        )
        if found is not None:
            out.append(found)
    return Findings(out, allowed_rpm=cap, plan_id=plan.plan_id)
