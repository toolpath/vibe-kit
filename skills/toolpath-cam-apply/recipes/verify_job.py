"""Read back every kit-owned operation of the active design. Writes nothing.

Run pinned to the document, inside its job workspace:

    camkit run --document HANDLE verify_job.py [--limit N]

Local only: no Engine call and no API key. For each applied kit operation it
prints the path state (valid, empty, stale, invalid, no_toolpath, suppressed,
generating, unreadable, missing), warnings, and the delta against the values
verified at apply (a hand edit). It also lists kit edits that never finished
and objects carrying this workspace's markers that no record owns (copies).
"""

from __future__ import annotations

import argparse
import json
import sys

from camkit import Workspace
from camkit.errors import CamKitError


def report_error(e: CamKitError) -> int:
    print(f"error [{e.code}]: {e.message}", file=sys.stderr)
    for choice in e.choices:
        print(
            "  - " + ", ".join(f"{k}={v}" for k, v in choice.items()), file=sys.stderr
        )
    return e.exit_code


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=20, help="rows per list")
    args = parser.parse_args(argv)
    limit: int = args.limit

    try:
        with Workspace.active() as job:
            print(f"workspace: {job.workspace_id} {job.path}")
            report = job.verify()
            print(report.summary(limit))
            for check in report.edited[:limit]:
                delta = json.dumps(dict(check.delta), default=str)
                print(f"  edited since apply {check.name!r}: {delta[:400]}")
            unfinished = [
                r
                for r in job.state.mutations(workspace_id=job.workspace_id)
                if r.state in ("pending", "indeterminate", "failed", "blocked")
            ]
            if unfinished:
                print(f"{len(unfinished)} kit edit(s) did not finish:")
            for r in unfinished[:limit]:
                what = r.key.pass_key or "setup"
                print(
                    f"  plan {r.key.plan_id} setup {r.key.setup_idx} {what}: "
                    f"{r.state} mutation={r.mutation_id} native={list(r.native_ids)}"
                )
            if any(r.state in ("pending", "indeterminate") for r in unfinished):
                print("  -> recover_uncertain_write.py lists their candidates")
    except CamKitError as e:
        return report_error(e)
    print(
        "\nRead-only: nothing was written. A valid path shows only that Fusion "
        "generated it, not that it was simulated, checked or reviewed."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
