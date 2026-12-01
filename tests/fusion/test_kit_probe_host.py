"""The ``kit_probe`` host handler with a mocked adsk: nearest faces, units,
reach, bounding-box pruning, the time budget and input refusals."""

from __future__ import annotations

import importlib
import math
import sys
import time
from collections.abc import Iterator
from types import ModuleType, SimpleNamespace

import pytest
from fusion_fakes import ADDIN_SOURCE, addin_package

Box = tuple[float, float, float, float, float, float]


def _point(x: float, y: float, z: float) -> SimpleNamespace:
    return SimpleNamespace(x=x, y=y, z=z)


def _face(box: Box) -> SimpleNamespace:
    return SimpleNamespace(
        box=box,
        boundingBox=SimpleNamespace(
            minPoint=_point(*box[:3]), maxPoint=_point(*box[3:])
        ),
    )


def _distance(face: SimpleNamespace, p: SimpleNamespace) -> SimpleNamespace:
    b = face.box
    d = [max(b[i] - c, 0.0, c - b[i + 3]) for i, c in enumerate((p.x, p.y, p.z))]
    return SimpleNamespace(value=math.sqrt(sum(x * x for x in d)))


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[ModuleType, list[int]]]:
    with addin_package(monkeypatch, ADDIN_SOURCE) as package:
        calls: list[int] = []
        core = sys.modules["adsk.core"]

        def measure(face: SimpleNamespace, p: SimpleNamespace) -> SimpleNamespace:
            calls.append(1)
            return _distance(face, p)

        monkeypatch.setattr(core.Point3D, "create", _point)
        manager = SimpleNamespace(measureMinimumDistance=measure)
        monkeypatch.setattr(
            core.Application, "get", lambda: SimpleNamespace(measureManager=manager)
        )
        yield importlib.import_module(f"{package}.camkit_host.kit_probe"), calls


def _body() -> SimpleNamespace:
    faces = [
        _face((0.0, 0.0, 0.0, 1.0, 1.0, 0.0)),  # floor z=0, 10 x 10 mm (cm units)
        _face((0.0, 0.0, 0.0, 0.0, 1.0, 1.0)),  # wall x=0
        _face((5.0, 5.0, 5.0, 6.0, 6.0, 6.0)),  # far away
    ]
    return SimpleNamespace(
        faces=SimpleNamespace(count=len(faces), item=lambda i: faces[i])
    )


def test_nearest_and_runner_up_in_mm(probe: tuple[ModuleType, list[int]]) -> None:
    mod, calls = probe
    rows = mod.probe_body(
        _body(),
        [(5.0, 5.0, 0.0), (0.0, 5.0, 0.05), (5.0, 5.0, 3.0)],
        1.0,
        deadline=time.monotonic() + 10,
    )
    assert rows[0][0] == 0 and rows[0][1] == 0.0 and rows[0][2] is None
    assert rows[1][0] == 1 and rows[1][2] == 0  # on the wall, near the floor
    assert rows[1][3] == pytest.approx(0.05)
    assert rows[2] == [None, None, None, None]  # 3 mm off: out of reach
    assert len(calls) == 3  # faces whose box is out of reach are not measured


def test_budget_is_checked_before_every_point(
    probe: tuple[ModuleType, list[int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each measure costs a second here: the budget runs out after point 0, so
    # point 1 must not be measured.
    mod, calls = probe
    clock = SimpleNamespace(monotonic=lambda: float(len(calls)))
    monkeypatch.setattr(mod, "time", clock)
    points = [(5.0, 5.0, 0.0)] * 10
    assert mod.probe_body(_body(), points, 1.0, deadline=0.5) is None
    assert len(calls) == 1


def test_time_budget_and_input_checks(probe: tuple[ModuleType, list[int]]) -> None:
    mod, _ = probe
    assert mod.probe_body(_body(), [(0.0, 0.0, 0.0)], 1.0, deadline=0.0) is None
    assert isinstance(mod._points([[0, 0]]), str)
    assert isinstance(mod._points([[0, 0, float("nan")]]), str)
    assert isinstance(mod._points([[0, 0, True]]), str)
    assert isinstance(mod._points([[0, 0, 0]] * (mod.MAX_POINTS + 1)), str)
    assert mod._points([[1, 2, 3]]) == [(1.0, 2.0, 3.0)]
