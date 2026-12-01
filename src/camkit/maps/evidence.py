"""Evidence, confidence and bidirectional link maps.

Every join between a Toolpath structure and a Fusion structure is a
:class:`Link` carrying one or more :class:`Evidence` items. A
:class:`LinkMap` answers both directions (``forward``/``reverse``) and never
raises for an unknown id or an ambiguous join: it returns the candidates.
"""

from __future__ import annotations

from collections.abc import Hashable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal

type Confidence = Literal["exact", "high", "medium", "low", "ambiguous", "none"]
CONFIDENCES: tuple[Confidence, ...] = (
    "exact",
    "high",
    "medium",
    "low",
    "ambiguous",
    "none",
)
"""Best first. ``exact``: joined by ids the source states (or the identity
itself). ``high``: geometry agrees within tolerance with every check passing.
``medium``: geometry or composition agrees, a check is weaker or approximate.
``low``: a hint (shared tool, a direction) that does not identify one object.
``ambiguous``: several candidates fit equally; all are returned.
``none``: looked for and not found."""

type Method = Literal[
    "engine_ids",
    "mesh_probe",
    "analytic_probe",
    "datasheet_binding",
    "composed",
    "union_of_features",
    "sheet_geometry",
    "ownership",
    "mutation_record",
    "tool_source",
    "tool_identity",
    "operation_tool",
    "direction",
]
"""How a link was established:

- ``engine_ids``: ids the Engine returns (``regionIdxs``, ``featureTags``,
  ``toolKey``, ``source``).
- ``mesh_probe``: analysis-mesh samples of a region probed against the
  Fusion body by Fusion's own closest-point query (interim; see
  ``Region.sourceFace`` in the Engine requests).
- ``analytic_probe``: the same samples against the faces' analytic surfaces,
  computed locally (no trim boundaries, so weaker).
- ``datasheet_binding``: the kit's hole and pocket binders.
- ``composed``: through an intermediate map (its weakest link bounds it).
- ``union_of_features``: an action's regions as the union of its features'
  (the Engine does not state an action's own regions).
- ``sheet_geometry``: a CAM-export machined-face sheet matched to Fusion
  faces by surface type, parameters and bounds.
- ``ownership``: the ``toolpath.camkit`` ``logical_id`` attribute.
- ``mutation_record``: the workspace's mutation row and its native ids.
- ``tool_source``: the plan tool's library id, entry and GUID.
- ``tool_identity``: library entry identity (GUID and fields, ignoring the
  fields Fusion rewrites).
- ``operation_tool``: an operation's tool GUID.
- ``direction``: a setup direction against a Fusion WCS Z.
"""


METHODS: tuple[Method, ...] = (
    "engine_ids",
    "mesh_probe",
    "analytic_probe",
    "datasheet_binding",
    "composed",
    "union_of_features",
    "sheet_geometry",
    "ownership",
    "mutation_record",
    "tool_source",
    "tool_identity",
    "operation_tool",
    "direction",
)


def rank(c: Confidence) -> int:
    """0 for ``exact`` ... 5 for ``none``."""
    return CONFIDENCES.index(c)


def best(values: Iterable[Confidence]) -> Confidence:
    found = list(values)
    return min(found, key=rank) if found else "none"


def worst(values: Iterable[Confidence]) -> Confidence:
    found = list(values)
    return max(found, key=rank) if found else "none"


def at_least(c: Confidence, floor: Confidence) -> bool:
    """True when ``c`` is ``floor`` or better (``ambiguous``/``none`` never are,
    unless asked for)."""
    return rank(c) <= rank(floor)


def cap(c: Confidence, ceiling: Confidence) -> Confidence:
    """``c``, but no better than ``ceiling``."""
    return c if rank(c) >= rank(ceiling) else ceiling


@dataclass(frozen=True, slots=True)
class Evidence:
    """Why one link holds, how sure it is, and what was measured."""

    method: Method
    confidence: Confidence
    note: str = ""
    measures: Mapping[str, float] = field(
        default_factory=lambda: MappingProxyType({}), compare=False
    )

    @classmethod
    def of(
        cls, method: Method, confidence: Confidence, note: str = "", **measures: float
    ) -> Evidence:
        return cls(method, confidence, note, MappingProxyType(dict(measures)))

    def line(self) -> str:
        shown = " ".join(f"{k}={v:.4g}" for k, v in self.measures.items())
        note = f" {self.note}" if self.note else ""
        return f"{self.confidence} by {self.method}{note}" + (
            f" [{shown}]" if shown else ""
        )


@dataclass(frozen=True, slots=True)
class Link[S: Hashable, T: Hashable]:
    """``source`` joined to ``target``. Confidence is the best evidence's."""

    source: S
    target: T
    evidence: tuple[Evidence, ...]

    @property
    def confidence(self) -> Confidence:
        return best(e.confidence for e in self.evidence)

    @property
    def methods(self) -> tuple[Method, ...]:
        return tuple(dict.fromkeys(e.method for e in self.evidence))

    def line(self) -> str:
        why = "; ".join(e.line() for e in self.evidence)
        return f"{self.source} -> {self.target}: {why}"


