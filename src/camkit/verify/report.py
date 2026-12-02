"""One motion check's findings, each on the side it comes from.

:func:`verify_motion` runs the surface check on Toolpath's own motion and, when
given, on Fusion's posted motion, then classifies:

- a finding in Toolpath's motion is the **plan**'s (origin ``plan``);
- one only in Fusion's motion, or worse there by more than its tolerance, is
  the **import**'s (origin ``import``);
- uncut surface the plan itself declares (its issues' features, setups'
  ``unmachined``, skipped regions, and unattributed issue regions inferred by
  count and area) is **expected-unmachined**, not a finding;
- whatever could not be checked is listed in ``not_checked`` with why, never
  dropped.

``MotionReport.not_verified`` says what no part of this check looks at. Never
read a report without findings as "collision-free".

Ported from toolpath/vibe-kit (``verify/report.py``), typed.
"""

from __future__ import annotations

import itertools
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass, replace
from typing import Final, Literal

from camkit._json import JSONValue
from camkit.cam_export import CamExport
from camkit.cam_export.records import MillingAction, MillingTool
from camkit.engine.records import Plan, Report
from camkit.ids import FeatureTag, RegionIndex
from camkit.maps import PartMaps

from .check import CheckParameters, RegionResult, SurfaceCheck, check
from .compare import Deviation, compare
from .motion import MOVE_KINDS, MoveKind, OperationMotion, Source, export_motions
from .surface import Surface

type Severity = Literal["error", "warning", "info"]
type Origin = Literal["plan", "import"]
type FindingKind = Literal[
    "gouge",
    "uncut",
    "left_at_stock",
    "shank_contact",
    "holder_contact",
    "rapid_collision",
    "no_motion",
    "deviation",
]

NOT_VERIFIED: Final[tuple[str, ...]] = (
    "Fixtures, vise, clamps and the table: no workholding is modelled, so no "
    "tool, holder or spindle collision with them (holder-to-fixture included) "
    "is checked.",
    "Machine kinematics: travel limits, rotary reach and the machine's own "
    "collisions; motion is checked in part coordinates only.",
    "Stock removal: no in-process stock is simulated. A tool, holder or rapid "
    "running into material an earlier pass left, or into the initial stock, is "
    "not caught; everything is checked against the finished part.",
    "Cutting conditions: feeds, speeds, engagement, deflection and breakage.",
    "Threads: taps and thread mills are not modelled.",
    "Posted output for a real machine: posting used Fusion's generic Fanuc post "
    "with no machine definition.",
)
NOT_PROOF: Final = (
    "Evidence about gouges, coverage and tool contact with the finished part "
    "only: never a claim that the program is collision-free or ready to run."
)


@dataclass(frozen=True, slots=True)
class FaceRef:
    """A Fusion face of the captured body a region maps to (``camkit.maps``)."""

    index: int
    confidence: str


@dataclass(frozen=True, slots=True)
class Finding:
    """One problem in one region (or operation), with what was measured.

    ``depth_mm``: gouge past the stock to leave, or contact depth.
    ``into_part_mm``: for a gouge, how far past the part's own surface.
    ``clearance_mm``: shank/holder clearance (reach-capped). ``area_mm2``:
    the area affected."""

    kind: FindingKind
    severity: Severity
    source: Source
    origin: Origin
    region: int | None
    operation: str | None
    action: int | None
    operation_id: int | None
    detail: str
    depth_mm: float | None = None
    into_part_mm: float | None = None
    area_mm2: float | None = None
    clearance_mm: float | None = None
    measure: str | None = None
    move: MoveKind | None = None
    shape: str | None = None
    faces: tuple[FaceRef, ...] = ()
    features: tuple[str, ...] = ()

    def line(self) -> str:
        where = f"region {self.region}" if self.region is not None else "-"
        if self.shape:
            where += f" ({self.shape})"
        if self.faces:
            where += " face " + "/".join(
                f"{f.index}:{f.confidence}" for f in self.faces
            )
        op = f" {self.operation}" if self.operation else ""
        return (
            f"{self.severity:7} {self.kind:15} {self.origin:6} {self.source:8} "
            f"{where}{op}: {self.detail}"
        )


