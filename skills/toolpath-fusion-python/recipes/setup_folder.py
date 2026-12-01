"""Add a folder to a setup, and report what Fusion's API offers for
patterns. Writes the document (one new folder).

    camkit run --document HANDLE setup_folder.py --setup NAME --folder NAME

Fusion's API creates folders (``CAMFolders.addFolder``) but has no call that
creates a pattern (``CAMPatterns`` only lists and finds them) or moves an
existing operation into a folder; create operations inside the folder with
``folder.operations`` instead. The recipe reports both facts from the API.
``CAMFolders.itemByName`` raised an InternalValidationError for a missing name
(2706.1.17), so folders are matched by iterating.
"""

from __future__ import annotations

import argparse
import json
import sys

from camkit import Workspace
from camkit.errors import CamKitError

CODE = """
setup = kit.setup(args["setup"])
# CAMFolders.itemByName raises (InternalValidationError) for a missing name
# on 2706.1.17 instead of returning None: compare names instead.
existing = next((f for f in setup.folders if f.name == args["folder"]), None)
folder = existing or setup.folders.addFolder(args["folder"])
patterns = [n for n in dir(setup.patterns) if not n.startswith("_")]
result = {
    "setup": setup.name,
    "folder": folder.name,
    "created": existing is None,
    "folder_can_hold_operations": hasattr(folder, "operations"),
    "pattern_collection_members": patterns,
    "pattern_can_be_created": any(n.startswith(("add", "create")) for n in patterns),
}
"""


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--setup", required=True)
    parser.add_argument("--folder", required=True)
    args = parser.parse_args(argv)
    try:
        with Workspace.active() as job:
            out = job.fusion_python(
                CODE, mode="write", args={"setup": args.setup, "folder": args.folder}
            )
    except CamKitError as e:
        print(f"error [{e.code}]: {e.message}", file=sys.stderr)
        return e.exit_code
    print(out.summary())
    print(json.dumps(out.result, indent=2))
    return 0 if out.ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
