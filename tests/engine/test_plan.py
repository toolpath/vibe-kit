"""Plan requests (exact bodies), direction rules, libraries and comparison."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from camkit.engine import (
    CribEntry,
    Engine,
    FusionToolSource,
    Machine,
    PlacedBox,
    PlanInputs,
    Report,
    SqliteReceiptStore,
)
from camkit.errors import EngineError, InvalidInput
from camkit.geometry import Frame, Vec3

from .conftest import Opener
from .fake import PREPARATION, FakeEngine, feature_tag, problem

LIBRARY = b'{"data": [{"guid": "g-1", "type": "drill"}]}'
TOP = Vec3(0.0, 0.0, 1.0)
SIDE = Vec3(1.0, 0.0, 0.0)


def inputs(engine: Engine) -> PlanInputs:
    lib = engine.upload_library(LIBRARY, name="shop.json")
    return PlanInputs(
        material="Aluminum",
        stock=PlacedBox(
            frame=Frame(Vec3(0, 0, 0), Vec3(1, 0, 0), Vec3(0, 0, 1)),
            lower=Vec3(-25, -20, -10),
            upper=Vec3(25, 20, 2),
        ),
        workholding="syntheticVise",
        crib=[CribEntry(lib, presets={"drill": ["Aluminum"]})],
        machine=Machine(max_rpm=8000),
    )


def expected_body(lib_id: str) -> dict[str, object]:
    return {
        "material": "Aluminum",
        "stock": {
            "mode": "placedBox",
            "frame": {
                "location": {"x": 0.0, "y": 0.0, "z": 0.0},
                "axis": {"x": 0.0, "y": 0.0, "z": 1.0},
                "refDirection": {"x": 1.0, "y": 0.0, "z": 0.0},
            },
            "lower": {"x": -25.0, "y": -20.0, "z": -10.0},
            "upper": {"x": 25.0, "y": 20.0, "z": 2.0},
        },
        "workholding": "syntheticVise",
        "toolCrib": [
            {
                "kind": "fusion",
                "toolLibraryId": lib_id,
                "presets": {"drill": ["Aluminum"]},
            }
        ],
        "fallbackTools": False,
        "machine": {"maxRpm": 8000},
    }


@pytest.fixture
def setup(open_engine: Opener, source: Path) -> tuple[Engine, Report, PlanInputs]:
    engine = open_engine()
    report = engine.analyze(source)
    return engine, report, inputs(engine)


def test_only_directions_sends_strict_plan_spec(
    fake: FakeEngine, setup: tuple[Engine, Report, PlanInputs]
) -> None:
    engine, report, shop = setup
    top = report.direction_along(Vec3(0, 0, 5))
    plan = engine.plan(report, shop, only_directions=[top])

    (sent,) = fake.of("create_plan")
    lib_id = str(shop.crib_entries()[0].library.tool_library_id)
    assert sent.json() == {
        **expected_body(lib_id),
        "planSpec": {
            "preparationId": PREPARATION,
            "setups": [{"direction": {"x": 0.0, "y": 0.0, "z": 1.0}}],
            "additionalDirections": [],
        },
    }
    key = sent.headers["idempotency-key"]
    assert str(uuid.UUID(key)) == key
    assert [s.direction for s in plan.setups] == [TOP]
    assert plan.region_space_verified
    action = plan.setups[0].actions.at(0)
    tool = plan.tool(action)
    assert isinstance(tool.source, FusionToolSource)
    assert (tool.source.entry, tool.source.guid, tool.source.tool_library_id) == (
        3,
        "g-1",
        lib_id,
    )
    assert action.spindle_speed_rpm == 8000.0
    assert plan.feature(feature_tag(0)).tag == feature_tag(0)
    assert plan.feature(feature_tag(1)) is not None


def test_start_directions_omits_additional_directions(
    fake: FakeEngine, setup: tuple[Engine, Report, PlanInputs]
) -> None:
    engine, report, shop = setup
    plan = engine.plan(report, shop, start_directions=[report.direction_along(TOP)])
    body = fake.of("create_plan")[0].json()
    assert isinstance(body, dict)
    assert body["planSpec"] == {
        "preparationId": PREPARATION,
        "setups": [{"direction": {"x": 0.0, "y": 0.0, "z": 1.0}}],
    }
    assert [s.direction for s in plan.setups] == [TOP, SIDE]


def test_equal_vectors_make_one_request_and_one_spend(
    fake: FakeEngine, setup: tuple[Engine, Report, PlanInputs]
) -> None:
    """-0.0 and integer coordinates equal the served floats: same fingerprint."""
    engine, report, shop = setup
    first = engine.plan(report, shop, only_directions=[TOP])
    lib = shop.crib_entries()[0].library
    same_shop = PlanInputs(
        material="Aluminum",
        stock=PlacedBox(
            frame=Frame(Vec3(-0.0, 0, 0), Vec3(1, -0.0, 0), Vec3(0, 0, 1)),
            lower=Vec3(-25, -20, -10),
            upper=Vec3(25, 20, 2),
        ),
        workholding="syntheticVise",
        crib=[CribEntry(lib, presets={"drill": ["Aluminum"]})],
        machine=Machine(max_rpm=8000),
    )
    again = engine.plan(report, same_shop, only_directions=[Vec3(-0.0, -0.0, 1.0)])
    assert again.plan_id == first.plan_id
    assert fake.count("create_plan") == 1


def test_unrestricted_plan_has_no_spec(
    fake: FakeEngine, setup: tuple[Engine, Report, PlanInputs]
) -> None:
    engine, report, shop = setup
    engine.plan(report, shop)
    lib_id = str(shop.crib_entries()[0].library.tool_library_id)
    assert fake.of("create_plan")[0].json() == expected_body(lib_id)


def test_direction_rules(
    fake: FakeEngine, setup: tuple[Engine, Report, PlanInputs]
) -> None:
    engine, report, shop = setup
    with pytest.raises(InvalidInput) as e:
        engine.plan(report, shop, only_directions=[TOP], start_directions=[TOP])
    assert e.value.code == "conflicting_directions"

    with pytest.raises(InvalidInput) as e:
        engine.plan(report, shop, only_directions=[Vec3(0, 1, 0)])
    assert e.value.code == "direction_not_candidate"
    assert "Analyze again" in e.value.message
    assert len(e.value.choices) == 3

    nearly_top = Vec3(0.0, 0.0001, 1.0).normalized()
    with pytest.raises(InvalidInput) as e:
        engine.plan(report, shop, only_directions=[nearly_top])
    assert "direction_along" in e.value.message
    assert fake.count("create_plan") == 0


def test_plan_replays_and_reuses_receipts(
    fake: FakeEngine, open_engine: Opener, source: Path, tmp_path: Path
) -> None:
    store = SqliteReceiptStore(tmp_path / "state.sqlite3")
    engine = open_engine(store)
    report = engine.analyze(source)
    first = engine.plan(report, inputs(engine), only_directions=[TOP])

    other = open_engine(store)
    report2 = other.analyze(source)
    again = other.plan(report2, inputs(other), only_directions=[TOP])
    assert again.plan_id == first.plan_id
    assert fake.count("create_plan") == 1
    assert fake.count("create_library") == 1
    assert fake.count("get_plan") == 2


def test_library_reuse_and_expiry(
    fake: FakeEngine, open_engine: Opener, tmp_path: Path
) -> None:
    store = SqliteReceiptStore(tmp_path / "state.sqlite3")
    a = open_engine(store).upload_library(LIBRARY, name="shop.json")
    b = open_engine(store).upload_library(LIBRARY, name="shop.json")
    assert a.tool_library_id == b.tool_library_id
    assert fake.count("create_library") == 1
    assert fake.count("get_library") == 2

    fake.on("get_library", problem(410, "tool_library_expired"))
    c = open_engine(store).upload_library(LIBRARY, name="shop.json")
    assert fake.count("create_library") == 2
    assert c.tool_library_id != a.tool_library_id


def test_compare_top_only_with_planner_setup(
    setup: tuple[Engine, Report, PlanInputs],
) -> None:
    engine, report, shop = setup
    first = engine.plan(report, shop, only_directions=[TOP])
    alt = engine.plan(report, shop, start_directions=[TOP])

    assert first.shortfalls
    assert len(first.shortfalls.unmachined) == 1 and len(first.shortfalls.issues) == 1

    cmp = first.compare(alt)
    assert cmp.setups_added == 1 and cmp.attributed_setup == SIDE
    side = cmp.directions[SIDE.as_tuple()]
    assert side.gained == (4, 5) and side.base_regions == 0
    assert cmp.regions_gained == (4, 5) and cmp.regions_lost == ()
    (oop,) = cmp.issues
    assert (oop.base_region_count, oop.other_region_count, oop.delta_region_count) == (
        4,
        1,
        -3,
    )
    assert oop.delta_area_mm2 == -16.0
    assert (oop.base_unattributed, oop.other_unattributed) == (2, 0)
    text = cmp.summary()
    assert "cannot prove" in text and "appended 1 setup" in text


def test_compare_refuses_other_kernel(
    fake: FakeEngine, setup: tuple[Engine, Report, PlanInputs]
) -> None:
    engine, report, shop = setup
    first = engine.plan(report, shop, only_directions=[TOP])
    fake.kernel = "9.9.9"
    other = engine.plan(report, shop, start_directions=[TOP])
    assert not other.region_space_verified
    with pytest.raises(InvalidInput) as e:
        first.compare(other)
    assert e.value.code == "incomparable_plans"
    with pytest.raises(EngineError):
        other.feature(feature_tag(0))


def test_recorded_plan_by_id_reads_without_planning_again(
    fake: FakeEngine, open_engine: Opener, source: Path, tmp_path: Path
) -> None:
    store = SqliteReceiptStore(tmp_path / "state.sqlite3")
    engine = open_engine(store)
    report = engine.analyze(source)
    plan = engine.plan(report, inputs(engine), only_directions=[TOP])
    again = open_engine(store)
    found = again.recorded_plan(again.analyze(source), str(plan.plan_id)[:8])
    assert found.plan_id == plan.plan_id
    assert fake.count("create_plan") == 1

    with pytest.raises(InvalidInput) as e:
        again.recorded_plan(report, "00000000")
    assert e.value.code == "unknown_plan"

    # After an add the part's current analysis is another one: plan again.
    added = again.analyze(source, directions=[Vec3(0, -1, 0)])
    assert again.analyze(source).report_id == added.report_id
    with pytest.raises(InvalidInput) as e:
        again.recorded_plan(added, str(plan.plan_id))
    assert e.value.code == "plan_report_changed"
