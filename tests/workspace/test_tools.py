"""Native tool binding through the captured library snapshot."""

from __future__ import annotations

import hashlib
import json
from typing import cast

from host_fakes import LIB, LIBRARY_BYTES, SYNTHESIZED, plan_tool

from camkit.fusion.records import ToolLibrary
from camkit.workspace.tools import (
    FUSION_NORMALIZED_FIELDS,
    LibrarySnapshot,
    ToolBinding,
    ToolProblem,
    bind_tool,
)

SNAPSHOT = LibrarySnapshot.of(LIBRARY_BYTES, LIB)


def document(data: bytes = LIBRARY_BYTES) -> ToolLibrary:
    return ToolLibrary.decode(
        {
            "source": "document",
            "url": None,
            "json": data.decode(),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
    )


def edited(**changes: dict[str, object]) -> bytes:
    """The library with ``changes[entry_index][dotted.path] = value``."""
    lib = json.loads(LIBRARY_BYTES)
    for index, fields in changes.items():
        entry = lib["data"][int(index.removeprefix("e"))]
        for dotted, value in fields.items():
            node = entry
            *parents, leaf = dotted.split(".")
            for part in parents:
                node = node[part]
            node[leaf] = value
    return json.dumps(lib).encode()


def test_guid_binds_the_document_tool_with_its_entry_digest() -> None:
    doc = document()
    out = bind_tool(plan_tool(1), SNAPSHOT, doc, fusion_types=frozenset({"drill"}))
    assert isinstance(out, ToolBinding), out
    assert out.document_index == 1
    assert out.document_entry_sha256 == doc.entry_sha256(1)
    assert out.guid == "112b2bd8-b91c-5e06-ad8c-77af020ab65a"
    assert out.preset is None


def test_tip_diameter_drift_is_tolerated_but_a_real_geometry_change_blocks() -> None:
    assert "geometry.tip-diameter" in FUSION_NORMALIZED_FIELDS
    drifted = document(edited(e4={"geometry.tip-diameter": 6, "GRADE": "Mill Generic"}))
    mill = bind_tool(plan_tool(4), SNAPSHOT, drifted)
    assert isinstance(mill, ToolBinding), mill
    changed = document(edited(e1={"geometry.DC": 6.5}))
    out = bind_tool(plan_tool(1), SNAPSHOT, changed)
    assert isinstance(out, ToolProblem)
    assert out.code == "tool_changed"
    assert "geometry.DC" in cast(dict[str, object], out.evidence["delta"])


def test_missing_synthesized_and_foreign_library_block() -> None:
    lib = json.loads(LIBRARY_BYTES)
    del lib["data"][1]
    gone = bind_tool(plan_tool(1), SNAPSHOT, document(json.dumps(lib).encode()))
    assert isinstance(gone, ToolProblem) and gone.code == "missing_tool"
    synth = bind_tool(SYNTHESIZED, SNAPSHOT, document())
    assert isinstance(synth, ToolProblem) and synth.code == "missing_tool"
    none = bind_tool(plan_tool(1), None, document())
    assert isinstance(none, ToolProblem) and none.code == "library_changed"
    assert "metered" in none.next_query


def test_presets_resolve_in_order_and_unknown_presets_block() -> None:
    ok = bind_tool(plan_tool(1), SNAPSHOT, document(), presets=("Steel", "Aluminum"))
    assert isinstance(ok, ToolBinding) and ok.preset == "Aluminum"
    bad = bind_tool(plan_tool(1), SNAPSHOT, document(), presets=("Steel",))
    assert isinstance(bad, ToolProblem) and bad.code == "missing_tool"


def test_without_guid_a_unique_full_entry_match_is_required() -> None:
    out = bind_tool(plan_tool(2, guid=False), SNAPSHOT, document())
    assert isinstance(out, ToolBinding) and out.document_index == 2
    lib = json.loads(LIBRARY_BYTES)
    lib["data"].append(lib["data"][2])
    doubled = json.dumps(lib).encode()
    dup = bind_tool(
        plan_tool(2, guid=False), LibrarySnapshot.of(doubled, LIB), document(doubled)
    )
    assert isinstance(dup, ToolProblem) and dup.code == "tool_changed"


def test_an_incompatible_assembly_or_strategy_type_blocks() -> None:
    wrong_kind = bind_tool(
        plan_tool(4), SNAPSHOT, document(), fusion_types=frozenset({"drill"})
    )
    assert isinstance(wrong_kind, ToolProblem) and wrong_kind.code == "tool_changed"
    snapshot = LibrarySnapshot.of(edited(e1={"geometry.DC": 8}), LIB)
    wider = bind_tool(plan_tool(1), snapshot, document())
    assert isinstance(wider, ToolProblem) and wider.code == "tool_changed"
