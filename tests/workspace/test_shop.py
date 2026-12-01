from pathlib import Path

import pytest

from camkit.errors import InvalidInput
from camkit.geometry import Frame, RigidTransform, Vec3
from camkit.workspace import shop
from camkit.workspace.shop import (
    EffectiveShop,
    LibraryKind,
    LibrarySource,
    MachineLimits,
    Material,
    PlacedStock,
    ShopInputs,
    ShopOverrides,
    Sourced,
    SourceScope,
    Workholding,
)

# Synthetic planning fixture from the implementation plan.
SAMPLE = """\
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

PLACEMENT = [0, -1, 0, 12.5, 1, 0, 0, -3, 0, 0, 1, 40, 0, 0, 0, 1]
PLACEMENT_TOML = "[0, -1, 0, 12.5, 1, 0, 0, -3, 0, 0, 1, 40, 0, 0, 0, 1]"
IDENTITY_TOML = "[1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]"

FULL = f"""\
schema_version = 1
material = "StainlessSteel"
workholding = "vacuumTable"
spoilboard_height_mm = 3.5

[stock]
origin_mm = [1, 2, 3]
x_axis = [0, 1, 0]
z_axis = [0, 0, 1]
lower_mm = [-1, -2, -3]
upper_mm = [4, 5, 6]

[frame]
origin_mm = [10, 20, 30]
x_axis = [0, 0, 1]
z_axis = [1, 0, 0]

[library]
source = "file"
path = "libs/shop.json"

[library.presets]
face = ["Face A", "Face B"]
wallFinish = ["Wall"]
threadMill = ["T"]

[machine]
name = "Haas VF-2 \\"A\\""
max_rpm = 10000
tool_change_seconds = 4.5

