"""Preview, apply, recovery and verify over plate A's real CAM export, through
the executor's handlers (``ExecHost``): every pass becomes a native operation,
reruns create nothing (also after the Engine re-mints action ids), refusals
stay isolated, and unfinished writes are resolved from markers, never
retried blindly."""

from __future__ import annotations

import json
import random
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest
from host_fakes import (
    ADAPTIVE,
    ADAPTIVE_WARNING,
    BLIND,
    FACING_ROUGH,
    FINISH_FACING,
    FIXTURES,
    FLOOR,
    SESSION,
    SIGNATURES,
    THROUGH,
    WALL,
    WS,
    ExecHost,
    _reading,
    library_with,
    make_preview,
    plan,
    report,
    workspace_state,
)
from toolpath.generated.models import PlanResponse

from camkit._json import JSONValue
from camkit.engine import _decode
from camkit.errors import FusionError
from camkit.fusion.records import OperationList, OwnedList
from camkit.geometry import Frame, Vec3
from camkit.workspace import passes as passes_module
from camkit.workspace import preview as preview_module
from camkit.workspace import reconcile
from camkit.workspace.apply import ApplyResult, apply_proposals
from camkit.workspace.checks import MachineLimitFinding
from camkit.workspace.passes import current_pass_key, signature, tag_regions
from camkit.workspace.preview import Preview
from camkit.workspace.state import WorkspaceState
from camkit.workspace.verify import generate_and_verify, verify


@pytest.fixture
def state(tmp_path: Path) -> WorkspaceState:
    return workspace_state(tmp_path)


def test_a_signature_with_many_feature_tags_fits_its_ownership_marker() -> None:
    tags = tuple(f"{i:x}" * 16 for i in range(1, 9))
    long = signature("wall", 1, "010ba99260ab5fbb", tags)
    # The add-in refuses a marker over 200 characters; the longest the kit
    # stamps is a note's: <plan id>/setup/<n>/<signature>#<k>#note.
    assert len(f"{'0' * 36}/setup/99/{long}#99#note") <= 200
    assert long == signature("wall", 1, "010ba99260ab5fbb", tags[::-1])
    assert long != signature("wall", 1, "010ba99260ab5fbb", (*tags[:-1], "f" * 16))
    assert signature("wall", 1, "t", ("a1", "44f9")) == "wall.1.t.44f9+a1"
    spelled = f"wall.1.010ba99260ab5fbb.{'+'.join(sorted(tags))}#2"
    assert current_pass_key(spelled) == f"{long}#2"
    for same in (f"{long}#2", "wall.1.t.44f9+a1#1", "action:abc"):
        assert current_pass_key(same) == same


def _statuses(host: ExecHost, state: WorkspaceState, **kw: object) -> list[str]:
    pv = make_preview(host, state, **kw)  # type: ignore[arg-type]
    return [p.status for p in pv.passes]


def test_preview_proposes_every_pass_with_its_spec_tool_and_order(
    state: WorkspaceState,
) -> None:
    host = ExecHost()
    pv = make_preview(host, state)
    assert [p.signature for p in pv.passes] == list(SIGNATURES)
    assert [p.status for p in pv.passes] == ["ready"] * 7
    assert [o.strategy for o in pv.ready] == [
        "face",
        "adaptive",
        "face",
        "flat",
        "contour2d",
        "drill",
        "drill",
    ]
    # Joined to the plan's actions by setup, order, tool and tags.
    assert pv.pass_(ADAPTIVE).action_id == "46f397af-1b48-4516-810f-9cfd4d0d9e54"
    assert pv.pass_("46f397af").signature == ADAPTIVE
    # The verified tool path: snapshot entry, GUID, document entry.
    tools = {(o.tool.snapshot_entry, o.tool.document_index) for o in pv.ready}
    assert tools == {(4, 4), (1, 1), (2, 2)}
    adaptive = pv.pass_(ADAPTIVE).operations[0]
    assert adaptive.tool.guid == "9a6853dc-022b-59c7-a831-9606b303068e"
    assert adaptive.parameter("tool_spindleSpeed").value == "15000.000000 rpm"
    assert adaptive.parameter("tool_spindleSpeed").origin == "export"
    assert {p.origin for p in adaptive.parameters} == {"export"}
    assert "machiningBoundarySel" in adaptive.selection
    # Plan order: finishing passes follow the passes on the same features.
    assert pv.pass_(FINISH_FACING).dependencies == (FACING_ROUGH,)
    assert pv.pass_(FLOOR).dependencies == (ADAPTIVE,)
    assert pv.pass_(WALL).dependencies == (ADAPTIVE, FLOOR)
    assert pv.pass_(THROUGH).dependencies == ()
    assert "nothing is ready" not in pv.summary()
    # The setup is the export's WCS and initial stock (part mm).
    assert pv.setup.stock_lower.as_tuple() == (-25.0, -20.0, -10.0)
    assert host.count("kit_exec_prepare") == host.count("kit_exec_operation") == 0


