"""Datasheet chunking, notFound, missing data, frames and stale results."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from camkit.engine import Features, HoleFacts, MissingDatasheet
from camkit.errors import EngineError, InvalidInput
from camkit.geometry import Vec3
from camkit.ids import FeatureId, FeatureTag

from .conftest import Opener
from .fake import FakeEngine, feature_id, feature_tag, hole_datasheet


def test_chunks_of_25_with_not_found_absent_and_undecodable(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    fake.n_features = 30
    engine = open_engine()
    report = engine.analyze(source)
    ids = [FeatureId(feature_id(i)) for i in range(30)]
    fake.not_found = {ids[3]}
    fake.datasheet_override[ids[4]] = None
    odd = dict(hole_datasheet(5))
    odd["featureType"] = "NewKind"  # the SDK falls back to a raw dict
    fake.datasheet_override[ids[5]] = odd

    sheets = engine.datasheets(report, [*ids, ids[0]])

    reads = fake.of("features")
    assert [len(r.query["ids"].split(",")) for r in reads] == [25, 5]
    assert reads[0].query["ids"] == ",".join(ids[:25])
    assert "include" not in reads[0].query
    assert len(sheets) == 27
    assert {m.feature_id: m.reason for m in sheets.missing} == {
        ids[3]: "not_found",
        ids[4]: "absent",
        ids[5]: "undecodable",
    }
    hole = sheets[ids[0]]
    assert isinstance(hole.facts, HoleFacts)
    assert hole.facts.top_center == Vec3(10.0, 5.0, 0.0)  # part space
    assert hole.depth_mm == 8.0
    with pytest.raises(EngineError) as e:
        sheets.require(ids[4])
    assert e.value.code == "missing_datasheet"
    assert len(repr(sheets)) < 200
    assert "27 datasheets" in sheets.summary(limit=2)


def test_contours_come_with_their_tool_frame(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    engine = open_engine()
    report = engine.analyze(source)
    sheets = engine.datasheets(report, [FeatureId(feature_id(0))], contours=True)
    assert fake.of("features")[0].query["include"] == "contours"
    ds = sheets.at(0)
    assert ds.contours is not None and len(ds.contours[0]) == 2
    assert ds.tool_frame is not None
    assert ds.tool_frame.to_part_point(3.0, 0.0) == Vec3(13.0, 5.0, 0.0)
    assert ds.tool_frame.to_part_point(0.0, 2.0, -1.0) == Vec3(10.0, 7.0, -1.0)


def test_unknown_requested_id_is_rejected_before_any_read(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    engine = open_engine()
    report = engine.analyze(source)
    with pytest.raises(InvalidInput) as e:
        engine.datasheets(report, [FeatureId("00000000-0000-4000-8000-000000000000")])
    assert e.value.code == "unknown_feature"
    assert fake.count("features") == 0


def test_unrequested_or_retagged_entries_are_stale(
    fake: FakeEngine, open_engine: Opener, source: Path
) -> None:
    engine = open_engine()
    report = engine.analyze(source)
    fake.extra_entries = [
        {
            "featureId": feature_id(1),
            "featureTag": feature_tag(1),
            "featureType": "Pocket",
            "datasheet": None,
        }
    ]
    with pytest.raises(EngineError) as e:
        engine.datasheets(report, [FeatureId(feature_id(0))])
    assert e.value.code == "stale_result"

    fake.extra_entries = []
    first, *rest = report.features
    other_run = replace(
        report, features=Features([replace(first, tag=FeatureTag("ffff")), *rest])
    )
    with pytest.raises(EngineError) as e:
        engine.datasheets(other_run, [first.feature_id])
    assert e.value.code == "stale_result"


def test_missing_record_line() -> None:
    assert "absent" in MissingDatasheet(FeatureId("x"), "absent").line()
