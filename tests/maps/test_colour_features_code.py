"""The Fusion side of ``colour_features.py``, run against a fake design: it
colours faces by index, uncolours faces it coloured before, and clearing
touches only its own appearances. Live behaviour is checked separately."""

from __future__ import annotations

import importlib.util
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType, SimpleNamespace

from camkit._json import JSONValue
from camkit.maps.colours import APPEARANCE_PREFIX

RECIPE = (
    Path(__file__).resolve().parents[2]
    / "skills"
    / "toolpath-cam-plan"
    / "recipes"
    / "colour_features.py"
)


def recipe() -> ModuleType:
    spec = importlib.util.spec_from_file_location("colour_features", RECIPE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Items[T]:
    def __init__(self, items: list[T]) -> None:
        self.items = items

    @property
    def count(self) -> int:
        return len(self.items)

    def item(self, i: int) -> T:
        return self.items[i]


@dataclass
class Colour:
    value: object = None


@dataclass
class Appearance:
    name: str
    colour: Colour = field(default_factory=Colour)
    in_design: list[Appearance] | None = None

    @property
    def appearanceProperties(self) -> SimpleNamespace:
        return SimpleNamespace(
            itemByName=lambda n: self.colour if n == "Color" else None
        )

    def deleteMe(self) -> bool:
        assert self.in_design is not None
        self.in_design.remove(self)
        return True


class DesignAppearances(Items[Appearance]):
    def itemByName(self, name: str) -> Appearance | None:
        return next((a for a in self.items if a.name == name), None)

    def addByCopy(self, base: Appearance, name: str) -> Appearance:
        assert base.name == "Paint - Enamel Glossy (Yellow)"
        made = Appearance(name, in_design=self.items)
        self.items.append(made)
        return made


class Library:
    def __init__(self, *names: str) -> None:
        self.names = names

    @property
    def appearances(self) -> SimpleNamespace:
        def by_name(name: str) -> Appearance:
            if name not in self.names:
                raise RuntimeError("not in this library")
            return Appearance(name)

        return SimpleNamespace(itemByName=by_name)


@dataclass
class Face:
    appearance: Appearance | None = None
    body: Body | None = None


@dataclass
class Body:
    faces: Items[Face]
    revisionId: str = "rev-1"
    nativeObject: None = None


def design(face_count: int = 4) -> tuple[SimpleNamespace, Body, DesignAppearances]:
    body = Body(Items([Face() for _ in range(face_count)]))
    for f in body.faces.items:
        f.body = body
    appearances = DesignAppearances([])
    other = Body(Items([Face()]))  # another component's body
    components = Items([SimpleNamespace(bRepBodies=Items([body, other]))])
    return (
        SimpleNamespace(appearances=appearances, allComponents=components),
        body,
        appearances,
    )


def run(d: SimpleNamespace, body: Body, args: dict[str, JSONValue]) -> object:
    def face(ref: dict[str, object]) -> Face:
        assert ref["body_revision"] == body.revisionId
        return body.faces.item(int(str(ref["face_index"])))

    adsk = SimpleNamespace(
        core=SimpleNamespace(
            ColorProperty=SimpleNamespace(cast=lambda c: c),
            Color=SimpleNamespace(create=lambda r, g, b, a: (r, g, b, a)),
        )
    )
    app = SimpleNamespace(
        materialLibraries=Items(
            [Library("Steel"), Library("Paint - Enamel Glossy (Yellow)")]
        )
    )
    ns: dict[str, object] = {
        "adsk": adsk,
        "app": app,
        "design": d,
        "kit": SimpleNamespace(face=face),
        "args": args,
    }
    exec(compile(recipe().CODE, "<colour_features>", "exec"), ns)
    return ns["result"]


def colour_args(faces: dict[str, list[int]]) -> dict[str, JSONValue]:
    rgb: dict[str, JSONValue] = {t: [10 * i, 20, 30] for i, t in enumerate(faces)}
    by_type: dict[str, JSONValue] = {t: list(v) for t, v in faces.items()}
    return {
        "occurrence_path": "",
        "body_revision": "rev-1",
        "prefix": APPEARANCE_PREFIX,
        "paint": "Paint - Enamel Glossy (Yellow)",
        "faces": by_type,
        "rgb": rgb,
    }


def test_faces_take_their_types_appearance_by_index() -> None:
    d, body, appearances = design()
    out = run(d, body, colour_args({"pocket": [0, 2], "hole": [3]}))
    names = [f.appearance.name if f.appearance else None for f in body.faces.items]
    assert names == [
        "Toolpath feature: pocket",
        None,
        "Toolpath feature: pocket",
        "Toolpath feature: hole",
    ]
    assert [a.colour.value for a in appearances.items] == [
        (0, 20, 30, 255),
        (10, 20, 30, 255),
    ]
    assert out == {
        "coloured": {"pocket": 2, "hole": 1},
        "uncoloured": 0,
        "deleted": [],
        "face_count": 4,
        "revision_before": "rev-1",
        "revision_after": "rev-1",
    }


def test_a_second_run_reuses_appearances_and_uncolours_what_it_no_longer_wants() -> (
    None
):
    d, body, appearances = design()
    steel = Appearance("Steel")
    body.faces.items[1].appearance = steel  # the user's own
    run(d, body, colour_args({"pocket": [0, 2], "hole": [3]}))
    out = run(d, body, colour_args({"pocket": [0]}))
    assert [f.appearance for f in body.faces.items[1:]] == [steel, None, None]
    assert [a.name for a in appearances.items] == ["Toolpath feature: pocket"]
    assert isinstance(out, dict)
    assert (out["uncoloured"], out["deleted"]) == (2, ["Toolpath feature: hole"])


def test_clearing_touches_only_the_kits_appearances() -> None:
    d, body, appearances = design()
    steel = Appearance("Steel", in_design=appearances.items)
    appearances.items.append(steel)
    run(d, body, colour_args({"pocket": [0, 2], "hole": [3]}))
    body.faces.items[1].appearance = steel
    out = run(d, body, {"clear": True, "prefix": APPEARANCE_PREFIX})
    assert [f.appearance for f in body.faces.items] == [None, steel, None, None]
    assert appearances.items == [steel]
    assert out == {
        "cleared": 3,
        "deleted": ["Toolpath feature: pocket", "Toolpath feature: hole"],
        "not_deleted": [],
    }