def test_apply_builds_every_pass_and_a_rerun_creates_nothing(
    state: WorkspaceState,
) -> None:
    host = ExecHost()
    res = apply_proposals(host, state, make_preview(host, state))
    assert res.setup.status == "applied"
    assert [o.status for o in res] == ["applied"] * 7
    assert len(host.ops) == 7 and len(host.setups) == 1
    assert host.drawings == {o.name for o in host.ops.values()}
    wall = res[WALL]
    assert any("numberOfFinishingStepovers is disabled" in n for n in wall.notes)
    for op in host.ops.values():
        assert op.attributes["workspace_id"] == WS
        assert op.attributes["logical_id"].startswith(
            "71dc3d2f-621b-50fd-8741-8ab28bdcb75a/setup/0/"
        )
        assert op.preset is None
    rows = state.mutations(workspace_id=WS)
    assert {r.action_id for r in rows if r.key.pass_key} == {
        a.action_id for a in plan().actions
    }
    again = apply_proposals(host, state, make_preview(host, state))
    assert again.setup.status == "already_applied"
    assert [o.status for o in again] == ["already_applied"] * 7
    assert len(host.ops) == 7
    assert host.count("kit_exec_operation") == 7
    assert host.count("kit_exec_prepare") == 1


def test_reminted_action_ids_rerun_without_duplicates(state: WorkspaceState) -> None:
    host = ExecHost()
    apply_proposals(host, state, make_preview(host, state))
    reminted = plan(remint=True)
    pv = make_preview(host, state, the_plan=reminted)
    assert [p.signature for p in pv.passes] == list(SIGNATURES)
    res = apply_proposals(host, state, pv)
    assert [o.status for o in res] == ["already_applied"] * 7
    assert all("re-minted" in o.notes[0] for o in res)
    assert len(host.ops) == 7 and host.count("kit_exec_operation") == 7
    rows = [r for r in state.mutations(workspace_id=WS) if r.key.pass_key]
    assert {r.action_id for r in rows} == {a.action_id for a in reminted.actions}
    # The logical identity did not move.
    assert {r.key.pass_key.split("#")[0] for r in rows} == set(SIGNATURES)


def test_one_refusal_leaves_the_others_and_a_rerun_fills_it(
    state: WorkspaceState,
) -> None:
    host = ExecHost()
    pv = make_preview(host, state)
    blind = pv.pass_(BLIND).operations[0].name
    host.refusals[blind] = "parameter_refused"
    res = apply_proposals(host, state, pv)
    assert res[BLIND].status == "failed" and res[BLIND].code == "parameter_refused"
    assert "nothing of it was left" in res[BLIND].message
    assert sum(o.status == "applied" for o in res) == 6
    assert len(host.ops) == 6
    del host.refusals[blind]
    again = apply_proposals(host, state, make_preview(host, state))
    assert again[BLIND].status == "applied"
    assert sum(o.status == "already_applied" for o in again) == 6
    assert len(host.ops) == 7


