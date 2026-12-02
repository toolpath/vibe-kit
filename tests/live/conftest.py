"""Tests against a running Fusion and the kit's add-in.

They run only with ``CAMKIT_LIVE=1``; then a missing Fusion fails them instead
of skipping. They need the development add-in, which has the modelling tools
the fixture plate is built with:

    uv run --locked python packaging/assemble_addin.py --dev --install
    # restart Fusion, then:
    CAMKIT_LIVE=1 uv run --locked pytest -q -p no:cacheprovider tests/live

Each test builds the plate of ``examples/fixture/create_plate.py`` in a new,
unsaved document, adds ``shop-library.json``'s tools, and closes the document
unsaved at the end. Nothing is saved and no Engine call is made: the passes
come from plate A's recorded CAM export.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

import pytest

from camkit._json import JSONValue
from camkit.cam_export import CamExport, read
from camkit.cam_export.translate import PassTranslation, translate_setups
from camkit.cam_export.translate.operations import OperationSpec
from camkit.fusion import Fusion
from camkit.fusion import exec as ex
from camkit.fusion.records import CaptureTarget, OperationRecord, SetupRecord
from camkit.geometry import Frame, Vec3

ROOT = Path(__file__).resolve().parents[2]
PLATE_A = ROOT / "tests" / "fixtures" / "plate" / "cam_export" / "plate_a_top.zip"
WORKSPACE_ID = "live-tests"


@pytest.fixture(autouse=True)
def _hide_the_machine() -> None:
    """Live tests use this machine's Fusion and kit root, so nothing is hidden
    (this replaces the hermetic fixture of ``tests/conftest.py`` here)."""


def _create_plate() -> ModuleType:
    path = ROOT / "examples" / "fixture" / "create_plate.py"
    spec = importlib.util.spec_from_file_location("create_plate", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # its dataclasses look their module up
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="session")
def fusion() -> Iterator[Fusion]:
    if os.environ.get("CAMKIT_LIVE") != "1":
        pytest.skip("live: set CAMKIT_LIVE=1 with Fusion and the dev add-in running")
    with Fusion.connect() as connected:
        if "doc_new" not in connected.capabilities:
            pytest.fail("live tests need the dev add-in (assemble_addin.py --dev)")
        yield connected


@dataclass
class Plate:
    """The fixture plate in a new, unsaved document."""

    fusion: Fusion
    document: str
    target: CaptureTarget
    export: CamExport
    passes: tuple[PassTranslation, ...]

    def tool(self, name: str) -> ex.ExecTool:
        """The document library's tool whose description is ``name``."""
        library = self.fusion.document_tools()
        [entry] = [t for t in library if t.description == name]
        return ex.ExecTool(entry.index, library.entry_sha256(entry.index))

    def spec(self, name: str) -> tuple[OperationSpec, ex.ExecTool]:
        """Plate A's operation ``name`` and the library tool its pass uses."""
        for translation in self.passes:
            for op in translation.operations:
                if op.name == name:
                    tool = self.export.tools[translation.pass_.tool]
                    return op, self.tool(tool.name)
        raise KeyError(name)

    def owner(self, logical_id: str) -> ex.Ownership:
        return ex.Ownership(WORKSPACE_ID, logical_id, f"m-{logical_id}")

    def prepare(
        self,
        name: str,
        wcs: Frame,
        specs: tuple[OperationSpec, ...] = (),
        **kwargs: object,
    ) -> ex.PreparedSetup:
        stock = self.export.initial_stock
        return self.fusion.prepare_setup(
            name,
            self.target,
            wcs=wcs,
            stock_lower=stock.bounds_min,
            stock_upper=stock.bounds_max,
            owner=self.owner(name),
            specs=specs,
            document=self.document,
            **kwargs,  # type: ignore[arg-type]
        )

    def execute(
        self,
        setup_id: int,
        spec: OperationSpec,
        tool: ex.ExecTool,
        before: int | None = None,
    ) -> ex.OperationOutcome:
        return self.fusion.execute_operation(
            setup_id,
            self.target,
            spec,
            tool=tool,
            owner=self.owner(spec.name),
            document=self.document,
            before=before,
        )

    def read(self, code: str, **args: JSONValue) -> JSONValue:
        """``result`` of read-only Fusion Python on this document."""
        return self.fusion.python(code, args=args, document=self.document).result

    def operation_names(self, setup_id: int) -> JSONValue:
        return self.read(
            "[s] = [s for s in cam.setups if s.operationId == args['id']]\n"
            "result = [o.name for o in s.operations]",
            id=setup_id,
        )

    def tree_names(self, setup_id: int) -> JSONValue:
        """The setup's children as the CAM tree shows them."""
        return self.read(
            "[s] = [s for s in cam.setups if s.operationId == args['id']]\n"
            "result = [s.children.item(i).name for i in range(s.children.count)]",
            id=setup_id,
        )

    def operation(self, operation_id: int, *names: str) -> OperationRecord:
        [row] = self.fusion.operations([operation_id], list(names))
        return row

    def setup(self, setup_id: int) -> SetupRecord:
        return self.fusion.setup(setup_id)


CLOSE = """
assert doc.dataFile is None, "only an unsaved scratch document is closed"
result = doc.close(False)
"""


@pytest.fixture
def plate(fusion: Fusion) -> Iterator[Plate]:
    create_plate = _create_plate()
    document = str(create_plate.build(fusion, placed=False))
    try:
        fusion.call("view_switch_workspace", {"workspace": "manufacture"})
        fusion.import_tools(create_plate.LIBRARY.read_bytes(), document=document)
        [target] = [t for t in fusion.context().targets if t.occurrence_path == ""]
        export = read(PLATE_A)
        [setup] = translate_setups(export)
        yield Plate(fusion, document, target, export, setup.passes)
    finally:
        fusion.python(CLOSE, mode="write", document=document)


# Plate A's frame, and the frame from the plate's +X end at its side hole's height.
TOP = Frame(Vec3(0.0, 0.0, 0.0), Vec3(1.0, 0.0, 0.0), Vec3(0.0, 0.0, 1.0))
SIDE = Frame(Vec3(24.0, 0.0, -5.0), Vec3(0.0, 1.0, 0.0), Vec3(1.0, 0.0, 0.0))
SIDE_HOLE = Vec3(24.0, -9.0, -5.0)
