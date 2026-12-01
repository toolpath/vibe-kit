"""The shipped job template: the example parses with the real shop schema."""

from __future__ import annotations

from pathlib import Path

from camkit.workspace import shop

TEMPLATE = Path(__file__).resolve().parents[2] / "job-template"


def test_shop_example_is_valid_and_matches_the_plan_fixture() -> None:
    example = TEMPLATE / "shop.example.toml"
    inputs = shop.loads(example.read_text("utf-8"), path=example)
    assert inputs.material is shop.Material.ALUMINUM
    assert inputs.workholding is shop.Workholding.SYNTHETIC_VISE
    assert inputs.machine is not None and inputs.machine.max_rpm == 8000
    assert inputs.library is not None
    assert inputs.library.kind is shop.LibraryKind.DOCUMENT


def test_example_is_never_named_like_live_configuration() -> None:
    assert not (TEMPLATE / "shop.toml").exists()
    assert "EXAMPLE ONLY" in (TEMPLATE / "shop.example.toml").read_text("utf-8")
    assert (TEMPLATE / "README.md").is_file()
