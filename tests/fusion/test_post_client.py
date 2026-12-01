"""``post_operations``: decoding, posting what the host's budget left over in
further calls, and refusing a posted file that changed."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from pathlib import Path

import pytest

from camkit._json import JSONValue
from camkit.errors import FusionError, InvalidInput
from camkit.fusion import post_operations

WCS: dict[str, JSONValue] = {
    "origin_mm": [1.0, 2.0, 3.0],
    "x_axis": [1.0, 0.0, 0.0],
    "y_axis": [0.0, 1.0, 0.0],
    "z_axis": [0.0, 0.0, 1.0],
}


class BudgetHost:
    """Posts one operation per call; the rest come back budget_exhausted."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.calls: list[list[int]] = []

    def call(
        self,
        tool: str,
        arguments: Mapping[str, JSONValue] | None = None,
        *,
        document: str | None = None,
        timeout_s: float | None = None,
    ) -> JSONValue:
        assert tool == "kit_post" and arguments is not None
        ids = [int(str(i)) for i in arguments["operation_ids"]]  # type: ignore[union-attr]
        self.calls.append(ids)
        rows: list[JSONValue] = []
        for n, i in enumerate(ids):
            if n == 0:
                f = self.folder / f"{i}.nc"
                f.write_text(f"G0 X{i}\n")
                data = f.read_bytes()
                rows.append(
                    {
                        "operation_id": i, "status": "posted", "name": f"op {i}",
                        "strategy": "face", "setup_id": 2, "setup_name": "S",
                        "attributes": {"workspace_id": "ws", "logical_id": f"p/{i}"},
                        "wcs": WCS, "file": str(f), "bytes": len(data),
                        "sha256": hashlib.sha256(data).hexdigest(),
                    }
                )  # fmt: skip
            else:
                rows.append({"operation_id": i, "status": "budget_exhausted"})
        return {
            "post": {"file": "fanuc.cps", "path": "/x/fanuc.cps", "units": "mm"},
            "out_dir": str(self.folder),
            "body_revision": "r",
            "operations": rows,
            "seconds": 0.5,
        }


def test_leftovers_are_posted_in_further_calls(tmp_path: Path) -> None:
    host = BudgetHost(tmp_path)
    run = post_operations(
        host, [5, 6, 7], workspace_id="ws", artifacts_dir=tmp_path, target="",
        revision="r",
    )  # fmt: skip
    assert host.calls == [[5, 6, 7], [6, 7], [7]]
    assert [o.status for o in run.operations] == ["posted"] * 3
    first = run.operations[0]
    assert first.logical_id == "p/5" and first.workspace_id == "ws"
    assert first.wcs_world is not None and first.wcs_world.origin.x == 1.0
    assert first.gcode() == "G0 X5\n"
    assert run.seconds == pytest.approx(1.5)
    assert "posted 3/3" in run.summary()


def test_a_changed_file_is_refused(tmp_path: Path) -> None:
    run = post_operations(
        BudgetHost(tmp_path), [5], workspace_id="ws", artifacts_dir=tmp_path,
        target="", revision="r",
    )  # fmt: skip
    (tmp_path / "5.nc").write_text("G0 X999\n")
    with pytest.raises(FusionError) as e:
        run.operations[0].gcode()
    assert e.value.code == "post_changed"


def test_inputs_are_checked(tmp_path: Path) -> None:
    host = BudgetHost(tmp_path)
    with pytest.raises(InvalidInput):
        post_operations(
            host, [], workspace_id="ws", artifacts_dir=tmp_path, target="", revision="r"
        )
    with pytest.raises(InvalidInput):
        post_operations(host, [1], workspace_id="ws", artifacts_dir=tmp_path, target="")
