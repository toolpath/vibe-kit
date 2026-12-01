"""The user's own setup and library (vibe-kit's ``fusion_tests/test_setups.py``
and ``test_tool_library.py``, on the kit's add-in). Apply adopts an existing
setup without changing its WCS or stock, and a library tool is made as the
library states it."""

from __future__ import annotations

from camkit.geometry import Frame, Vec3

from .conftest import TOP, Plate

# The user's WCS: the plate's top centre, x along the part's y.
USERS = Frame(Vec3(0.0, 0.0, 0.0), Vec3(0.0, 1.0, 0.0), Vec3(0.0, 0.0, 1.0))


def test_the_users_setup_takes_the_operations_and_keeps_its_wcs_and_stock(
    plate: Plate,
) -> None:
    stock = plate.export.initial_stock
    users = plate.fusion.create_setup(
        "Op1",
        plate.target,
        wcs=USERS,
        stock_lower=stock.bounds_min,
        stock_upper=stock.bounds_max,
        document=plate.document,
    )
    before = plate.setup(users.setup_id)
    face, tool = plate.spec("1 FacingRough")
    adopted = plate.prepare("Op1", USERS, (face,), setup_id=users.setup_id)
    assert adopted.setup_id == users.setup_id
    made = plate.execute(adopted.setup_id, face, tool)
    assert made.ok, made
    after = plate.setup(users.setup_id)
    assert (after.wcs_origin, after.wcs_x_axis, after.wcs_z_axis) == (
        before.wcs_origin,
        before.wcs_x_axis,
        before.wcs_z_axis,
    )
    assert (after.stock_mode, after.stock_lower, after.stock_upper) == (
        before.stock_mode,
        before.stock_lower,
        before.stock_upper,
    )
    again = plate.prepare("Op1", USERS, (face,), setup_id=users.setup_id)
    assert again.setup_id == users.setup_id
    assert plate.read("result = cam.setups.count") == 1
    assert plate.operation_names(users.setup_id) == [face.name]


def test_a_library_tool_is_made_as_the_library_states_it(plate: Plate) -> None:
    face, tool = plate.spec("1 FacingRough")
    setup = plate.prepare("Live library", TOP, (face,))
    made = plate.execute(setup.setup_id, face, tool)
    assert made.ok and made.operation is not None, made
    used = made.operation.tool
    [entry] = [t for t in plate.fusion.document_tools() if t.index == tool.index]
    assert used is not None and entry.description is not None
    assert (
        (used.guid, used.number)
        == (entry.guid, entry.number)
        == (
            "9a6853dc-022b-59c7-a831-9606b303068e",
            5,
        )
    )
    assert entry.description in used.description, used
    assert used.diameter_mm is not None and abs(used.diameter_mm - 6.0) < 1e-9
