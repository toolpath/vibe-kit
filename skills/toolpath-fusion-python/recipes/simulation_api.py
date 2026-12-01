"""What Fusion's API offers for simulation, collision and stock checks on
this build: searched in the definition files, then confirmed in the running
Fusion. Writes nothing.

    camkit run --document HANDLE simulation_api.py

Prints each name found with its first doc line, and whether the running
Fusion has it. A name that is absent here cannot be scripted; say so plainly
instead of guessing.
"""

from __future__ import annotations

import json
import sys

from camkit import Workspace, fusion_api
from camkit.errors import CamKitError

WORDS = ("simulation", "simulate", "collision", "gouge", "stock simulation")
CHECK = """
found = {}
for qualname in args["names"].split(","):
    parts = qualname.split(".")
    target = adsk
    for part in parts[1:]:
        target = getattr(target, part, None)
        if target is None:
            break
    found[qualname] = target is not None
result = found
"""


def main(argv: list[str]) -> int:
    hits = {
        h.qualname: h.entry.line()[:140]
        for word in WORDS
        for h in fusion_api.search(word, limit=40)
        if h.qualname.startswith("adsk.cam") or h.qualname.startswith("kit.")
    }
    names = [n for n in hits if n.startswith("adsk.")]
    try:
        with Workspace.active() as job:
            out = job.fusion_python(CHECK, args={"names": ",".join(names)})
    except CamKitError as e:
        print(f"error [{e.code}]: {e.message}", file=sys.stderr)
        return e.exit_code
    present = out.result if isinstance(out.result, dict) else {}
    for name, line in sorted(hits.items()):
        live = present.get(name)
        mark = "kit" if name.startswith("kit.") else ("live" if live else "absent")
        print(f"[{mark}] {line}")
    print(json.dumps({"searched": WORDS, "cam_names": len(names)}, indent=2))
    return 0 if out.ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
