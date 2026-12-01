"""Generate a setup's toolpaths one operation at a time and judge each one:
valid, empty (nothing cut), warning (Fusion's message kept), invalid, error,
pending or not_started. Writes the document (toolpaths).

    camkit run --document HANDLE generate_and_wait.py --setup NAME [--timeout 120]

Waits on each ``GenerateToolpathFuture`` through ``kit.generate`` (never by
polling ``isGenerating``). Past the timeout the rest are ``pending`` or
``not_started``: run it again in a new call. Fusion's UI is blocked while it
waits.
"""

from __future__ import annotations

import argparse
import json
import sys

from camkit import Workspace
from camkit.errors import CamKitError

CODE = """
setup = kit.setup(args["setup"])
result = kit.generate(setup, timeout_s=args["wait_s"])
"""


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--setup", required=True)
    parser.add_argument("--timeout", type=float, default=120.0)
    args = parser.parse_args(argv)
    try:
        with Workspace.active() as job:
            out = job.fusion_python(
                CODE,
                mode="write",
                timeout_s=args.timeout,
                args={"setup": args.setup, "wait_s": max(1.0, args.timeout - 10.0)},
            )
    except CamKitError as e:
        print(f"error [{e.code}]: {e.message}", file=sys.stderr)
        return e.exit_code
    print(out.summary())
    print(json.dumps(out.result, indent=2))
    return 0 if out.ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