[source]
occurrence_path = "Part:1+Plate:1"
body_revision = "rev-9"
placement = {PLACEMENT_TOML}
"""

STOCK_HEAD = "[stock]\norigin_mm = [0,0,0]\nx_axis = [1,0,0]\nz_axis = [0,0,1]\n"
STOCK_TABLE = STOCK_HEAD + "lower_mm = [0,0,0]\nupper_mm = [1,1,1]\n"
FRAME_TABLE = "[frame]\norigin_mm = [0,0,0]\nx_axis = [1,0,0]\nz_axis = [0,0,1]\n"
SOURCE_TABLE = f'[source]\noccurrence_path = "a"\nbody_revision = "b"\nplacement = {IDENTITY_TOML}\n'


def problems(text: str, path: Path | None = None) -> dict[str, str]:
    """The ``path -> problem`` lines of the one InvalidInput that ``text`` raises."""
    with pytest.raises(InvalidInput) as e:
        shop.loads(text, path=path)
    assert e.value.code == "invalid_shop_inputs"
    out: dict[str, str] = {}
    for line in e.value.message.splitlines()[1:]:
        assert line.startswith("  ")
        key, _, problem = line.strip().partition(": ")
        out[key] = problem
    return out


def only(text: str) -> tuple[str, str]:
    found = problems(text)
    assert len(found) == 1, found
    ((key, problem),) = found.items()
    return key, problem


def with_sample(old: str, new: str) -> str:
    assert old in SAMPLE
    return SAMPLE.replace(old, new)


# -- acceptance --------------------------------------------------------------


def test_plan_sample_loads() -> None:
    s = shop.loads(SAMPLE)
    assert s.material is Material.ALUMINUM
    assert s.workholding is Workholding.SYNTHETIC_VISE
    assert s.spoilboard_height_mm is None
    assert s.stock == PlacedStock(
        Frame(Vec3(0, 0, 0), Vec3(1, 0, 0), Vec3(0, 0, 1)),
        Vec3(-25, -20, -10),
        Vec3(25, 20, 2),
    )
    assert s.frame == Frame(Vec3(0, 0, 2), Vec3(1, 0, 0), Vec3(0, 0, 1))
    assert s.library == LibrarySource(LibraryKind.DOCUMENT)
    assert s.machine == MachineLimits(max_rpm=8000)
    assert s.source is None
    assert s.path is None


def test_only_schema_version_is_required() -> None:
    assert shop.loads("schema_version = 1\n") == ShopInputs()


def test_full_document_loads_every_field(tmp_path: Path) -> None:
    path = tmp_path / "job" / "shop.toml"
    s = shop.loads(FULL, path=path)
    assert s.material is Material.STAINLESS_STEEL
    assert s.workholding is Workholding.VACUUM_TABLE
    assert s.spoilboard_height_mm == 3.5
    assert s.frame == Frame(Vec3(10, 20, 30), Vec3(0, 0, 1), Vec3(1, 0, 0))
    assert s.library is not None
    assert s.library.kind is LibraryKind.FILE
    assert s.library.presets == {
        "face": ("Face A", "Face B"),
        "wallFinish": ("Wall",),
        "threadMill": ("T",),
    }
    assert s.machine == MachineLimits('Haas VF-2 "A"', 10000, 4.5)
    assert s.source == SourceScope(
        "Part:1+Plate:1", "rev-9", RigidTransform.from_matrix4(PLACEMENT)
    )
    assert s.path == path


def test_stock_frame_is_built_through_frame() -> None:
    edited = with_sample(
        "x_axis = [1, 0, 0]\nz_axis = [0, 0, 1]\nlower",
        "x_axis = [0, 1, 0]\nz_axis = [0, 0, 1]\nlower",
    )
    s = shop.loads(edited)
    assert s.stock is not None
    assert s.stock.frame.y_axis == Vec3(-1, 0, 0)


def test_integer_and_float_numbers_are_both_accepted() -> None:
    s = shop.loads(with_sample("[0, 0, 2]", "[0.0, 0, 2.5]"))
    assert s.frame is not None
    assert s.frame.origin == Vec3(0, 0, 2.5)


@pytest.mark.parametrize("kind", ["Aluminum", "LowCarbonSteel", "StainlessSteel"])
def test_every_material_is_accepted(kind: str) -> None:
    assert shop.loads(f'schema_version = 1\nmaterial = "{kind}"').material == kind


@pytest.mark.parametrize("kind", ["thinAir", "syntheticVise", "vacuumTable"])
def test_every_workholding_is_accepted(kind: str) -> None:
    assert shop.loads(f'schema_version = 1\nworkholding = "{kind}"').workholding == kind


def test_every_sdk_preset_purpose_is_accepted() -> None:
    body = "\n".join(f'{k} = ["p"]' for k in shop.PRESET_PURPOSES)
    text = f'schema_version = 1\n[library]\nsource = "document"\n[library.presets]\n{body}\n'
    s = shop.loads(text)
    assert s.library is not None
    assert set(s.library.presets) == set(shop.PRESET_PURPOSES)
    assert len(shop.PRESET_PURPOSES) == 16


def test_preset_limits_are_inclusive() -> None:
    names = ", ".join(f'"{"x" * 100}"' for _ in range(8))
    text = f'schema_version = 1\n[library]\nsource = "document"\n[library.presets]\ndrill = [{names}]\n'
    s = shop.loads(text)
    assert s.library is not None
    assert len(s.library.presets["drill"]) == 8


def test_machine_limits_edges() -> None:
    text = f'schema_version = 1\n[machine]\nname = "{"m" * 100}"\ntool_change_seconds = 0\n'
    assert shop.loads(text).machine == MachineLimits("m" * 100, None, 0.0)


# -- library paths -----------------------------------------------------------

FILE_LIB = 'schema_version = 1\n[library]\nsource = "file"\npath = "{}"\n'


def test_relative_library_path_resolves_against_the_shop_file(tmp_path: Path) -> None:
    shop_file = tmp_path / "job" / "shop.toml"
    s = shop.loads(FILE_LIB.format("../libs/./shop.json"), path=shop_file)
    assert s.library is not None
    assert s.library.path == tmp_path / "libs" / "shop.json"


def test_relative_path_ignores_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    shop_file = tmp_path / "job" / "shop.toml"
    s = shop.loads(FILE_LIB.format("lib.json"), path=shop_file)
    assert s.library is not None
    assert s.library.path == tmp_path / "job" / "lib.json"


def test_absolute_library_path_is_kept(tmp_path: Path) -> None:
    target = tmp_path / "abs" / "lib.json"
    shop_file = tmp_path / "job" / "shop.toml"
    s = shop.loads(FILE_LIB.format(target.as_posix()), path=shop_file)
    assert s.library is not None
    assert s.library.path == target


def test_relative_path_stays_relative_without_a_shop_file() -> None:
    s = shop.loads(FILE_LIB.format("lib.json"))
    assert s.library is not None
    assert s.library.path == Path("lib.json")


def test_load_reads_the_file_and_resolves_beside_it(tmp_path: Path) -> None:
    (tmp_path / "shop.toml").write_text(FILE_LIB.format("lib.json"), encoding="utf-8")
    s = shop.load(tmp_path / "shop.toml")
    assert s.path == tmp_path / "shop.toml"
    assert s.library is not None
    assert s.library.path == tmp_path / "lib.json"


def test_load_missing_file_is_invalid_input(tmp_path: Path) -> None:
    with pytest.raises(InvalidInput) as e:
        shop.load(tmp_path / "nope.toml")
    assert e.value.code == "shop_inputs_unreadable"


# -- round trip --------------------------------------------------------------


def test_dumps_round_trips_the_sample() -> None:
    s = shop.loads(SAMPLE)
    assert shop.loads(shop.dumps(s)) == s


def test_dumps_round_trips_every_field(tmp_path: Path) -> None:
    path = tmp_path / "job" / "shop.toml"
    s = shop.loads(FULL, path=path)
    text = shop.dumps(s)
    assert 'path = "libs/shop.json"' in text  # written relative to the shop file
    assert shop.loads(text, path=path) == s
    assert shop.dumps(shop.loads(text, path=path)) == text


def test_dumps_round_trips_awkward_numbers_and_strings() -> None:
    s = ShopInputs(
        machine=MachineLimits(
            'quote " back \\ tab \t nl \n bell \x07 del \x7f é \U0001f600', 1, 0.1
        ),
        frame=Frame(Vec3(1e-7, -0.0, 12345678.125), Vec3(1, 0, 0), Vec3(0, 0, 1)),
    )
    assert shop.loads(shop.dumps(s)) == s


def test_dumps_round_trips_a_library_outside_the_job_directory(tmp_path: Path) -> None:
    path = tmp_path / "job" / "shop.toml"
    s = shop.loads(FILE_LIB.format("../libs/a.json"), path=path)
    assert shop.loads(shop.dumps(s), path=path) == s


def test_save_writes_what_dumps_returns(tmp_path: Path) -> None:
    s = shop.loads(SAMPLE)
    shop.save(s, tmp_path / "shop.toml")
    assert shop.load(tmp_path / "shop.toml").frame == s.frame


# -- rejections --------------------------------------------------------------


def test_invalid_toml() -> None:
    key, problem = only("schema_version = ")
    assert key == "$"
    assert "invalid TOML" in problem


def test_schema_version_is_required_and_checked() -> None:
    assert only('material = "Aluminum"')[0] == "schema_version"
    assert only("schema_version = 2") == ("schema_version", "unsupported, must be 1")
    assert only("schema_version = true")[0] == "schema_version"
    assert only('schema_version = "1"')[0] == "schema_version"
    assert only("schema_version = 1.0")[0] == "schema_version"


def test_unsupported_version_is_reported_alone() -> None:
    assert problems("schema_version = 2\nbogus = 1\n") == {
        "schema_version": "unsupported, must be 1"
    }


@pytest.mark.parametrize(
    ("table", "path"),
    [
        ("", "extra"),
        (STOCK_TABLE, "stock.extra"),
        (FRAME_TABLE, "frame.extra"),
        ('[library]\nsource = "document"\n', "library.extra"),
        (
            '[library]\nsource = "document"\n[library.presets]\n',
            "library.presets.extra",
        ),
        ("[machine]\n", "machine.extra"),
        (SOURCE_TABLE, "source.extra"),
    ],
)
def test_unknown_keys_are_rejected_at_every_level(table: str, path: str) -> None:
    # ``extra`` lands in the last table of ``table`` (or at the top level).
    assert problems(f"schema_version = 1\n{table}extra = 1\n") == {path: "unknown key"}


def test_exemplar_operations_are_no_longer_an_input() -> None:
    """``[operations.<profile>]`` exemplars fed the retired drill/pocket path;
    every process value now comes from the plan's CAM export."""
    text = 'schema_version = 1\n[operations.drill]\ndocument_id = "d1"\n'
    assert only(text) == ("operations", "unknown key")


