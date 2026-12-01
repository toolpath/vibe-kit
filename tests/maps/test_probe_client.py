"""``camkit.fusion.probe``: batching, decoding and refusals of bad answers."""

from __future__ import annotations

from collections.abc import Mapping

import pytest

from camkit._json import JSONValue
from camkit.errors import FusionError, InvalidInput
from camkit.fusion.probe import MAX_PROBE_POINTS, probe
from camkit.geometry import Vec3
from camkit.ids import DocumentHandle


class Host:
    def __init__(self, face_count: int = 3, short: bool = False, face: int = 1) -> None:
        self.batches: list[int] = []
        self.face_count, self.short, self.face = face_count, short, face

    def call(
        self,
        tool: str,
        arguments: Mapping[str, JSONValue] | None = None,
        *,
        document: DocumentHandle | str | None = None,
        timeout_s: float | None = None,
    ) -> JSONValue:
        assert tool == "kit_probe" and arguments is not None
        pts = arguments["points"]
        assert isinstance(pts, list)
        self.batches.append(len(pts))
        n = len(pts) - (1 if self.short else 0)
        hits: list[JSONValue] = [[self.face, 0.001, None, None]] * n
        if n:
            hits[0] = [None, None, None, None]
        return {
            "body_revision": arguments["revision"],
            "face_count": self.face_count,
            "method": "fusion_measure_minimum_distance",
            "hits": hits,
        }


def test_batches_and_decodes() -> None:
    host = Host()
    pts = [Vec3(i, 0, 0) for i in range(MAX_PROBE_POINTS + 5)]
    got = probe(host, pts, "", "rev")
    assert host.batches == [MAX_PROBE_POINTS, 5]
    assert len(got) == len(pts)
    assert got.hits[0].face_index is None and got.hits[1].face_index == 1
    assert got.body_revision == "rev" and got.face_count == 3
    assert "on a face" in got.summary()


def test_refuses_bad_answers_and_inputs() -> None:
    with pytest.raises(FusionError):
        probe(Host(short=True), [Vec3(0, 0, 0)] * 3, "", "rev")
    with pytest.raises(FusionError):
        probe(Host(face=7), [Vec3(0, 0, 0)] * 3, "", "rev")
    with pytest.raises(InvalidInput):
        probe(Host(), [Vec3(0, 0, 0)], "", "")
    with pytest.raises(InvalidInput):
        probe(Host(), [Vec3(0, 0, 0)], "", "rev", reach_mm=0.0)
    assert len(probe(Host(), [], "", "rev")) == 0
