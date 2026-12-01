"""Resolve kit edits whose outcome is uncertain (a timeout or crash mid-write).

Run pinned to the document, inside its job workspace:

    camkit run --document HANDLE recover_uncertain_write.py
    camkit run --document HANDLE recover_uncertain_write.py --adopt MUTATION_ID ID
    camkit run --document HANDLE recover_uncertain_write.py --release MUTATION_ID
    camkit run --document HANDLE recover_uncertain_write.py --release-missing

Local only: no Engine call. Without flags it only reads: each pending or
indeterminate edit is resolved against the document's ownership markers, the
recorded native id and the expected name, and its candidates are listed. It
never retries a write. ``--adopt`` records a candidate as that edit's object
(the next apply_setup.py run stamps, finishes and verifies it; a wrong id is
refused there by name). ``--release`` gives the edit up: candidates stay in the
document as the user's content and the next apply creates a new object.
``--release-missing`` releases applied kit setups and operations that are
verifiably gone (Fusion closed without saving, or an older version was
reopened) so the next apply recreates each once; objects still present are
left alone and nothing is deleted. Act only after the user confirms.
"""

from __future__ import annotations

import argparse
import sys

from camkit import Workspace
from camkit.errors import CamKitError, InvalidInput
from camkit.workspace.reconcile import NodeKind, adopt, release, resolve
from camkit.workspace.state import MutationRow

NEXT = {
    "resume": "the object exists: the next apply_setup.py run finishes and "
    "verifies it without creating another",
    "not_executed": "nothing was created: the next apply starts this edit again",
    "candidates": "ask the user which candidate is this edit, then --adopt "
    "MUTATION_ID ID, or --release MUTATION_ID (ask them to rename a same-named "
    "candidate first; never delete it)",
    "conflict": "the recorded object now holds other content, which is the "
    "user's: --release MUTATION_ID once they confirm",
    "stale_document": "another document is active: rerun camkit context",
}


def report_error(e: CamKitError) -> int:
    print(f"error [{e.code}]: {e.message}", file=sys.stderr)
    return e.exit_code


def text_at(value: object, *keys: str) -> str | None:
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value if isinstance(value, str) else None


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adopt", nargs=2, metavar=("MUTATION_ID", "NATIVE_ID"))
    parser.add_argument("--release", metavar="MUTATION_ID")
    parser.add_argument(
        "--release-missing",
        action="store_true",
        help="release applied kit objects that are gone from the document",
    )
    args = parser.parse_args(argv)
    adopt_arg: list[str] | None = args.adopt
    release_id: str | None = args.release
    if adopt_arg is not None and not adopt_arg[1].isdigit():
        parser.error("NATIVE_ID is an integer Fusion operation id")

    try:
        with Workspace.active() as job:
            if args.release_missing:
                keys = job.release_missing()
                for k in keys:
                    print(
                        f"released plan {k.plan_id} setup {k.setup_idx} "
                        f"{k.pass_key or 'setup'}: its object is gone"
                    )
                print(f"{len(keys)} released; rerun apply_setup.py to recreate them.")
                return 0
            rows = job.state.mutations(workspace_id=job.workspace_id)
            setups = {
                (r.key.capture_target, r.key.plan_id, r.key.setup_idx): text_at(
                    r.snapshot, "setup", "name"
                )
                for r in rows
                if r.key.is_setup
            }
            open_rows: dict[str, MutationRow] = {
                r.mutation_id: r
                for r in rows
                if r.state in ("pending", "indeterminate")
            }
            if not open_rows:
                print("No unresolved kit edits in this workspace.")
            for r in open_rows.values():
                key = r.key
                kind: NodeKind = "setup" if key.is_setup else "operation"
                setup_name = setups.get(
                    (key.capture_target, key.plan_id, key.setup_idx)
                )
                expected = (
                    setup_name if key.is_setup else text_at(r.snapshot, "expected_name")
                )
                res = resolve(
                    job.fusion,
                    r,
                    kind=kind,
                    expected_name=expected or "",
                    setup_name=None if key.is_setup else setup_name,
                    workspace_id=job.workspace_id,
                    document=job.document,
                )
                print(
                    f"{r.mutation_id}: plan {key.plan_id} setup {key.setup_idx} "
                    f"{key.pass_key or 'setup'} {expected!r} is {r.state}"
                )
                print(f"  {res.kind}: {res.message}")
                if res.native_id is not None:
                    print(f"  recorded native id {res.native_id}")
                for c in res.candidates:
                    print(f"  candidate {c.line()}")
                print(f"  -> {NEXT[res.kind]}")

            chosen = adopt_arg[0] if adopt_arg else release_id
            if chosen is None:
                print("\nRead-only: nothing was changed.")
                return 0
            row = open_rows.get(chosen)
            if row is None:
                raise InvalidInput("unknown_mutation", f"{chosen} is not unresolved")
            if adopt_arg:
                adopt(job.state, row, int(adopt_arg[1]))
                print(f"\nAdopted {adopt_arg[1]} for {chosen}; rerun apply_setup.py.")
            else:
                release(job.state, row)
                print(f"\nReleased {chosen}; its candidates stay in the document.")
    except CamKitError as e:
        return report_error(e)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