def test_unknown_preset_purpose_is_rejected() -> None:
    text = 'schema_version = 1\n[library]\nsource = "document"\n[library.presets]\nwall_finish = ["a"]\n'
    assert only(text) == ("library.presets.wall_finish", "unknown key")


@pytest.mark.parametrize("bad", ["nan", "inf", "-inf"])
def test_nonfinite_numbers_are_rejected(bad: str) -> None:
    found = problems(with_sample("[0, 0, 2]", f"[0, {bad}, 2]"))
    assert found == {"frame.origin_mm[1]": "must be a finite number"}


def test_nonfinite_scalars_are_rejected() -> None:
    text = (
        'schema_version = 1\nworkholding = "vacuumTable"\nspoilboard_height_mm = nan\n'
    )
    assert only(text) == ("spoilboard_height_mm", "must be a finite number")
    assert only("schema_version = 1\n[machine]\ntool_change_seconds = inf\n") == (
        "machine.tool_change_seconds",
        "must be a finite number",
    )


def test_wrong_types_name_their_field() -> None:
    found = problems(
        'schema_version = 1\nmaterial = 3\nworkholding = true\nstock = "box"\n'
        "frame = [1]\nlibrary = 1\nmachine = 2\nsource = 0\n"
    )
    assert found["material"].startswith("must be one of")
    assert found["workholding"].startswith("must be one of")
    for key in ("stock", "frame", "library", "machine", "source"):
        assert found[key] == "expected a table"


