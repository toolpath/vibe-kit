"""``Engine.analysis_mesh``: unmetered read, no key on the download, cached by digest."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path

import pytest
from engine.conftest import FAST_RECONNECT
from engine.fake import API_KEY

from camkit.engine import Engine, Report
from camkit.errors import EngineError

from .plate_engine import PlateEngine


@pytest.fixture
def fake() -> PlateEngine:
    return PlateEngine()


@pytest.fixture
def engine(fake: PlateEngine, monkeypatch: pytest.MonkeyPatch) -> Iterator[Engine]:
    monkeypatch.delenv("TOOLPATH_API_KEY", raising=False)
    e = Engine.open(
        api_key=API_KEY,
        base_url="https://api.example.test",
        timeout_s=5.0,
        _transport=fake.transport,
        _reconnect=FAST_RECONNECT,
    )
    yield e
    e.close()


@pytest.fixture
def report(engine: Engine, tmp_path: Path) -> Report:
    src = tmp_path / "plate.step"
    src.write_bytes(b"ISO-10303-21;\n/* plate A */\nEND-ISO-10303-21;\n")
    return engine.analyze(src)


def test_regions_keep_their_triangle_ranges(report: Report) -> None:
    assert report.mesh_triangle_count == 1822
    first = report.regions.at(0)
    assert (first.triangle_start, first.triangle_end) == (0, 272)
    assert sum(g.triangle_count for g in report.regions) == 1822


def test_mesh_download_is_unmetered_keyless_and_cached(
    engine: Engine,
    fake: PlateEngine,
    report: Report,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    cache = tmp_path / "artifacts"
    mesh = engine.analysis_mesh(report, cache_dir=cache)
    assert mesh.format == "stl" and mesh.triangle_count == 1822
    assert (cache / f"{mesh.sha256}.stl").is_file()
    assert fake.mesh_downloads == 1
    assert "s3cr3t" not in caplog.text
    assert fake.count("create_toolpaths") == 0
    again = engine.analysis_mesh(report, cache_dir=cache, known_sha256=mesh.sha256)
    assert fake.mesh_downloads == 1 and again.sha256 == mesh.sha256
    assert list(again.triangles(report.regions.at(3))) == list(
        mesh.triangles(report.regions.at(3))
    )


def test_glb_when_no_stl(engine: Engine, fake: PlateEngine, report: Report) -> None:
    fake.serve_stl = False
    mesh = engine.analysis_mesh(report)
    assert mesh.format == "glb" and mesh.triangle_count == 1822


def test_no_mesh_served(engine: Engine, fake: PlateEngine, report: Report) -> None:
    fake.serve_stl = fake.serve_glb = False
    with pytest.raises(EngineError) as e:
        engine.analysis_mesh(report)
    assert e.value.code == "mesh_unavailable"
