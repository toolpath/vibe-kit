"""Explain a changed tool library: which plan tools still match the document.

Run pinned to the document, inside its job workspace:

    camkit run --document HANDLE recover_changed_library.py --library-id ID
    camkit run --document HANDLE recover_changed_library.py --library-id ID --setup 0

Re-reads the active document's tool library and compares it, entry by entry,
with the library snapshot uploaded for the plan (``--library-id``, printed by
plan_top_first.py and apply_setup.py). Only identity fields count (GUID, type,
description, geometry, holder, tool number, preset names); fields Fusion
rewrites by itself are ignored. Then each tool of the recorded plan's actions
is bound again, with the code a preview would give (missing_tool, tool_changed
or library_changed).

Engine: reuse only; this recipe never plans. Using the changed library needs a
new plan, which is METERED (1 plan; the analysis is reused when the part is
unchanged). It says so and stops there. Nothing is written to Fusion.
"""

from __future__ import annotations

import argparse
import sys

from camkit import Workspace
from camkit.engine import (
    FusionToolSource,
    LibraryRef,
    Plan,
)
from camkit.errors import CamKitError, InvalidInput
from camkit.ids import ToolLibraryId
from camkit.workspace import Capture, JobShop
from camkit.workspace.preview import load_snapshot
from camkit.workspace.tools import (
    LibrarySnapshot,
    ToolProblem,
    bind_tool,
    identity_delta,
    identity_sha256,
)

REPLAN = (
    "To plan with the library as it is now: with the user's go, rerun "
    "toolpath-cam-plan's plan_top_first.py. It re-reads and uploads the library "
    "(unmetered) and plans again: METERED, 1 plan (2 with the top-first "
    "alternative); the analysis is reused when the part is unchanged."
)


def recorded_plan(
    job: Workspace,
    source: Capture,
    shop: JobShop,
    which: str | None,
    library_id: str | None,
) -> Plan:
    """The plan the user approved, as recorded (never a new one): ``which`` is
    its id, or top-only, top-first or free; None takes the one recorded."""
    crib: LibraryRef | None = None
    if library_id is not None:
        row = job.state.library_snapshot(library_id)
        if row is None:
            raise InvalidInput("unknown_library", f"No snapshot of {library_id}")
        crib = LibraryRef(ToolLibraryId(library_id), row.digest, "recorded crib")
    report = job.engine.analyze(source.step)
    try:
        return job.select_plan(report, which, source=source, shop=shop, crib=crib)
    except CamKitError as e:
        older = [
            p
            for p in job.plans()
            if p.state == "succeeded" and p.report_id != str(report.report_id)
        ]
        if e.code == "would_spend" and older:
            raise InvalidInput(
                "plan_report_changed",
                "The part's analysis changed since its recorded plans (directions "
                "were added): plan again with toolpath-cam-plan, then calculate "
                "its toolpaths.",
            ) from e
        raise


def report_error(e: CamKitError) -> int:
    print(f"error [{e.code}]: {e.message}", file=sys.stderr)
    for choice in e.choices:
        print(
            "  - " + ", ".join(f"{k}={v}" for k, v in choice.items()), file=sys.stderr
        )
    if e.code == "would_spend":
        print(
            "No recorded plan matches the current inputs, often because the "
            "document library changed since planning. Pass --library-id with the "
            "plan's crib id to diff against it. " + REPLAN,
            file=sys.stderr,
        )
    return e.exit_code


def diff_snapshot(snapshot: LibrarySnapshot, live: LibrarySnapshot, limit: int) -> int:
    """Print each snapshot entry's identity against the document; count changes."""
    changed = 0
    for i, entry in enumerate(snapshot.entries):
        guid = entry.get("guid")
        if isinstance(guid, str):
            matches = [e for e in live.entries if e.get("guid") == guid]
        else:
            mine = identity_sha256(entry)
            matches = [e for e in live.entries if identity_sha256(e) == mine]
        name = entry.get("description")
        if len(matches) != 1:
            status = f"{len(matches)} document tools match"
        else:
            delta = identity_delta(entry, matches[0])
            status = "identity unchanged" if not delta else f"differs: {delta}"
        changed += status != "identity unchanged"
        if i < limit or status != "identity unchanged":
            print(f"  entry {i} {name!r} guid={guid}: {status}")
    return changed


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--library-id", help="the plan's crib (tool library) id")
    parser.add_argument("--setup", type=int, help="only this plan setup's actions")
    parser.add_argument(
        "--plan",
        metavar="PLAN",
        help="plan id (or top-only, top-first, free); default: the one recorded",
    )
    parser.add_argument("--target", help="occurrence path ('' = root)")
    parser.add_argument("--limit", type=int, default=10, help="rows per list")
    args = parser.parse_args(argv)
    library_id: str | None = args.library_id
    setup_idx: int | None = args.setup
    limit: int = args.limit

    try:
        with Workspace.active(reuse_only=True) as job:
            document = job.fusion.document_tools()
            live = LibrarySnapshot.of(document.json_bytes)
            print(f"document library: {len(document)} tool(s) sha256={live.digest}")
            if library_id is not None:
                snapshot = load_snapshot(job.state, ToolLibraryId(library_id))
                if snapshot is None:
                    raise InvalidInput(
                        "unknown_library", f"No intact snapshot of {library_id}"
                    )
                same = "same bytes" if snapshot.digest == live.digest else "differs"
                print(f"snapshot {library_id}: sha256={snapshot.digest} ({same})")
                changed = diff_snapshot(snapshot, live, limit)
                print(f"{changed} of {len(snapshot.entries)} entries changed identity")

            source = job.capture_selected_component(args.target)
            shop = job.shop_inputs(source)
            plan = recorded_plan(job, source, shop, args.plan, library_id)
            print(f"\n{plan!r} crib library {', '.join(plan.tool_library_ids)}")
            if setup_idx is not None and not 0 <= setup_idx < len(plan.setups):
                raise InvalidInput(
                    "unknown_setup", f"Plan {plan.plan_id} has no setup {setup_idx}"
                )
            actions = (
                list(plan.actions)
                if setup_idx is None
                else list(plan.setups[setup_idx].actions)
            )
            seen: set[str] = set()
            for action in actions:
                try:
                    tool = plan.tool(action)
                except CamKitError as e:
                    print(f"  {action.action_id}: {e.code}: {e.message}")
                    continue
                if tool.key in seen:
                    continue
                seen.add(tool.key)
                src = tool.source
                lib = src.tool_library_id if isinstance(src, FusionToolSource) else None
                snap = None if lib is None else load_snapshot(job.state, lib)
                bound = bind_tool(tool, snap, document)
                if isinstance(bound, ToolProblem):
                    print(f"  tool {tool.key}: {bound.code}: {bound.message}")
                    print(f"    evidence {dict(bound.evidence)}")
                else:
                    print(f"  tool {bound.line()}: binds")
    except CamKitError as e:
        return report_error(e)
    print("\nRead-only: nothing was written. " + REPLAN)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