def test_vector_shape_and_element_errors() -> None:
    assert only(with_sample("[0, 0, 2]", "[0, 2]")) == (
        "frame.origin_mm",
        "expected 3 numbers, got 2",
    )
    assert only(with_sample("[0, 0, 2]", '"0 0 2"')) == (
        "frame.origin_mm",
        "expected an array of 3 numbers",
    )
    assert only(with_sample("[0, 0, 2]", '[0, "1", 2]')) == (
        "frame.origin_mm[1]",
        "expected a number",
    )
    assert only(with_sample("[0, 0, 2]", "[0, true, 2]")) == (
        "frame.origin_mm[1]",
        "expected a number",
    )


def test_unknown_material_and_workholding() -> None:
    assert only(with_sample('"Aluminum"', '"Titanium"'))[0] == "material"
    assert only(with_sample('"syntheticVise"', '"clamps"'))[0] == "workholding"
    assert only(with_sample('"Aluminum"', '"aluminum"'))[0] == "material"  # exact


@pytest.mark.parametrize("holding", ['"thinAir"', '"syntheticVise"'])
def test_spoilboard_is_only_for_vacuum_tables(holding: str) -> None:
    text = f"schema_version = 1\nworkholding = {holding}\nspoilboard_height_mm = 5\n"
    assert only(text) == (
        "spoilboard_height_mm",
        "allowed only with workholding = vacuumTable",
    )


def test_spoilboard_without_workholding_is_rejected() -> None:
    key, _ = only("schema_version = 1\nspoilboard_height_mm = 5\n")
    assert key == "spoilboard_height_mm"


def test_spoilboard_must_not_be_negative() -> None:
    text = (
        'schema_version = 1\nworkholding = "vacuumTable"\nspoilboard_height_mm = -1\n'
    )
    assert only(text) == ("spoilboard_height_mm", "must not be negative")


def test_stock_requires_every_field() -> None:
    assert problems("schema_version = 1\n[stock]\n") == {
        "stock.origin_mm": "required",
        "stock.x_axis": "required",
        "stock.z_axis": "required",
        "stock.lower_mm": "required",
        "stock.upper_mm": "required",
    }


def test_frame_requires_every_field() -> None:
    assert set(problems("schema_version = 1\n[frame]\n")) == {
        "frame.origin_mm",
        "frame.x_axis",
        "frame.z_axis",
    }


def test_non_unit_stock_x_axis_is_named() -> None:
    found = problems(
        with_sample(
            "x_axis = [1, 0, 0]\nz_axis = [0, 0, 1]\nlower",
            "x_axis = [2, 0, 0]\nz_axis = [0, 0, 1]\nlower",
        )
    )
    assert list(found) == ["stock.x_axis"]
    assert "not a unit vector" in found["stock.x_axis"]


def test_non_unit_frame_z_axis_is_named() -> None:
    found = problems(
        with_sample(
            "[0, 0, 2]\nx_axis = [1, 0, 0]\nz_axis = [0, 0, 1]",
            "[0, 0, 2]\nx_axis = [1, 0, 0]\nz_axis = [0, 0, 0.5]",
        )
    )
    assert list(found) == ["frame.z_axis"]
    assert "not a unit vector" in found["frame.z_axis"]


