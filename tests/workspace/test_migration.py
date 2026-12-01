"""Schema 6: mutation rows keyed by action id (schema 5 and before) keep their
identity as ``action:<id>`` and their action id as the mutable attribute; a
setup made by the retired drill/pocket path blocks the executor's apply."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from host_fakes import WS, ExecHost, make_preview, workspace_state

from camkit.workspace import state as state_module
from camkit.workspace.apply import apply_proposals
from camkit.workspace.state import MutationKey, WorkspaceState, schema_version


def test_action_keyed_rows_migrate_in_one_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as m:
        m.setattr(state_module, "MIGRATIONS", state_module.MIGRATIONS[:5])
        old = WorkspaceState.open(tmp_path)
        assert old.version() == 5
    with closing(sqlite3.connect(old.path)) as conn:
        for action, state in (("", "applied"), ("0da4ed2a-aaaa", "applied")):
            conn.execute(
                "INSERT INTO mutations (workspace_id, capture_target, plan_id, "
                "setup_idx, action_id, mutation_id, proposal_sha256, snapshot, state, "
                "native_ids, owner, created_at, updated_at) VALUES "
                "(?, '<root>/Body1', 'plan-1', 0, ?, ?, 'p', '{}', ?, '[7]', 'o', 0, 0)",
                (WS, action, f"m-{action or 'setup'}", state),
            )
        conn.execute(
            "INSERT INTO mutation_history (workspace_id, capture_target, plan_id, "
            "setup_idx, action_id, generation, mutation_id, state, native_ids, "
            "reason, released_at) VALUES (?, '<root>/Body1', 'plan-1', 0, "
            "'0da4ed2a-aaaa', 0, 'm-old', 'applied', '[5]', 'gone', 0)",
            (WS,),
        )
        conn.commit()
    new = WorkspaceState.open(tmp_path)
    assert new.version() == schema_version()
    rows = {r.key.pass_key: r for r in new.mutations(workspace_id=WS)}
    assert set(rows) == {"", "action:0da4ed2a-aaaa"}
    legacy = rows["action:0da4ed2a-aaaa"]
    assert legacy.action_id == "0da4ed2a-aaaa" and legacy.native_ids == (7,)
    assert rows[""].action_id == "" and rows[""].key.is_setup
    key = MutationKey(WS, "<root>/Body1", "plan-1", 0, "action:0da4ed2a-aaaa")
    [history] = new.mutation_history(key)
    assert history["action_id"] == "0da4ed2a-aaaa" and history["native_ids"] == [5]
    moved = new.set_mutation_action(
        key, mutation_id=legacy.mutation_id, action_id="46f397af"
    )
    assert moved.action_id == "46f397af" and moved.key == key


def test_a_setup_of_the_retired_path_blocks_apply(tmp_path: Path) -> None:
    state = workspace_state(tmp_path)
    host = ExecHost()
    pv = make_preview(host, state)
    key = pv.context.key()
    row, _ = state.claim_mutation(key, proposal_sha256="p", snapshot={}, owner="o")
    state.update_mutation(
        key, mutation_id=row.mutation_id, state="applied", native_ids=(99,)
    )
    res = apply_proposals(host, state, pv)
    assert res.setup.code == "legacy_setup"
    assert {o.status for o in res} == {"conflict"} and not host.ops