def test_a_pass_applied_under_its_digest_key_supersedes_its_failed_long_key(
    state: WorkspaceState, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live finding (Lego No Islands): a pass refused under a key spelling out
    every tag, then applied under the digest key, left the failed record
    listed as an unfinished kit edit."""
    host = ExecHost()
    monkeypatch.setattr(passes_module, "MAX_TAGS_TEXT", 1000)
    pv = make_preview(host, state)
    through = pv.pass_(THROUGH).operations[0]
    host.refusals[through.name] = "invalid_input"
    assert apply_proposals(host, state, pv)[THROUGH].status == "failed"
    monkeypatch.setattr(passes_module, "MAX_TAGS_TEXT", 20)
    del host.refusals[through.name]
    pv = make_preview(host, state)
    [now] = [p for p in pv.passes if p.signature.startswith("drill.1.")]
    assert "2tags-" in now.signature
    res = apply_proposals(host, state, pv)
    assert res[now.signature].status == "applied"
    assert [r.state for r in state.mutations(workspace_id=WS)].count("failed") == 0
    [old] = [
        r for r in state.mutations(workspace_id=WS) if r.key.pass_key == f"{THROUGH}#1"
    ]
    assert old.state == "released"
    assert any("superseded" in n for n in res[now.signature].notes)


def test_a_refused_rough_blocks_its_finishing_passes(state: WorkspaceState) -> None:
    host = ExecHost()
    host.refusals["adaptive"] = "strategy_not_entitled"
    res = apply_proposals(host, state, make_preview(host, state))
    assert res[ADAPTIVE].status == "failed"
    assert res[FLOOR].code == res[WALL].code == "dependency_blocked"
    assert {res[s].status for s in (FACING_ROUGH, FINISH_FACING, THROUGH, BLIND)} == {
        "applied"
    }
    assert {o.strategy for o in host.ops.values()} == {"face", "drill"}


def test_machine_limit_blocks_and_a_finish_waits_for_its_rough(
    state: WorkspaceState,
) -> None:
    host = ExecHost()
    pv = make_preview(host, state, max_rpm=8000)
    blocked = [p for p in pv.passes if p.code == "machine_limit"]
    assert [p.signature for p in blocked] == list(SIGNATURES[:5])
    assert all(isinstance(f, MachineLimitFinding) for f in pv.findings)
    assert len(pv.findings) == 5 and pv.findings.status == "blocked"
    assert [o.signature for o in pv.ready] == [THROUGH, BLIND]
    # The would-be operation stays visible on the blocked pass.
    assert pv.pass_(ADAPTIVE).operations[0].strategy == "adaptive"
    # A finishing pass brought under the cap still waits for its rough.
    edited = pv.edit(FLOOR, tool_spindleSpeed="8000 rpm")
    floor = edited.pass_(FLOOR)
    assert floor.code == "dependency_blocked" and ADAPTIVE in floor.next_query
    assert floor.operations[0].parameter("tool_spindleSpeed").origin == "override"
    assert floor.operations[0].divergence


def test_untested_kinds_are_built_only_when_allowed(
    state: WorkspaceState, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        preview_module,
        "TESTED_KINDS",
        frozenset({"facing", "adaptive", "floor", "wall"}),
    )
    host = ExecHost()
    pv = make_preview(host, state)
    assert [p.signature for p in pv.untested] == [THROUGH, BLIND]
    assert {p.code for p in pv.untested} == {"untested_strategy"}
    assert len(pv.ready) == 7 and "allow_untested=['drill']" in pv.summary()
    res = apply_proposals(host, state, pv)
    assert res[THROUGH].code == res[BLIND].code == "untested_strategy"
    assert len(host.ops) == 5
    allowed = apply_proposals(host, state, pv, allow_untested=["drill"])
    assert allowed[THROUGH].status == allowed[BLIND].status == "applied"
    assert len(host.ops) == 7


def _timeout(args: dict[str, JSONValue]) -> None:
    raise FusionError("host_timeout", "no answer in time")


def test_a_timeout_after_landing_is_confirmed_by_its_markers(
    state: WorkspaceState,
) -> None:
    host = ExecHost()
    host.on("kit_exec_operation:stamped", _timeout)
    res = apply_proposals(host, state, make_preview(host, state))
    first = res[FACING_ROUGH]
    assert first.status == "indeterminate" and first.code == "host_timeout"
    # Its finishing pass waits; the other passes go on.
    assert res[FINISH_FACING].code == "dependency_blocked"
    assert sum(o.status == "applied" for o in res) == 5
    again = apply_proposals(host, state, make_preview(host, state))
    assert again[FACING_ROUGH].status == "applied"
    assert again[FACING_ROUGH].code == "confirmed"
    assert again[FINISH_FACING].status == "applied"
    assert len(host.ops) == 7 and host.count("kit_exec_operation") == 7


def test_a_crash_before_stamping_surfaces_candidates_for_adoption(
    state: WorkspaceState,
) -> None:
    host = ExecHost()
    host.on("kit_exec_operation:created", _timeout)
    res = apply_proposals(host, state, make_preview(host, state))
    assert res[FACING_ROUGH].status == "indeterminate"
    orphan = host.op_named("1 FacingRough")
    assert orphan.attributes == {}
    again = apply_proposals(host, state, make_preview(host, state))
    out = again[FACING_ROUGH]
    assert out.status == "indeterminate" and out.code == "candidates"
    assert [c.operation_id for c in out.candidates] == [orphan.operation_id]
    assert "strategy" in out.candidates[0].matches
    assert again[FINISH_FACING].code == "dependency_blocked"
    assert len(host.ops) == 6  # never retried blindly
    key = res.context.key(out.pass_key)
    row = state.mutation(key)
    assert row is not None
    reconcile.adoptable(
        host,
        row,
        orphan.operation_id,
        kind="operation",
        workspace_id=WS,
        document=res.context.document,
    )
    reconcile.adopt(state, row, orphan.operation_id)
    third = apply_proposals(host, state, make_preview(host, state))
    assert third[FACING_ROUGH].status == "applied"
    assert third[FACING_ROUGH].code == "adopted"
    assert orphan.attributes["mutation_id"] == row.mutation_id
    assert len(host.ops) == 7


def test_a_manual_edit_is_kept_and_an_authorized_edit_writes_only_its_value(
    state: WorkspaceState,
) -> None:
    host = ExecHost()
    apply_proposals(host, state, make_preview(host, state))
    op = host.op_named("2 AdaptiveRough")
    op.params["tolerance"] = {"expression": "0.05 mm", "is_editable": True}
    op.params["tool_feedCutting"] = {"expression": "1000 mm/min", "is_editable": True}
    pv = make_preview(host, state)
    seen = pv.pass_(ADAPTIVE).operations[0].observed_delta
    assert set(seen) == {"parameters.tolerance", "parameters.tool_feedCutting"}
    res = apply_proposals(host, state, pv)
    assert res[ADAPTIVE].status == "conflict" and res[ADAPTIVE].code == "manual_edit"
    assert op.params["tool_feedCutting"]["expression"] == "1000 mm/min"
    edited = pv.edit(ADAPTIVE, tool_feedCutting="3000 mm/min")
    done = apply_proposals(host, state, edited)
    assert done[ADAPTIVE].status == "applied"
    assert done[ADAPTIVE].code == "authorized_edit"
    assert op.params["tool_feedCutting"]["expression"] == "3000 mm/min"
    assert op.params["tolerance"]["expression"] == "0.05 mm"
    assert done[ADAPTIVE].delta["preserved_manual_edits"] == ["parameters.tolerance"]
    rerun = apply_proposals(host, state, edited)
    assert rerun[ADAPTIVE].status == "already_applied"
    plain = apply_proposals(host, state, make_preview(host, state))
    assert plain[ADAPTIVE].code == "manual_edit"
    assert set(plain[ADAPTIVE].delta) == {"parameters.tolerance"}


def test_library_drift_fusion_rewrites_is_tolerated(state: WorkspaceState) -> None:
    drifted = library_with(4, "geometry.tip-diameter", 0)
    host = ExecHost(library=drifted)
    pv = make_preview(host, state)
    assert [p.status for p in pv.passes] == ["ready"] * 7
    res = apply_proposals(host, state, pv)
    assert [o.status for o in res] == ["applied"] * 7


def test_a_changed_tool_blocks_only_its_passes(state: WorkspaceState) -> None:
    host = ExecHost(library=library_with(4, "geometry.DC", 8.0))
    pv = make_preview(host, state)
    assert {p.code for p in pv.passes if p.tool_key == "f16fc51603b85bc2"} == {
        "tool_changed"
    }
    assert [o.signature for o in pv.ready] == [THROUGH, BLIND]


def test_a_stale_document_blocks_everything(state: WorkspaceState) -> None:
    host = ExecHost()
    pv = make_preview(host, state)
    host.switch_document()
    res = apply_proposals(host, state, pv)
    assert res.setup.code == "stale_document"
    assert {o.code for o in res} == {"stale_document"}
    assert host.count("kit_exec_prepare") == 0 and not host.ops


def test_generate_and_verify_reports_paths_warnings_and_posting(
    state: WorkspaceState,
) -> None:
    host = ExecHost()
    res = apply_proposals(host, state, make_preview(host, state))
    report = generate_and_verify(host, state, res, poll_s=0)
    assert report.ok and [r.state for r in report] == ["valid"] * 7
    [warned] = report.warnings
    assert warned.pass_key.startswith(ADAPTIVE) and warned.warning == ADAPTIVE_WARNING
    assert "warning: Top height is below the stock" in report.summary()
    assert any(
        "setup has no machine selected, not ready to post" in n for n in report.notes
    )
    assert host.count("cam_generate") == 7
    checked = verify(host, state, WS)
    assert checked.checks.tally() == {"valid": 7, "warnings": 1}
    assert not checked.edited and not checked.copies


def test_a_deleted_operation_is_reported_then_released_and_rebuilt(
    state: WorkspaceState,
) -> None:
    host = ExecHost()
    res = apply_proposals(host, state, make_preview(host, state))
    gone = host.op_named("6 Finish")
    del host.ops[gone.operation_id]
    assert [c.state for c in verify(host, state, WS).missing] == ["missing"]
    again = apply_proposals(host, state, make_preview(host, state))
    assert again[THROUGH].code == "owned_operation_missing"
    released = reconcile.release_missing(
        host, state, workspace_id=WS, document=res.context.document
    )
    assert len(released) == 1
    third = apply_proposals(host, state, make_preview(host, state))
    assert third[THROUGH].status == "applied" and len(host.ops) == 7


def test_a_different_plan_needs_an_additional_setup(state: WorkspaceState) -> None:
    host = ExecHost()
    apply_proposals(host, state, make_preview(host, state))
    other = plan(remint=True, plan_id="9b1d6c1e-0000-4000-8000-000000000002")
    pv = make_preview(host, state, the_plan=other)
    refused = apply_proposals(host, state, pv)
    assert refused.setup.code == "different_plan"
    assert {o.status for o in refused} == {"conflict"} and len(host.ops) == 7
    added = apply_proposals(host, state, pv, on_existing="additional_setup")
    assert added.setup.status == "applied" and len(host.setups) == 2
    assert [o.status for o in added] == ["applied"] * 7 and len(host.ops) == 14


def test_tool_json_rewritten_on_save_and_reopen_is_no_edit(
    state: WorkspaceState,
) -> None:
    """Live finding: after save and reopen Fusion rewrote the end mill's JSON
    (``tip-diameter``); the rerun reported its operations as edited."""
    host = ExecHost()
    apply_proposals(host, state, make_preview(host, state))
    host.library = library_with(4, "geometry.tip-diameter", 0)
    drifted = host.document_tools().entry_sha256(4)
    for op in host.ops.values():
        if op.tool_index == 4:
            op.tool_sha = drifted
    res = apply_proposals(host, state, make_preview(host, state))
    assert [o.status for o in res] == ["already_applied"] * 7
    assert not verify(host, state, WS).edited


def test_a_kept_hand_edited_rough_does_not_block_its_finishes(
    state: WorkspaceState,
) -> None:
    """Live finding: a rough kept as a manual edit blocked its finishing
    passes, although the rough exists."""
    host = ExecHost()
    host.refusals["flat"] = "parameter_refused"
    apply_proposals(host, state, make_preview(host, state))
    assert {o.strategy for o in host.ops.values()} == {"face", "adaptive", "drill"}
    del host.refusals["flat"]
    host.op_named("2 AdaptiveRough").params["tolerance"] = {"expression": "0.05 mm"}
    res = apply_proposals(host, state, make_preview(host, state))
    assert res[ADAPTIVE].code == "manual_edit"
    assert res[FLOOR].status == res[WALL].status == "applied"
    assert len(host.ops) == 7


# --------------------------------------------------------------------------
# Review regressions (workspace layer)


def test_an_untested_rough_blocked_at_apply_blocks_its_finishing_passes(
    state: WorkspaceState, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A finish requested with its rough must not be built when apply blocks
    the rough (untested kind not allowed): the finish has no rough to follow."""
    monkeypatch.setattr(
        preview_module, "TESTED_KINDS", frozenset({"facing", "floor", "wall", "drill"})
    )
    host = ExecHost()
    pv = make_preview(host, state)
    assert pv.pass_(ADAPTIVE).status == "untested"
    assert pv.pass_(FLOOR).dependencies == (ADAPTIVE,)
    res = apply_proposals(host, state, pv)
    assert res[ADAPTIVE].code == "untested_strategy"
    assert res[FLOOR].code == res[WALL].code == "dependency_blocked"
    assert {o.strategy for o in host.ops.values()} == {"face", "drill"}
    # Once the rough exists, its finishes apply.
    allowed = apply_proposals(host, state, pv, allow_untested=["adaptive"])
    assert allowed[ADAPTIVE].status == allowed[FLOOR].status == "applied"
    assert allowed[WALL].status == "applied" and len(host.ops) == 7


def test_a_second_apply_of_the_same_preview_during_the_first_writes_nothing(
    state: WorkspaceState,
) -> None:
    """Two processes apply one preview: the second starts while the first is
    inside its first operation call. It must not take over the first's
    in-flight ``pending`` record (that duplicated the edit, lost the first's
    ownership and raised ``mutation_conflict`` in the first)."""
    host = ExecHost()
    pv = make_preview(host, state)
    second: list[object] = []

    def concurrent(args: dict[str, JSONValue]) -> None:
        other = WorkspaceState(state.path)  # another process's handle
        second.append(apply_proposals(host, other, pv, owner="B", lock_timeout_s=0.1))

    host.on("kit_exec_operation", concurrent)
    first = apply_proposals(host, state, pv, owner="A")
    assert [o.status for o in first] == ["applied"] * 7
    [blocked] = second
    assert isinstance(blocked, ApplyResult)
    assert {o.code for o in blocked} == {"workspace_locked"}
    assert blocked.setup.code == "workspace_locked"
    assert len(host.ops) == 7 and host.count("kit_exec_prepare") == 1
    rows = [r for r in state.mutations(workspace_id=WS) if r.key.pass_key]
    assert {r.state for r in rows} == {"applied"}
    stamped = {op.attributes["mutation_id"] for op in host.ops.values()}
    assert stamped == {r.mutation_id for r in rows}
    rerun = apply_proposals(host, WorkspaceState(state.path), pv, owner="B")
    assert [o.status for o in rerun] == ["already_applied"] * 7


class _Serialized:
    """``ExecHost`` behind one lock (Fusion's main thread), with a seeded
    random delay before each call so two appliers interleave."""

    def __init__(self, inner: ExecHost, rng: random.Random) -> None:
        self.inner = inner
        self.rng = rng
        self.lock = threading.Lock()

    def __getattr__(self, name: str) -> object:
        target = getattr(self.inner, name)
        if not callable(target):
            return target

        def call(*args: object, **kwargs: object) -> object:
            time.sleep(self.rng.random() * 0.004)
            with self.lock:
                return target(*args, **kwargs)

        return call


@pytest.mark.parametrize("seed", range(4))
def test_concurrent_applies_create_each_operation_once(
    state: WorkspaceState, seed: int
) -> None:
    inner = ExecHost()
    pv = make_preview(inner, state)
    host = _Serialized(inner, random.Random(seed))
    results: dict[str, ApplyResult] = {}
    errors: list[BaseException] = []

    def run(owner: str) -> None:
        try:
            results[owner] = apply_proposals(
                host,  # type: ignore[arg-type]
                WorkspaceState(state.path),
                pv,
                owner=owner,
            )
        except BaseException as e:  # surfaced below
            errors.append(e)

    threads = [threading.Thread(target=run, args=(o,)) for o in ("A", "B")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors
    assert len(inner.ops) == 7 and len(inner.setups) == 1
    statuses = sorted(tuple(sorted({o.status for o in r})) for r in results.values())
    assert statuses == [("already_applied",), ("applied",)]
    rows = [r for r in state.mutations(workspace_id=WS) if r.key.pass_key]
    assert {r.state for r in rows} == {"applied"}
    stamped = {op.attributes["mutation_id"] for op in inner.ops.values()}
    assert stamped == {r.mutation_id for r in rows}


def _strategy_changed(host: ExecHost) -> Callable[[dict[str, JSONValue]], None]:
    def tamper(args: dict[str, JSONValue]) -> None:
        spec = args["spec"]
        assert isinstance(spec, dict)
        op = next(o for o in host.ops.values() if o.name == spec["name"])
        op.strategy = "pocket2d"

    return tamper


def test_a_kept_mismatched_operation_is_released_once_deleted(
    state: WorkspaceState,
) -> None:
    """``kept_after_mismatch`` says: delete it in Fusion, then
    ``job.release_missing()``. That must release the record."""
    host = ExecHost()
    host.on("kit_exec_operation:stamped", _strategy_changed(host))
    res = apply_proposals(host, state, make_preview(host, state))
    first = res[FACING_ROUGH]
    assert first.code == "readback_mismatch" and first.native_id is not None
    again = apply_proposals(host, state, make_preview(host, state))
    assert again[FACING_ROUGH].code == "kept_after_mismatch"
    assert "release_missing" in again[FACING_ROUGH].message
    still = reconcile.release_missing(
        host, state, workspace_id=WS, document=res.context.document
    )
    assert still == ()  # not deleted yet: nothing released
    del host.ops[int(first.native_id)]
    released = reconcile.release_missing(
        host, state, workspace_id=WS, document=res.context.document
    )
    assert released == (res.context.key(first.pass_key),)
    third = apply_proposals(host, state, make_preview(host, state))
    assert third[FACING_ROUGH].status == third[FINISH_FACING].status == "applied"
    assert len(host.ops) == 7


class _TwoDocuments(ExecHost):
    """Native ids are per document: a read by id in another active document
    finds none of this document's objects (as Fusion does)."""

    def operations(
        self,
        operation_ids: Sequence[int],
        parameter_names: Sequence[str] = (),
        *,
        all_parameters: bool = False,
    ) -> OperationList:
        if self.session != SESSION:
            rows: list[object] = [
                {"found": False, "operation_id": int(i)} for i in operation_ids
            ]
            return OperationList.decode({"operations": rows})
        return super().operations(
            operation_ids, parameter_names, all_parameters=all_parameters
        )


def test_release_missing_after_a_tab_switch_releases_nothing(
    state: WorkspaceState,
) -> None:
    host = _TwoDocuments()
    res = apply_proposals(host, state, make_preview(host, state))
    host.switch_document()  # right after the caller's document check
    released = reconcile.release_missing(
        host, state, workspace_id=WS, document=res.context.document
    )
    assert released == ()
    assert {r.state for r in state.mutations(workspace_id=WS)} == {"applied"}


def test_a_recorded_operation_read_in_another_document_is_not_restarted(
    state: WorkspaceState,
) -> None:
    """An adopted (pending, recorded id) edit resolved while the user switches
    tabs between the document check and the read: never ``not_executed``."""
    host = _TwoDocuments()
    host.on("kit_exec_operation:created", _timeout)
    res = apply_proposals(host, state, make_preview(host, state))
    orphan = host.op_named("1 FacingRough")
    key = res.context.key(res[FACING_ROUGH].pass_key)
    row = state.mutation(key)
    assert row is not None
    row = reconcile.adopt(state, row, orphan.operation_id)
    real_find_owned = host.find_owned

    def switch_then_list() -> OwnedList:
        owned = real_find_owned()
        host.switch_document()
        return owned

    host.find_owned = switch_then_list  # type: ignore[method-assign]
    out = reconcile.resolve(
        host,
        row,
        kind="operation",
        expected_name=orphan.name,
        setup_name=res.context.setup.name,
        workspace_id=WS,
        document=res.context.document,
    )
    assert out.kind != "not_executed"


def test_the_spindle_cap_holds_for_a_pass_the_plan_join_missed(
    state: WorkspaceState,
) -> None:
    raw = json.loads((FIXTURES / "cam_export" / "plate_a_top_plan.json").read_text())
    raw["setups"][0]["actions"] = raw["setups"][0]["actions"][:-1]
    unjoined = _decode.plan(PlanResponse.from_dict(raw), report=report())
    host = ExecHost()
    pv = make_preview(host, state, the_plan=unjoined, max_rpm=1000)
    blind = pv.pass_(BLIND)
    assert blind.action_id is None and blind.join_problem
    assert blind.status == "blocked" and blind.code == "machine_limit"
    assert not pv.ready


def test_a_setup_kept_after_a_wcs_mismatch_names_its_recovery(
    state: WorkspaceState,
) -> None:
    host = ExecHost()

    def shifted(args: dict[str, JSONValue]) -> None:
        origin = args["origin_mm"]
        assert isinstance(origin, list) and isinstance(origin[0], float | int)
        args["origin_mm"] = [float(origin[0]) + 1.0, *origin[1:]]

    host.on("kit_exec_prepare", shifted)
    res = apply_proposals(host, state, make_preview(host, state))
    assert res.setup.code == "readback_mismatch" and res.setup.native_id is not None
    again = apply_proposals(host, state, make_preview(host, state))
    assert again.setup.code == "kept_after_mismatch"
    assert "release_missing" in again.setup.message
    del host.setups[int(res.setup.native_id)]
    released = reconcile.release_missing(
        host, state, workspace_id=WS, document=res.context.document
    )
    assert released == (res.context.key(),)
    third = apply_proposals(host, state, make_preview(host, state))
    assert third.setup.status == "applied" and len(host.setups) == 1
    assert [o.status for o in third] == ["applied"] * 7


def test_regions_of_another_preparation_prove_no_independence(
    state: WorkspaceState,
) -> None:
    host = ExecHost()
    verified = plan()
    other = plan(preparation_id="another-preparation")
    assert verified.region_space_verified and not other.region_space_verified
    tags = make_preview(host, state).pass_(THROUGH).tags
    assert tag_regions(verified, tags)
    assert tag_regions(other, tags) is None
    pv = make_preview(host, state, the_plan=other)
    assert any(n.startswith("regions unverified") for n in pv.notes)
    # The through drill shares no tag with the earlier passes; without verified
    # regions its independence from them is no longer proven.
    assert pv.pass_(THROUGH).code == "independence_unproven"
    assert make_preview(host, state).pass_(THROUGH).status == "ready"


def _orphan_setup(state: WorkspaceState, host: ExecHost) -> tuple[ApplyResult, int]:
    """A crash after the setup was created, before it was stamped; the next
    apply lists it as a candidate and it is adopted by id."""
    host.on("kit_exec_prepare:created", _timeout)
    res = apply_proposals(host, state, make_preview(host, state))
    assert res.setup.status == "indeterminate" and res.setup.code == "host_timeout"
    [orphan] = host.setups.values()
    assert orphan.attributes == {}
    again = apply_proposals(host, state, make_preview(host, state))
    assert again.setup.code == "candidates"
    assert [c.operation_id for c in again.setup.candidates] == [orphan.setup_id]
    row = state.mutation(res.context.key())
    assert row is not None
    reconcile.adoptable(
        host,
        row,
        orphan.setup_id,
        kind="setup",
        workspace_id=WS,
        document=res.context.document,
    )
    reconcile.adopt(state, row, orphan.setup_id)
    return res, orphan.setup_id


def test_an_adopted_setup_is_verified_stamped_and_completed(
    state: WorkspaceState,
) -> None:
    # Review 2026-11-30: an adopted setup stayed "indeterminate (resume)" on
    # every apply, and releasing it then failed with name_clash.
    host = ExecHost()
    host.helper = False
    res, sid = _orphan_setup(state, host)
    third = apply_proposals(host, state, make_preview(host, state))
    assert third.setup.status == "applied" and third.setup.code == "adopted"
    assert third.setup.native_id == sid and len(host.setups) == 1
    row = state.mutation(res.context.key())
    assert row is not None and row.state == "applied"
    assert host.setups[sid].attributes["mutation_id"] == row.mutation_id
    assert host.helper and host.count("kit_setup_read") >= 1
    assert [o.status for o in third] == ["applied"] * 7
    rerun = apply_proposals(host, state, make_preview(host, state))
    assert rerun.setup.code == "already_applied"
    assert {o.status for o in rerun} == {"already_applied"}


def test_an_adopted_setup_that_differs_stays_unresolved_with_its_recovery(
    state: WorkspaceState,
) -> None:
    host = ExecHost()
    res, sid = _orphan_setup(state, host)
    moved = host.setups[sid]
    moved.wcs = Frame(
        moved.wcs.origin + Vec3(2.0, 0.0, 0.0), moved.wcs.x_axis, moved.wcs.z_axis
    )
    third = apply_proposals(host, state, make_preview(host, state))
    assert third.setup.status == "indeterminate"
    assert third.setup.code == "adopted_differs"
    assert "wcs.origin_mm" in third.setup.delta
    assert "release=True" in third.setup.message
    assert host.setups[sid].attributes == {} and not host.ops
    assert {o.code for o in third} == {"setup_indeterminate"}
    # The documented recovery: rename it in Fusion, release, apply again.
    moved.name = "my setup"
    row = state.mutation(res.context.key())
    assert row is not None and row.state == "indeterminate"
    reconcile.release(state, row)
    fourth = apply_proposals(host, state, make_preview(host, state))
    assert fourth.setup.status == "applied" and fourth.setup.code == "created"
    assert len(host.setups) == 2 and [o.status for o in fourth] == ["applied"] * 7


def _edited(host: ExecHost, state: WorkspaceState) -> Preview:
    return make_preview(host, state).edit(ADAPTIVE, tool_feedCutting="3000 mm/min")


def test_an_edit_that_reads_back_differently_keeps_the_operation_applied(
    state: WorkspaceState,
) -> None:
    # Review 2026-11-30: the record kept the old values, so the next run called
    # the kit's own write a manual edit.
    host = ExecHost()
    apply_proposals(host, state, make_preview(host, state))
    op = host.op_named("2 AdaptiveRough")

    def rounded(args: dict[str, JSONValue]) -> None:
        args["parameters"] = {"tool_feedCutting": "2999 mm/min"}

    host.on("cam_edit_operation", rounded)
    res = apply_proposals(host, state, _edited(host, state))
    out = res[ADAPTIVE]
    assert out.status == "failed" and out.code == "readback_mismatch"
    assert "delete it" not in out.message and "release_missing" not in out.message
    row = state.mutation(res.context.key(out.pass_key))
    assert row is not None and row.state == "applied"
    assert isinstance(row.verified, dict)
    assert row.verified["last_edit"] == {
        "code": "readback_mismatch",
        "message": "the written parameters read back differently",
        "expected": {"tool_feedCutting": "3000 mm/min"},
        "observed": {"tool_feedCutting": "2999 mm/min"},
    }
    [check] = [c for c in verify(host, state, WS) if c.pass_key == out.pass_key]
    assert not check.edited and check.last_edit is not None
    assert "last kit edit readback_mismatch" in check.line()
    # Not a manual edit: the plain plan writes its own value back.
    plain = apply_proposals(host, state, make_preview(host, state))
    assert plain[ADAPTIVE].status == "applied" and plain[ADAPTIVE].code == "updated"
    assert op.params["tool_feedCutting"]["expression"] != "2999 mm/min"
    assert all(c.last_edit is None for c in verify(host, state, WS))
    again = apply_proposals(host, state, make_preview(host, state))
    assert again[ADAPTIVE].status == "already_applied"


def test_a_refused_edit_never_asks_to_delete_a_good_operation(
    state: WorkspaceState,
) -> None:
    host = ExecHost()
    apply_proposals(host, state, make_preview(host, state))

    def refused(args: dict[str, JSONValue]) -> None:
        raise FusionError("invalid_input", "Parameter tool_feedCutting is read-only")

    host.on("cam_edit_operation", refused)
    res = apply_proposals(host, state, _edited(host, state))
    out = res[ADAPTIVE]
    assert out.status == "failed" and out.code == "invalid_input"
    assert "delete it" not in out.message and "stays applied" in out.message
    row = state.mutation(res.context.key(out.pass_key))
    assert row is not None and row.state == "applied"
    [check] = [c for c in verify(host, state, WS) if c.pass_key == out.pass_key]
    assert check.last_edit is not None and check.last_edit["code"] == "invalid_input"
    assert check.state != "missing" and not check.edited
    # The next apply tries the edit again; it is no "kept_after_mismatch".
    again = apply_proposals(host, state, _edited(host, state))
    assert again[ADAPTIVE].status == "applied" and again[ADAPTIVE].code == "updated"
    assert host.op_named("2 AdaptiveRough").params["tool_feedCutting"][
        "expression"
    ] == ("3000 mm/min")


def test_an_edit_that_landed_before_a_timeout_is_not_a_manual_edit(
    state: WorkspaceState,
) -> None:
    host = ExecHost()
    apply_proposals(host, state, make_preview(host, state))
    op = host.op_named("2 AdaptiveRough")

    def landed_then_timeout(args: dict[str, JSONValue]) -> None:
        op.params["tool_feedCutting"] = _reading("3000 mm/min")
        raise FusionError("host_timeout", "no answer in time")

    host.on("cam_edit_operation", landed_then_timeout)
    res = apply_proposals(host, state, _edited(host, state))
    assert res[ADAPTIVE].status == "indeterminate"
    assert not verify(host, state, WS).edited
    pv = _edited(host, state)
    assert not pv.pass_(ADAPTIVE).operations[0].observed_delta
    again = apply_proposals(host, state, pv)
    assert again[ADAPTIVE].status == "applied" and again[ADAPTIVE].code == "updated"