def test_nonorthogonal_axes_are_rejected() -> None:
    edited = with_sample("z_axis = [0, 0, 1]\nlower_mm", "z_axis = [1, 0, 0]\nlower_mm")
    key, problem = only(edited)
    assert key == "stock"
    assert "not orthogonal" in problem


def test_zero_axis_is_rejected() -> None:
    edited = with_sample("z_axis = [0, 0, 1]\nlower_mm", "z_axis = [0, 0, 0]\nlower_mm")
    assert only(edited)[0] == "stock.z_axis"


def test_reversed_and_zero_thickness_bounds_are_rejected() -> None:
    found = problems(with_sample("upper_mm = [25, 20, 2]", "upper_mm = [-30, -20, 2]"))
    assert list(found) == ["stock.upper_mm[0]", "stock.upper_mm[1]"]
    assert "reversed" in found["stock.upper_mm[0]"]
    assert "zero-thickness" in found["stock.upper_mm[1]"]


def test_library_source_rules() -> None:
    head = "schema_version = 1\n[library]\n"
    assert only(head) == ("library.source", "required")
    assert only(head + 'source = "cloud"')[0] == "library.source"
    assert only(head + 'source = "fusion_library"') == (
        "library.url",
        'required with source = "fusion_library"',
    )
    assert only(head + 'source = "file"') == (
        "library.path",
        'required with source = "file"',
    )
    assert only(head + 'source = "document"\nurl = "x"')[0] == "library.url"
    assert only(head + 'source = "document"\npath = "x"')[0] == "library.path"
    assert only(head + 'source = "file"\npath = "x"\nurl = "y"')[0] == "library.url"
    assert only(head + 'source = "fusion_library"\nurl = ""') == (
        "library.url",
        "must not be empty",
    )
    assert only(head + 'source = "file"\npath = 4')[0] == "library.path"


def test_fusion_library_url_is_kept() -> None:
    text = 'schema_version = 1\n[library]\nsource = "fusion_library"\nurl = "fusion://x/y"\n'
    assert shop.loads(text).library == LibrarySource(
        LibraryKind.FUSION_LIBRARY, url="fusion://x/y"
    )


def test_preset_rules() -> None:
    head = 'schema_version = 1\n[library]\nsource = "document"\n[library.presets]\n'
    nine = ", ".join('"a"' for _ in range(9))
    assert only(head + f"drill = [{nine}]") == (
        "library.presets.drill",
        "must list 1 to 8 names (got 9)",
    )
    assert only(head + "drill = []")[0] == "library.presets.drill"
    assert only(head + 'drill = "one"') == (
        "library.presets.drill",
        "expected an array of preset names",
    )
    assert only(head + 'drill = ["ok", ""]') == (
        "library.presets.drill[1]",
        "must not be empty",
    )
    assert only(head + f'drill = ["{"x" * 101}"]') == (
        "library.presets.drill[0]",
        "must be at most 100 characters (got 101)",
    )
    assert only(head + 'drill = ["ok", 3]') == (
        "library.presets.drill[1]",
        "expected a string",
    )


def test_machine_rules() -> None:
    head = "schema_version = 1\n[machine]\n"
    assert only(head + "max_rpm = 0") == ("machine.max_rpm", "must be positive")
    assert only(head + "max_rpm = -5")[0] == "machine.max_rpm"
    assert only(head + "max_rpm = 8000.0") == ("machine.max_rpm", "expected an integer")
    assert only(head + "max_rpm = true") == ("machine.max_rpm", "expected an integer")
    assert only(head + "tool_change_seconds = -1") == (
        "machine.tool_change_seconds",
        "must not be negative",
    )
    assert only(head + 'name = ""')[0] == "machine.name"
    assert only(head + f'name = "{"m" * 101}"')[0] == "machine.name"
    assert only(head + "name = 5") == ("machine.name", "expected a string")