@dataclass(frozen=True, slots=True)
class ExpectedUnmachined:
    """A region the plan says it leaves, with the plan's reason.
    ``confidence``: ``stated`` (named by the plan) or ``inferred`` (an issue's
    unattributed regions matched by count and area)."""

    region: int
    reason: str
    confidence: Literal["stated", "inferred"]
    uncut_area_mm2: float
    measured_machined: bool = False


@dataclass(frozen=True, slots=True)
class NotCheckedItem:
    """Something left out of the check, and why."""

    subject: str
    source: Source | Literal["surface"]
    reason: str

    def line(self) -> str:
        return f"{self.source} {self.subject}: {self.reason}"


@dataclass(frozen=True, slots=True)
class OperationSummary:
    source: Source
    name: str
    action: int | None
    operation_id: int | None
    tool: str
    moves: tuple[tuple[MoveKind, int], ...]
    fed_mm: float
    rapid_mm: float
    checked: bool
    findings: int
    notes: tuple[str, ...] = ()

    def line(self) -> str:
        moves = ", ".join(f"{n} {k}" for k, n in self.moves if n)
        state = "checked" if self.checked else "NOT checked"
        return (
            f"{self.source} {self.name!r}: {state}; {moves or 'no moves'}; fed "
            f"{self.fed_mm:.1f} mm, rapid {self.rapid_mm:.1f} mm; "
            f"{self.findings} findings"
        )


@dataclass(frozen=True, slots=True)
class RegionSummary:
    """One region's measures on one motion source."""

    source: Source
    region: int
    shape: str
    area_mm2: float
    samples: int
    gouge_mm: float
    uncut_area_mm2: float
    rough_area_mm2: float
    bare_fraction: float
    shank_clearance_mm: float
    holder_clearance_mm: float
    expected: str | None
    faces: tuple[FaceRef, ...] = ()


@dataclass(frozen=True, slots=True)
class MotionReport:
    """Findings per operation and region, what the plan expects to leave,
    what was not checked, and the motion comparison.

    ``confidence`` and ``caveats`` say how far to trust the numbers;
    ``not_verified`` what is outside the check altogether."""

    findings: tuple[Finding, ...]
    expected_unmachined: tuple[ExpectedUnmachined, ...]
    not_checked: tuple[NotCheckedItem, ...]
    operations: tuple[OperationSummary, ...]
    regions: tuple[RegionSummary, ...]
    deviations: tuple[Deviation, ...]
    parameters: CheckParameters
    samples: int
    spacing_mm: float
    sources: tuple[Source, ...]
    small_uncut_regions: int
    small_left_at_stock_regions: int
    confidence: str
    caveats: tuple[str, ...]
    seconds: float
    not_verified: tuple[str, ...] = NOT_VERIFIED

    @property
    def errors(self) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.severity == "error")

    @property
    def warnings(self) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.severity == "warning")

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for f in self.findings:
            out[f.kind] = out.get(f.kind, 0) + 1
        return out

    def of_region(self, region: int) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.region == region)

    def of_operation(self, name: str) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.operation == name)

    def max_gouge_mm(self, source: Source | None = None) -> float:
        return max(
            (
                f.depth_mm or 0.0
                for f in self.findings
                if f.kind == "gouge" and source in (None, f.source)
            ),
            default=0.0,
        )

    def summary(self, limit: int = 10) -> str:
        counts = self.counts()
        head = ", ".join(f"{n} {k}" for k, n in sorted(counts.items())) or "no findings"
        checked = sum(1 for o in self.operations if o.checked)
        lines = [
            f"motion check ({' + '.join(self.sources)}): {head}; "
            f"{len(self.expected_unmachined)} regions expected unmachined; "
            f"{len(self.not_checked)} not checked; {checked}/{len(self.operations)} "
            f"operations checked; {self.samples} samples at ~{self.spacing_mm:.2f} mm "
            f"in {self.seconds:.1f} s",
        ]
        ordered = sorted(
            self.findings,
            key=lambda f: (
                {"error": 0, "warning": 1, "info": 2}[f.severity],
                -(f.depth_mm or f.area_mm2 or 0.0),
            ),
        )
        lines += [f"  {f.line()}" for f in ordered[: max(0, limit)]]
        if len(ordered) > limit:
            lines.append(f"  ... {len(ordered) - limit} more findings")
        if self.small_uncut_regions:
            lines.append(
                f"  ({self.small_uncut_regions} regions uncut under "
                f"{self.parameters.min_area_mm2} mm² each, counted not listed)"
            )
        if self.small_left_at_stock_regions:
            lines.append(
                f"  ({self.small_left_at_stock_regions} regions left at stock under "
                f"{self.parameters.min_area_mm2} mm² each, counted not listed)"
            )
        for e in self.expected_unmachined[: max(0, limit)]:
            state = " (measured machined)" if e.measured_machined else ""
            lines.append(
                f"  expected unmachined: region {e.region}: {e.reason} "
                f"[{e.confidence}]{state}"
            )
        lines += [f"  deviation: {d.line()}" for d in self.deviations[: max(0, limit)]]
        lines += [f"  not checked: {n.line()}" for n in self.not_checked[:limit]]
        if len(self.not_checked) > limit:
            lines.append(f"  ... {len(self.not_checked) - limit} more not checked")
        lines.append(f"  confidence: {self.confidence}")
        lines += [f"  caveat: {c}" for c in self.caveats]
        lines.append(f"  not verified: {NOT_PROOF}")
        lines += [f"    - {n}" for n in self.not_verified]
        return "\n".join(lines)

    def to_json(self) -> JSONValue:
        return _json(self)


