"""The part as the kit captures it, and writes against a body edited since
(vibe-kit's ``fusion_tests/test_step.py`` and ``test_source.py``, on the kit's
add-in). Where theirs found a body again by its STEP fingerprint, ours keys a
target by body revision and placement, and the host refuses a stale one."""

from __future__ import annotations

import re
import shutil
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from camkit.errors import FusionError
from camkit.paths import fusion_workspaces_dir

from .conftest import TOP, Plate


@pytest.fixture
def scratch() -> Iterator[Path]:
    """A folder of its own where the host accepts a capture, removed after."""
    folder = fusion_workspaces_dir() / f"live-test-{uuid.uuid4().hex}"
    folder.mkdir(parents=True)
    try:
        yield folder
    finally:
        shutil.rmtree(folder)


def test_the_part_is_captured_as_one_solid_in_part_mm(
    plate: Plate, scratch: Path
) -> None:
    capture = plate.fusion.capture(
        plate.target, scratch / "part.step", document=plate.document,
        require_saved=False,
    )  # fmt: skip
    text = capture.file_path.read_text(encoding="utf-8")
    assert len(re.findall(r"\b(?:MANIFOLD_SOLID_BREP|BREP_WITH_VOIDS)\(", text)) == 1
    lo, hi = capture.bbox_min, capture.bbox_max
    for got, want in zip(
        (lo.x, lo.y, lo.z, hi.x, hi.y, hi.z),
        (-24.0, -19.0, -10.0, 24.0, 19.0, 0.0),
        strict=True,
    ):
        assert abs(got - want) < 1e-6, (lo, hi)
    assert capture.size_bytes == capture.file_path.stat().st_size > 0


def test_a_body_edited_since_its_target_was_read_is_not_written_into(
    plate: Plate,
) -> None:
    sketch = "live_edit"
    plate.fusion.call(
        "sketch_create", {"name": sketch, "plane": "xy"}, document=plate.document
    )
    plate.fusion.call(
        "sketch_add_geometry",
        {
            "sketch_name": sketch,
            "geometry": [{"kind": "circle", "cx": -5.0, "cy": 0.0, "radius": 1.0}],
            "units": "mm",
        },
        document=plate.document,
    )
    plate.fusion.call(
        "model_extrude",
        {"sketch_name": sketch, "profile_index": 0, "distance": -2.0,
         "units": "mm", "operation": "cut"},
        document=plate.document,
    )  # fmt: skip
    with pytest.raises(FusionError) as refused:
        plate.prepare("Live stale", TOP)
    assert refused.value.code == "revision_changed", refused.value
    assert plate.read("result = cam.setups.count") == 0
    [now] = [t for t in plate.fusion.context().targets if t.occurrence_path == ""]
    assert now.body_revision != plate.target.body_revision