def test_source_rules() -> None:
    head = "schema_version = 1\n[source]\n"
    assert set(problems(head)) == {
        "source.occurrence_path",
        "source.body_revision",
        "source.placement",
    }
    base = 'occurrence_path = "a"\nbody_revision = "b"\n'
    assert only(head + base + "placement = [1, 2, 3]") == (
        "source.placement",
        "expected 16 numbers (row-major 4x4, mm)",
    )
    reflection = "[-1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]"
    key, problem = only(head + base + f"placement = {reflection}")
    assert key == "source.placement"
    assert "reflection" in problem
    text = (
        head + base + 'placement = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, "1"]'
    )
    assert only(text) == ("source.placement[15]", "expected a number")
    # "" is the root body's occurrence path; an empty revision is refused.
    empty = (
        f'{head}occurrence_path = ""\nbody_revision = ""\nplacement = {IDENTITY_TOML}'
    )
    assert only(empty) == ("source.body_revision", "must not be empty")


def test_all_errors_are_collected_into_one_exception() -> None:
    text = """\
schema_version = 1
material = "Brass"
bogus = 1
workholding = "thinAir"
spoilboard_height_mm = 1

[stock]
origin_mm = [0, 0]
x_axis = [1, 0, 0]
z_axis = [0, 0, 1]
lower_mm = [0, 0, 0]
upper_mm = [1, 1, 0]

[machine]
max_rpm = 0
"""
    with pytest.raises(InvalidInput) as e:
        shop.loads(text, path=Path("/jobs/a/shop.toml"))
    assert e.value.code == "invalid_shop_inputs"
    assert e.value.exit_code == 2
    lines = e.value.message.splitlines()
    assert "6 errors" in lines[0]
    assert "/jobs/a/shop.toml" in lines[0]
    paths = [ln.strip().partition(": ")[0] for ln in lines[1:]]
    assert sorted(paths) == sorted(
        [
            "bogus",
            "material",
            "spoilboard_height_mm",
            "stock.origin_mm",
            "stock.upper_mm[2]",
            "machine.max_rpm",
        ]
    )


# -- resolution --------------------------------------------------------------

STOCK_A = PlacedStock(Frame.world(), Vec3(0, 0, 0), Vec3(1, 1, 1))
STOCK_B = PlacedStock(Frame.world(), Vec3(0, 0, 0), Vec3(2, 2, 2))
STOCK_C = PlacedStock(Frame.world(), Vec3(0, 0, 0), Vec3(3, 3, 3))
LIB = LibrarySource(LibraryKind.DOCUMENT)


def test_resolve_priority_is_argument_then_job_then_setup() -> None:
    explicit = ShopOverrides(material=Material.ALUMINUM, stock=STOCK_A)
    job = ShopInputs(
        material=Material.LOW_CARBON_STEEL,
        stock=STOCK_B,
        workholding=Workholding.THIN_AIR,
    )
    measured = ShopOverrides(
        material=Material.STAINLESS_STEEL,
        stock=STOCK_C,
        workholding=Workholding.VACUUM_TABLE,
        frame=Frame.world(),
    )
    eff = shop.resolve(explicit, job, measured)
    assert eff.material == Sourced(Material.ALUMINUM, "argument")
    assert eff.stock == Sourced(STOCK_A, "argument")
    assert eff.workholding == Sourced(Workholding.THIN_AIR, "shop.toml")
    assert eff.frame == Sourced(Frame.world(), "fusion_setup")
    assert eff.library is None
    assert eff.machine is None


def test_resolve_job_beats_setup_and_setup_fills_gaps() -> None:
    job = ShopInputs(stock=STOCK_B, library=LIB)
    measured = ShopOverrides(stock=STOCK_C, machine=MachineLimits(max_rpm=9000))
    eff = shop.resolve(None, job, measured)
    assert eff.stock == Sourced(STOCK_B, "shop.toml")
    assert eff.library == Sourced(LIB, "shop.toml")
    assert eff.machine == Sourced(MachineLimits(max_rpm=9000), "fusion_setup")


def test_resolve_with_nothing_is_empty() -> None:
    assert shop.resolve() == EffectiveShop()
    assert shop.resolve().sources() == {}


def test_resolve_takes_a_block_whole_from_one_origin() -> None:
    job = ShopInputs(machine=MachineLimits("VF-2", 8000, 5.0))
    explicit = ShopOverrides(machine=MachineLimits(max_rpm=6000))
    eff = shop.resolve(explicit, job)
    assert eff.machine == Sourced(MachineLimits(max_rpm=6000), "argument")