def merge[S: Hashable, T: Hashable](links: Iterable[Link[S, T]]) -> list[Link[S, T]]:
    """One link per (source, target), with every evidence item kept, best first."""
    out: dict[tuple[S, T], list[Evidence]] = {}
    for link in links:
        out.setdefault((link.source, link.target), []).extend(link.evidence)
    return [
        Link(s, t, tuple(sorted(dict.fromkeys(ev), key=lambda e: rank(e.confidence))))
        for (s, t), ev in out.items()
    ]


class LinkMap[S: Hashable, T: Hashable]:
    """One map between two id spaces, answering both directions.

    ``forward(source)`` and ``reverse(target)`` return links best first; an
    unknown id returns ``()``. ``sources``/``targets`` declare the full id
    spaces, so ``unmatched_sources()`` can say what has no link.
    """

    __slots__ = ("_by_source", "_by_target", "_links", "_sources", "_targets", "label")

    def __init__(
        self,
        links: Iterable[Link[S, T]],
        *,
        label: str,
        sources: Iterable[S] = (),
        targets: Iterable[T] = (),
    ) -> None:
        merged = merge(links)
        self._links: tuple[Link[S, T], ...] = tuple(merged)
        self.label = label
        by_s: dict[S, list[Link[S, T]]] = {}
        by_t: dict[T, list[Link[S, T]]] = {}
        for link in self._links:
            by_s.setdefault(link.source, []).append(link)
            by_t.setdefault(link.target, []).append(link)

        def order(xs: list[Link[S, T]]) -> tuple[Link[S, T], ...]:
            return tuple(sorted(xs, key=lambda x: rank(x.confidence)))

        self._by_source = {k: order(v) for k, v in by_s.items()}
        self._by_target = {k: order(v) for k, v in by_t.items()}
        self._sources: tuple[S, ...] = tuple(dict.fromkeys([*sources, *by_s]))
        self._targets: tuple[T, ...] = tuple(dict.fromkeys([*targets, *by_t]))

    def __len__(self) -> int:
        return len(self._links)

    def __iter__(self) -> Iterator[Link[S, T]]:
        return iter(self._links)

    def __bool__(self) -> bool:
        return bool(self._links)

    def forward(self, source: S) -> tuple[Link[S, T], ...]:
        return self._by_source.get(source, ())

    def reverse(self, target: T) -> tuple[Link[S, T], ...]:
        return self._by_target.get(target, ())

    def targets_of(self, source: S, floor: Confidence = "low") -> tuple[T, ...]:
        """Targets linked at ``floor`` or better (``ambiguous`` includes all
        candidates)."""
        return tuple(
            x.target for x in self.forward(source) if at_least(x.confidence, floor)
        )

    def sources_of(self, target: T, floor: Confidence = "low") -> tuple[S, ...]:
        return tuple(
            x.source for x in self.reverse(target) if at_least(x.confidence, floor)
        )

    @property
    def sources(self) -> tuple[S, ...]:
        return self._sources

    @property
    def targets(self) -> tuple[T, ...]:
        return self._targets

    def unmatched_sources(self) -> tuple[S, ...]:
        return tuple(s for s in self._sources if s not in self._by_source)

    def unmatched_targets(self) -> tuple[T, ...]:
        return tuple(t for t in self._targets if t not in self._by_target)

    def inverse(self) -> LinkMap[T, S]:
        """The same links with source and target swapped."""
        return LinkMap(
            (Link(x.target, x.source, x.evidence) for x in self._links),
            label=f"inverse {self.label}",
            sources=self._targets,
            targets=self._sources,
        )

    def counts(self) -> dict[Confidence, int]:
        """Links per confidence, best first, only nonzero."""
        out: dict[Confidence, int] = {}
        for link in self._links:
            out[link.confidence] = out.get(link.confidence, 0) + 1
        return {c: out[c] for c in CONFIDENCES if c in out}

    def summary(self, limit: int = 10) -> str:
        counts = ", ".join(f"{n} {c}" for c, n in self.counts().items()) or "none"
        un_s, un_t = self.unmatched_sources(), self.unmatched_targets()
        lines = [
            f"{self.label}: {len(self._links)} links ({counts}); unmatched "
            f"{len(un_s)} sources, {len(un_t)} targets"
        ]
        lines += [f"  {x.line()}" for x in self._links[: max(0, limit)]]
        if len(self._links) > limit:
            lines.append(f"  ... {len(self._links) - limit} more (forward/reverse)")
        if un_s:
            shown = ", ".join(str(s) for s in un_s[:limit])
            lines.append(f"  unmatched sources: {shown}")
        return "\n".join(lines)

    def __repr__(self) -> str:
        return f"<LinkMap {self.label}: {len(self._links)} links>"


__all__ = [
    "CONFIDENCES",
    "METHODS",
    "Confidence",
    "Evidence",
    "Link",
    "LinkMap",
    "Method",
    "at_least",
    "best",
    "cap",
    "merge",
    "rank",
    "worst",
]