def _json(value: object) -> JSONValue:
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _json(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        return {str(k): _json(v) for k, v in value.items()}
    if isinstance(value, tuple | list):
        return [_json(v) for v in value]
    if value is None or isinstance(value, bool | int | float | str):
        return value
    return str(value)


# --------------------------------------------------------- expectations


def _regions_of(report: Report, tags: Iterable[str], plan: Plan | None) -> set[int]:
    """The regions of feature ``tags``: the report's features, else the plan's
    trimmed features (a feature as the plan reads it that the report lacks)."""
    out: set[int] = set()
    for tag in tags:
        found = [f for f in report.features if f.tag == tag]
        for f in found:
            out.update(int(r) for r in f.region_idxs)
        trimmed = (
            None
            if found or plan is None
            else plan.trimmed_features.get(FeatureTag(tag))
        )
        if trimmed is not None:
            out.update(int(r) for r in trimmed.region_idxs)
    return out


def plan_expectations(
    report: Report, plan: Plan, rows: Sequence[RegionResult]
) -> dict[int, tuple[str, Literal["stated", "inferred"]]]:
    """Regions the plan says it leaves, each with the plan's reason.

    Issues name features, not regions (Engine request 3); an issue's
    ``unattributed_region_count`` regions are inferred among the regions the
    check found uncut or bare and no feature explains, by count and area,
    only where exactly one set fits."""
    out: dict[int, tuple[str, Literal["stated", "inferred"]]] = {}
    for issue in plan.issues:
        for f in issue.features:
            for r in _regions_of(report, [f.tag], plan):
                out.setdefault(r, (f"{issue.kind} ({f.cause})", "stated"))
    for s in plan.setups:
        for tag in s.unmachined:
            for r in _regions_of(report, [tag], plan):
                out.setdefault(r, (f"unmachined in setup {s.idx}", "stated"))
    for r in plan.skipped_regions:
        out.setdefault(int(r), ("skipped by the plan", "stated"))
    area = {int(g.idx): g.area_mm2 for g in report.regions}
    left = {
        r.region
        for r in rows
        if r.uncut_area_mm2 > 0 or r.bare_fraction >= 0.5 or r.rough_area_mm2 > 0
    }
    for issue in plan.issues:
        count = issue.unattributed_region_count or 0
        if count <= 0:
            continue
        attributed = _regions_of(report, [f.tag for f in issue.features], plan)
        want = issue.area_mm2 - sum(area.get(r, 0.0) for r in attributed)
        candidates = sorted(r for r in left if r not in out and r in area)
        fits: list[tuple[int, ...]] = []
        if len(candidates) <= 24:
            for combo in itertools.combinations(candidates, count):
                got = sum(area[r] for r in combo)
                if abs(got - want) <= max(0.01, 1e-5 * abs(want)):
                    fits.append(combo)
                    if len(fits) > 1:
                        break
        if len(fits) == 1:
            for r in fits[0]:
                out[r] = (
                    f"{issue.kind}: one of the issue's {count} unattributed regions "
                    f"(by count and area, {want:.1f} mm²)",
                    "inferred",
                )
    return out


# ---------------------------------------------------------------- build


def _faces(maps: PartMaps | None, region: int) -> tuple[FaceRef, ...]:
    if maps is None or region < 0:
        return ()
    return tuple(
        FaceRef(int(link.target), str(link.confidence))
        for link in maps.region_faces.forward(RegionIndex(region))
    )


def _features(report: Report | None, region: int) -> tuple[str, ...]:
    if report is None:
        return ()
    return tuple(
        str(f.tag) for f in report.features if region in {int(r) for r in f.region_idxs}
    )


def _empty_action_regions(
    export: CamExport,
    report: Report | None,
    plan: Plan | None,
    motions: Sequence[OperationMotion],
) -> dict[int, tuple[int, ...]]:
    """Per region, the motions (indices) with no cutting move whose action
    machines a feature on it: the operations that should have reached it."""
    if report is None:
        return {}
    out: dict[int, list[int]] = {}
    for k, m in enumerate(motions):
        if m.has_cutting or m.action is None:
            continue
        action = export.actions[m.action]
        if not isinstance(action, MillingAction):
            continue
        for r in sorted(_regions_of(report, action.features, plan)):
            found = out.setdefault(r, [])
            if k not in found:
                found.append(k)
    return {r: tuple(k) for r, k in out.items()}


def _surface_findings(
    result: SurfaceCheck,
    motions: Sequence[OperationMotion],
    source: Source,
    expected: Mapping[int, tuple[str, str]],
    report: Report | None,
    maps: PartMaps | None,
    empty: Mapping[int, tuple[int, ...]] | None = None,
) -> tuple[list[Finding], int, int]:
    """The findings of one check, and how many regions were uncut and left
    at stock under the least area (counted, not listed). ``empty`` names, per
    region, the operations with no cutting move that machine it: they go on
    its uncut finding."""
    p = result.parameters
    out: list[Finding] = []
    small_uncut = small_rough = 0

    def op(i: int | None) -> tuple[str | None, int | None, int | None]:
        if i is None:
            return None, None, None
        m = motions[i]
        return m.name, m.action, m.operation_id

    def add(
        r: RegionResult,
        kind: FindingKind,
        severity: Severity,
        i: int | None,
        detail: str,
        *,
        depth_mm: float | None = None,
        into_part_mm: float | None = None,
        area_mm2: float | None = None,
        clearance_mm: float | None = None,
        measure: str | None = None,
        move: MoveKind | None = None,
        operation: str | None = None,
    ) -> None:
        name, action, oid = op(i) if operation is None else (operation, None, None)
        out.append(
            Finding(
                kind=kind,
                severity=severity,
                source=source,
                origin="plan" if source == "toolpath" else "import",
                region=r.region,
                operation=name,
                action=action,
                operation_id=oid,
                detail=detail,
                depth_mm=depth_mm,
                into_part_mm=into_part_mm,
                area_mm2=area_mm2,
                clearance_mm=clearance_mm,
                measure=measure,
                move=move,
                shape=r.shape,
                faces=_faces(maps, r.region),
                features=_features(report, r.region),
            )
        )

    for r in result.regions:
        if r.gouge_mm > p.gouge_tol_mm:
            into = r.gouge_into_part_mm > p.gouge_tol_mm
            what = (
                f"{r.gouge_into_part_mm:.3f} mm into the part"
                if into
                else "into the pass's own stock to leave only"
            )
            add(
                r,
                "gouge",
                "error" if into else "warning",
                r.gouge_operation,
                f"{r.gouge_mm:.3f} mm past the stock to leave ({what}) over "
                f"{r.gouge_area_mm2:.1f} mm² ({r.gouge_measure}"
                + (f", {r.gouge_move} move" if r.gouge_move else "")
                + ")",
                depth_mm=r.gouge_mm,
                into_part_mm=r.gouge_into_part_mm,
                area_mm2=r.gouge_area_mm2,
                measure=r.gouge_measure,
                move=r.gouge_move,
            )
        if r.rapid_operation is not None:
            add(
                r,
                "rapid_collision",
                "error",
                r.rapid_operation,
                f"a rapid move's tool is {r.rapid_mm:.3f} mm inside the part over "
                f"{r.rapid_area_mm2:.1f} mm²",
                depth_mm=r.rapid_mm,
                area_mm2=r.rapid_area_mm2,
                move="rapid",
            )
        if r.shank_operation is not None:
            add(
                r,
                "shank_contact",
                "error",
                r.shank_operation,
                f"the shank is {r.shank_mm:.3f} mm inside the part",
                depth_mm=r.shank_mm,
                clearance_mm=r.shank_clearance_mm,
            )
        if r.holder_operation is not None:
            add(
                r,
                "holder_contact",
                "error",
                r.holder_operation,
                f"the holder is {r.holder_mm:.3f} mm inside the part",
                depth_mm=r.holder_mm,
                clearance_mm=r.holder_clearance_mm,
            )
        if r.region in expected:
            continue
        if r.uncut_area_mm2 >= p.min_area_mm2:
            idle = (empty or {}).get(r.region, ())
            names = [motions[k].name for k in idle]
            add(
                r,
                "uncut",
                "warning",
                idle[0] if len(idle) == 1 else r.uncut_operation,
                f"no cutting move within {p.uncut_tol_mm} mm of its stock over "
                f"{r.uncut_area_mm2:.1f} of {r.area_mm2:.1f} mm² (up to "
                f"{r.uncut_mm:.3f} mm{'+' if r.uncut_mm >= p.reach_mm else ''})"
                + (f"; no toolpath: {', '.join(names)}" if names else ""),
                depth_mm=r.uncut_mm,
                area_mm2=r.uncut_area_mm2,
                operation=", ".join(names) if len(names) > 1 else None,
            )
        elif r.uncut_area_mm2 > 0:
            small_uncut += 1
        if r.rough_area_mm2 >= p.min_area_mm2:
            add(
                r,
                "left_at_stock",
                "warning",
                r.rough_operation,
                f"only passes leaving stock reached {r.rough_area_mm2:.1f} of "
                f"{r.area_mm2:.1f} mm² ({r.rough_stock_mm:.3f} mm left)",
                depth_mm=r.rough_stock_mm,
                area_mm2=r.rough_area_mm2,
            )
        elif r.rough_area_mm2 > 0:
            small_rough += 1
    return out, small_uncut, small_rough


def _against_toolpath(
    found: list[Finding],
    toolpath: list[Finding],
    measured: Sequence[RegionResult],
    p: CheckParameters,
) -> list[Finding]:
    """Fusion's findings less those Toolpath's motion shows as badly.

    Uncut and left at stock are held against what Toolpath's motion measured
    in the region, listed or not (an expected region is not listed); the other
    kinds against Toolpath's finding of the same kind there. A Fusion finding
    stays when Toolpath has none, or when it is deeper by more than its
    tolerance, goes further into the part by more than the gouge tolerance, or
    (uncut, left at stock) covers more than the least area and half again
    Toolpath's area.
    """
    base: dict[tuple[str, int | None], tuple[float | None, float | None, float]] = {
        (f.kind, f.region): (f.depth_mm, f.into_part_mm, f.area_mm2 or 0.0)
        for f in toolpath
        if f.kind not in ("uncut", "left_at_stock")
    }
    for r in measured:
        if r.uncut_area_mm2 > 0:
            base[("uncut", r.region)] = (r.uncut_mm, None, r.uncut_area_mm2)
        if r.rough_area_mm2 > 0:
            base[("left_at_stock", r.region)] = (
                r.rough_stock_mm,
                None,
                r.rough_area_mm2,
            )
    out: list[Finding] = []
    for f in found:
        twin = base.get((f.kind, f.region))
        if twin is None:
            out.append(f)
            continue
        depth, into, area = twin
        surface = f.kind in ("uncut", "left_at_stock")
        tol = p.uncut_tol_mm if surface else p.gouge_tol_mm
        a = f.depth_mm
        if a is not None and depth is not None and a > depth + tol:
            out.append(
                replace(f, detail=f"worse in Fusion: {f.detail}; Toolpath {depth:.3f}")
            )
        elif (f.into_part_mm or 0.0) > (into or 0.0) + p.gouge_tol_mm:
            out.append(
                replace(
                    f,
                    detail=f"worse in Fusion: {f.detail}; Toolpath "
                    f"{into or 0.0:.3f} mm into the part",
                )
            )
        elif surface and (f.area_mm2 or 0.0) > area + max(p.min_area_mm2, 0.5 * area):
            out.append(
                replace(
                    f, detail=f"larger in Fusion: {f.detail}; Toolpath {area:.1f} mm²"
                )
            )
    return out


def _summary_rows(
    result: SurfaceCheck,
    source: Source,
    expected: Mapping[int, tuple[str, str]],
    maps: PartMaps | None,
) -> list[RegionSummary]:
    return [
        RegionSummary(
            source=source,
            region=r.region,
            shape=r.shape,
            area_mm2=r.area_mm2,
            samples=r.samples,
            gouge_mm=r.gouge_mm,
            uncut_area_mm2=r.uncut_area_mm2,
            rough_area_mm2=r.rough_area_mm2,
            bare_fraction=r.bare_fraction,
            shank_clearance_mm=r.shank_clearance_mm,
            holder_clearance_mm=r.holder_clearance_mm,
            expected=expected[r.region][0] if r.region in expected else None,
            faces=_faces(maps, r.region),
        )
        for r in result.regions
    ]


def _operation_rows(
    motions: Sequence[OperationMotion],
    checked: set[int],
    findings: Sequence[Finding],
) -> list[OperationSummary]:
    out: list[OperationSummary] = []
    for i, m in enumerate(motions):
        counts, lengths = m.counts(), m.lengths()
        out.append(
            OperationSummary(
                source=m.source,
                name=m.name,
                action=m.action,
                operation_id=m.operation_id,
                tool=m.tool,
                moves=tuple((k, counts[k]) for k in MOVE_KINDS),
                fed_mm=round(lengths["feed"] + lengths["plunge"] + lengths["lead"], 2),
                rapid_mm=round(lengths["rapid"], 2),
                checked=i in checked,
                findings=sum(
                    1
                    for f in findings
                    if f.operation == m.name and f.source == m.source
                ),
                notes=m.notes,
            )
        )
    return out


def verify_motion(
    surface: Surface,
    export: CamExport,
    *,
    toolpath: Sequence[OperationMotion] | None = None,
    fusion: Sequence[OperationMotion] | None = None,
    fusion_not_checked: Sequence[NotCheckedItem] = (),
    report: Report | None = None,
    plan: Plan | None = None,
    maps: PartMaps | None = None,
    parameters: CheckParameters | None = None,
) -> MotionReport:
    """Check Toolpath's motion (default: every action of ``export``) and, when
    given, Fusion's posted motion, against ``surface``.

    ``report`` and ``plan`` give region shapes, features and what the plan
    expects to leave; ``maps`` the Fusion faces of each region. Fusion motions
    with no ``action`` or with unread constructs, and ``fusion_not_checked``
    (unmatched or unposted operations), are listed as not checked; Fusion
    coverage is then not judged."""
    started = time.monotonic()
    p = parameters or CheckParameters()
    tools: dict[str, MillingTool] = {
        str(k): t for k, t in export.tools.items() if isinstance(t, MillingTool)
    }
    box = export.initial_stock.box
    tp = tuple(toolpath) if toolpath is not None else export_motions(export)
    findings: list[Finding] = []
    not_checked: list[NotCheckedItem] = []
    operations: list[OperationSummary] = []
    regions: list[RegionSummary] = []
    deviations: list[Deviation] = []
    caveats: list[str] = []

    tp_result = check(surface, tp, tools, stock_box=box, parameters=p)
    expected: dict[int, tuple[str, str]] = {}
    if report is not None and plan is not None:
        expected = dict(plan_expectations(report, plan, tp_result.regions))
    bare = {r.region for r in tp_result.regions if r.bare_fraction >= 0.99}
    for r in sorted(bare - set(expected)):
        expected[r] = ("on the initial stock's face: bare stock", "stated")
    tp_found, small_uncut, small_rough = _surface_findings(
        tp_result,
        tp,
        "toolpath",
        expected,
        report,
        maps,
        _empty_action_regions(export, report, plan, tp),
    )
    for s in tp_result.skipped:
        not_checked.append(NotCheckedItem(tp[s.operation].name, "toolpath", s.reason))
    for m in tp:
        if not m.has_cutting:
            tp_found.append(
                Finding(
                    kind="no_motion",
                    severity="warning",
                    source="toolpath",
                    origin="plan",
                    region=None,
                    operation=m.name,
                    action=m.action,
                    operation_id=None,
                    detail="the action has no cutting move"
                    + (f" ({'; '.join(m.notes)})" if m.notes else ""),
                )
            )
    findings += tp_found
    checked_tp = set(range(len(tp))) - {s.operation for s in tp_result.skipped}
    operations += _operation_rows(tp, checked_tp, tp_found)
    regions += _summary_rows(tp_result, "toolpath", expected, maps)
    if tp_result.assumed_shanks:
        caveats.append(
            "no shaft stated for "
            + ", ".join(tp[i].name for i in tp_result.assumed_shanks)
            + ": the shank was taken as the cutter's diameter"
        )
    holderless = bool(tp_result.no_holders)
    if tp_result.no_holders:
        caveats.append(
            "no holder stated for "
            + ", ".join(tp[i].name for i in tp_result.no_holders)
            + ": the holder is not checked"
        )
    samples, spacing, seconds = tp_result.samples, tp_result.spacing_mm, 0.0

    sources: list[Source] = ["toolpath"]
    if fusion is not None:
        sources.append("fusion")
        not_checked += list(fusion_not_checked)
        usable: list[OperationMotion] = []
        for m in fusion:
            if m.action is None:
                not_checked.append(
                    NotCheckedItem(m.name, "fusion", "matches no export action")
                )
            elif m.unread:
                not_checked.append(
                    NotCheckedItem(
                        m.name,
                        "fusion",
                        "posted program has constructs the reader does not place: "
                        + "; ".join(m.unread),
                    )
                )
            else:
                usable.append(m)
        fu_result = check(surface, usable, tools, stock_box=box, parameters=p)
        holderless = holderless or bool(fu_result.no_holders)
        # Every region, expected or not: held against Toolpath's measures below.
        fu_found, _, _ = _surface_findings(
            fu_result,
            usable,
            "fusion",
            {},
            report,
            maps,
            _empty_action_regions(export, report, plan, usable),
        )
        for s in fu_result.skipped:
            not_checked.append(
                NotCheckedItem(usable[s.operation].name, "fusion", s.reason)
            )
        covered = {m.action for m in usable}
        missing = [m for m in tp if m.has_cutting and m.action not in covered]
        incomplete = bool(missing) or len(usable) < len(fusion) or fusion_not_checked
        if incomplete:
            fu_found = [f for f in fu_found if f.kind not in ("uncut", "left_at_stock")]
            why = [f"action {m.name} has no checked Fusion motion" for m in missing]
            why += [n.subject for n in not_checked if n.source == "fusion"]
            not_checked.append(
                NotCheckedItem(
                    "coverage",
                    "fusion",
                    "not judged, every operation's motion is needed: "
                    + "; ".join(why[:10]),
                )
            )
        fu_found = _against_toolpath(fu_found, tp_found, tp_result.regions, p)
        for m in usable:
            if not m.has_cutting:
                fu_found.append(
                    Finding(
                        kind="no_motion",
                        severity="warning",
                        source="fusion",
                        origin="import",
                        region=None,
                        operation=m.name,
                        action=m.action,
                        operation_id=m.operation_id,
                        detail="the posted operation has no cutting move"
                        + (f" ({'; '.join(m.notes)})" if m.notes else ""),
                    )
                )
        by_action: dict[int, list[OperationMotion]] = {}
        for m in usable:
            if m.action is not None:
                by_action.setdefault(m.action, []).append(m)
        for t in tp:
            if t.action is None or t.action not in by_action:
                continue
            dev = compare(t, by_action[t.action])
            deviations.append(dev)
            if dev.verdict == "differ":
                fu_found.append(
                    Finding(
                        kind="deviation",
                        severity="info",
                        source="fusion",
                        origin="import",
                        region=None,
                        operation=", ".join(dev.operations),
                        action=dev.action,
                        operation_id=None,
                        detail=dev.line(),
                        depth_mm=(
                            dev.toolpath_to_fusion.p95_mm
                            if dev.toolpath_to_fusion
                            else None
                        ),
                    )
                )
        findings += fu_found
        checked_fu = set(range(len(usable))) - {s.operation for s in fu_result.skipped}
        operations += _operation_rows(usable, checked_fu, fu_found)
        regions += _summary_rows(fu_result, "fusion", expected, maps)
    for idx in surface.unsampled:
        not_checked.append(NotCheckedItem(f"region {idx}", "surface", "no triangles"))
    measured = {r.region: r for r in tp_result.regions}
    expectations = tuple(
        ExpectedUnmachined(
            region=r,
            reason=why,
            confidence="inferred" if how == "inferred" else "stated",
            uncut_area_mm2=measured[r].uncut_area_mm2 if r in measured else 0.0,
            measured_machined=(
                r in measured
                and measured[r].uncut_area_mm2 == 0
                and measured[r].rough_area_mm2 == 0
                and measured[r].bare_fraction < 0.5
            ),
        )
        for r, (why, how) in sorted(expected.items())
    )
    caveats += [
        f"surface sampled at ~{spacing:.2f} mm ({samples} samples, at least "
        "8 per region); a feature smaller than that can be missed",
        f"gouges under {p.gouge_tol_mm} mm and uncut under {p.uncut_tol_mm} mm "
        f"are not reported; distances are measured to {p.reach_mm} mm (that "
        "value means at least that far)",
        "the analysis mesh's facets stand for the part: curved faces read off by "
        "their chord error",
        "the tool-point measure picks points by their nearest sample's tangent "
        "plane before measuring them exactly: on a concave curved face that plane "
        "reads shallow by about l²/2r (l the distance to the sample, r the face's "
        "radius), and a point under a concave edge is missed",
        "tool positions are taken every "
        f"{p.step_mm} mm on fed moves and {p.rapid_step_mm} mm on rapids",
    ]
    if "fusion" in sources:
        caveats.append(
            "posted G-code marks no sections: every fed Fusion move counts as "
            "cutting, leads and links included"
        )
    gaps = [
        *([] if fusion is not None else ["Fusion's motion not checked"]),
        *(["holders not measured"] if holderless else []),
    ]
    confidence = (
        f"{'high' if not not_checked and not gaps else 'partial'}: "
        f"{sum(1 for o in operations if o.checked)}/{len(operations)} operations "
        f"checked; mesh {len(surface.triangles)} triangles"
        + "".join(f"; {g}" for g in gaps)
    )
    seconds = round(time.monotonic() - started, 2)
    return MotionReport(
        findings=tuple(findings),
        expected_unmachined=expectations,
        not_checked=tuple(not_checked),
        operations=tuple(operations),
        regions=tuple(regions),
        deviations=tuple(deviations),
        parameters=p,
        samples=samples,
        spacing_mm=spacing,
        sources=tuple(sources),
        small_uncut_regions=small_uncut,
        small_left_at_stock_regions=small_rough,
        confidence=confidence,
        caveats=tuple(caveats),
        seconds=seconds,
    )


__all__ = [
    "NOT_PROOF",
    "NOT_VERIFIED",
    "ExpectedUnmachined",
    "FaceRef",
    "Finding",
    "FindingKind",
    "MotionReport",
    "NotCheckedItem",
    "OperationSummary",
    "Origin",
    "RegionSummary",
    "Severity",
    "plan_expectations",
    "verify_motion",
]