def test_resolve_sources_lists_every_effective_input() -> None:
    eff = shop.resolve(
        ShopOverrides(material=Material.ALUMINUM),
        ShopInputs(library=LIB),
        ShopOverrides(stock=STOCK_A),
    )
    assert eff.sources() == {
        "material": "argument",
        "library": "shop.toml",
        "stock": "fusion_setup",
    }


def test_resolve_spoilboard_follows_the_winning_workholding() -> None:
    job = ShopInputs(workholding=Workholding.VACUUM_TABLE, spoilboard_height_mm=4.0)
    assert shop.resolve(None, job).spoilboard_height_mm == Sourced(4.0, "shop.toml")
    # An explicit workholding that is not a vacuum table drops the job's height.
    eff = shop.resolve(ShopOverrides(workholding=Workholding.THIN_AIR), job)
    assert eff.workholding == Sourced(Workholding.THIN_AIR, "argument")
    assert eff.spoilboard_height_mm is None


def test_resolve_rejects_an_explicit_spoilboard_without_vacuum_table() -> None:
    job = ShopInputs(workholding=Workholding.SYNTHETIC_VISE)
    with pytest.raises(InvalidInput) as e:
        shop.resolve(ShopOverrides(spoilboard_height_mm=3.0), job)
    assert e.value.code == "invalid_shop_inputs"
    assert "spoilboard_height_mm" in e.value.message


def test_resolve_keeps_an_explicit_spoilboard_with_vacuum_table() -> None:
    explicit = ShopOverrides(
        workholding=Workholding.VACUUM_TABLE, spoilboard_height_mm=3.0
    )
    assert shop.resolve(explicit).spoilboard_height_mm == Sourced(3.0, "argument")


def full_shop() -> EffectiveShop:
    return shop.resolve(
        ShopOverrides(
            material=Material.ALUMINUM,
            workholding=Workholding.THIN_AIR,
            stock=STOCK_A,
            library=LIB,
            frame=Frame.world(),
        )
    )


def test_analysis_needs_nothing() -> None:
    assert EffectiveShop().missing_for("analysis") == ()


def test_plan_needs_material_stock_workholding_and_library() -> None:
    assert EffectiveShop().missing_for("plan") == (
        "material",
        "stock",
        "workholding",
        "library",
    )
    eff = shop.resolve(ShopOverrides(material=Material.ALUMINUM, stock=STOCK_A))
    assert eff.missing_for("plan") == ("workholding", "library")
    # A machine or frame is not needed to plan.
    assert full_shop().missing_for("plan") == ()


def test_constrained_plan_also_needs_the_frame_z_axis() -> None:
    eff = shop.resolve(
        ShopOverrides(
            material=Material.ALUMINUM,
            workholding=Workholding.THIN_AIR,
            stock=STOCK_A,
            library=LIB,
        )
    )
    assert eff.missing_for("plan") == ()
    assert eff.missing_for("constrained_plan") == ("frame.z_axis",)
    assert full_shop().missing_for("constrained_plan") == ()


def test_apply_needs_what_planning_needs() -> None:
    assert EffectiveShop().missing_for("apply") == (
        "material",
        "stock",
        "workholding",
        "library",
    )
    assert full_shop().missing_for("apply") == ()


def test_missing_for_rejects_an_unknown_purpose() -> None:
    with pytest.raises(InvalidInput) as e:
        EffectiveShop().missing_for("launch")  # type: ignore[arg-type]
    assert e.value.code == "unknown_purpose"


def test_sample_resolves_for_a_plan() -> None:
    eff = shop.resolve(None, shop.loads(SAMPLE))
    assert eff.missing_for("plan") == ()
    assert eff.missing_for("constrained_plan") == ()
    assert eff.missing_for("apply") == ()
    assert set(eff.sources().values()) == {"shop.toml"}


def test_a_root_body_source_scope_round_trips() -> None:
    # Found 2026-11-30: dumps() writes occurrence_path = "" for a root body,
    # which loads() refused as empty.
    text = (
        'schema_version = 1\n[source]\noccurrence_path = ""\n'
        f'body_revision = "b"\nplacement = {IDENTITY_TOML}\n'
    )
    parsed = shop.loads(text)
    assert parsed.source is not None and parsed.source.occurrence_path == ""
    assert shop.loads(shop.dumps(parsed)).source == parsed.source
