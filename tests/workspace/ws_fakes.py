"""Fakes for workspace and CLI tests: a Fusion document behind the fake host,
and an Engine opener bound to the in-process fake Engine.

The shared fakes live in ``tests/fusion/fusion_fakes.py`` and
``tests/engine/fake.py``; this module only composes them.
"""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

_TESTS = Path(__file__).resolve().parents[1]
for _p in (_TESTS, _TESTS / "fusion"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from engine.fake import API_KEY, FakeEngine  # noqa: E402
from fusion_fakes import FakeHost, error, ok  # noqa: E402
from toolpath import WaitForJobReconnect  # noqa: E402

from camkit.engine import Engine, ReceiptStore  # noqa: E402

FAST_RECONNECT = WaitForJobReconnect(
    delays=(0.0,), give_up_after=0.0, quiet_after=5.0, look_on_loss=True
)
DATA_FILE = "urn:adsk.wipprod:dm.lineage:plate-A"
IDENTITY = [
    1.0,
    0.0,
    0.0,
    0.0,
    0.0,
    1.0,
    0.0,
    0.0,
    0.0,
    0.0,
    1.0,
    0.0,
    0.0,
    0.0,
    0.0,
    1.0,
]
# Part X -> world Y, part Y -> world -X, translated by (10, 20, 5) mm.
ROTATED = [
    0.0,
    -1.0,
    0.0,
    10.0,
    1.0,
    0.0,
    0.0,
    20.0,
    0.0,
    0.0,
    1.0,
    5.0,
    0.0,
    0.0,
    0.0,
    1.0,
]
SHOP_LIBRARY_URL = "systemlibraryroot://Samples/Milling Tools (Metric).json"
LIBRARY_JSON = json.dumps(
    {
        "data": [
            {
                "guid": "g-1",
                "type": "drill",
                "description": "6mm drill",
                "unit": "millimeters",
                "geometry": {"DC": 6.0},
                "post-process": {"number": 1},
            }
        ]
    }
)


@dataclass
class FakeDocument:
    """The active document as the fake add-in reports it."""

    name: str = "Plate v3"
    session: str = "session:" + "ab" * 16
    data_file_id: str | None = DATA_FILE
    version_id: str = "ver-3"
    version_number: int = 3
    modified: bool = False
    occurrence_path: str = "Plate:1"
    body_revision: str = "rev-1"
    transform: list[float] = field(default_factory=lambda: list(ROTATED))
    selected: bool = True

    def identity(self) -> dict[str, object]:
        saved = self.data_file_id is not None
        return {
            "name": self.name,
            "session_handle": self.session,
            "is_saved": saved,
            "is_modified": self.modified,
            "data_file": {
                "id": self.data_file_id,
                "version_id": self.version_id,
                "version_number": self.version_number,
            }
            if saved
            else None,
        }

    def target(self) -> dict[str, object]:
        return {
            "occurrence_path": self.occurrence_path,
            "is_root": self.occurrence_path == "",
            "component_name": "Plate",
            "body_name": "Body1",
            "body_revision": self.body_revision,
            "transform_mm": list(self.transform),
        }


class FakeFusion:
    """A fake add-in serving ``kit_context``, ``kit_capture`` and the library."""

    def __init__(self, document: FakeDocument | None = None) -> None:
        self.document: FakeDocument | None = document or FakeDocument()
        self.host = FakeHost()
        self.exports = 0
        self.unit_statement = b""
        """A STEP length-unit declaration written into every export."""
        self.cam_product = True
        """False: a part opened from STEP, with no Manufacture data yet."""
        self.host.tools.update(
            {
                "kit_context": self._context,
                "kit_capture": self._capture,
                "kit_tool_library": self._library,
                "kit_tool_libraries": self._libraries,
            }
        )

    @property
    def instance(self) -> str:
        return self.host.instance

    @property
    def handle(self) -> str:
        assert self.document is not None
        return f"{self.host.instance}/{self.document.session}"

    def _no_design(self) -> dict[str, object]:
        message = "No document is open in Fusion."
        return error(message, {"error": message, "code": "no_active_design"})

    def _context(self, args: dict[str, object]) -> dict[str, object]:
        doc = self.document
        if doc is None:
            return self._no_design()
        selected = [doc.occurrence_path] if doc.selected else []
        return ok(
            {
                "document": doc.identity(),
                "has_cam": True,
                "workspace_id": "FusionSolidEnvironment",
                "selection": {
                    "count": len(selected),
                    "items": [
                        {"object_type": "o", "occurrence_path": p} for p in selected
                    ],
                    "truncated": False,
                },
                "targets": [doc.target()],
                "targets_total": 1,
                "targets_truncated": False,
                "occurrence_walk_complete": True,
                "default_target": doc.occurrence_path if doc.selected else None,
                "default_reason": "selected eligible occurrence"
                if doc.selected
                else "1 eligible occurrences; select one in Fusion or name it",
            }
        )

    def _capture(self, args: dict[str, object]) -> dict[str, object]:
        doc = self.document
        if doc is None:
            return self._no_design()
        expected = args.get("expect_document")
        if expected is not None and expected != doc.session:
            message = "The active document changed."
            return error(
                message, {"error": message, "blocked_by": ["active_document_changed"]}
            )
        if args.get("require_saved") and doc.data_file_id is None:
            message = "Save the design once so it has a durable identity."
            return error(message, {"error": message, "code": "save_required"})
        path = Path(str(args["file_path"]))
        assert path.is_absolute() and not path.exists()
        self.exports += 1
        # Exporter metadata differs per export, like Fusion's timestamped header.
        path.write_bytes(
            b"ISO-10303-21;\n/* export %d rev %s */\n%sEND-ISO-10303-21;\n"
            % (self.exports, doc.body_revision.encode(), self.unit_statement)
        )
        return ok(
            {
                "document": doc.identity(),
                **doc.target(),
                "bounding_box_mm": {"min": [0, 0, -10], "max": [50, 40, 0]},
                "export_frame": "component",
                "file_path": str(path),
                "size_bytes": path.stat().st_size,
            }
        )

    def _library(self, args: dict[str, object]) -> dict[str, object]:
        source = str(args.get("source", "document"))
        if source == "document" and not self.cam_product:
            message = "This document has no CAM (Manufacture) product yet."
            return error(message, {"error": message, "code": "no_cam_product"})
        if source == "url" and args.get("url") != SHOP_LIBRARY_URL:
            message = f"No tool library at '{args.get('url')}'."
            return error(message, {"error": message, "code": "library_not_found"})
        return ok(
            {
                "source": source,
                "url": args.get("url"),
                "json": LIBRARY_JSON,
                "sha256": hashlib.sha256(LIBRARY_JSON.encode()).hexdigest(),
            }
        )

    def _libraries(self, args: dict[str, object]) -> dict[str, object]:
        return ok(
            {
                "libraries": [
                    {"location": "local", "name": "Shop", "url": SHOP_LIBRARY_URL}
                ],
                "truncated": False,
            }
        )

    def count(self, tool: str) -> int:
        return sum(1 for name, _ in self.host.calls if name == tool)


@contextmanager
def running(home: Path, *hosts: FakeFusion) -> Iterator[None]:
    """Start the hosts and publish their discovery records under ``home``."""
    started: list[FakeFusion] = []
    try:
        for h in hosts:
            h.host.__enter__()
            started.append(h)
            h.host.publish(home / "runtime" / "instances")
        yield
    finally:
        for h in started:
            h.host.__exit__()


def engine_factory(fake: FakeEngine) -> Callable[[ReceiptStore], Engine]:
    def make(store: ReceiptStore) -> Engine:
        return Engine.open(
            api_key=API_KEY,
            base_url="https://api.example.test",
            store=store,
            timeout_s=5.0,
            _transport=fake.transport,
            _reconnect=FAST_RECONNECT,
        )

    return make


SHOP_TOML = """\
schema_version = 1
material = "Aluminum"
workholding = "syntheticVise"

[stock]
origin_mm = [0, 0, 0]
x_axis = [1, 0, 0]
z_axis = [0, 0, 1]
lower_mm = [-25, -20, -10]
upper_mm = [25, 20, 2]

[frame]
origin_mm = [0, 0, 2]
x_axis = [1, 0, 0]
z_axis = [0, 0, 1]

[library]
source = "document"

[machine]
max_rpm = 8000
"""

__all__ = [
    "API_KEY",
    "DATA_FILE",
    "IDENTITY",
    "LIBRARY_JSON",
    "ROTATED",
    "SHOP_LIBRARY_URL",
    "SHOP_TOML",
    "FakeDocument",
    "FakeEngine",
    "FakeFusion",
    "engine_factory",
    "running",
]
