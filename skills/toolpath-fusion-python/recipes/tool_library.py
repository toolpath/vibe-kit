"""Read the document's tool library (and, optionally, a Fusion library):
each tool's GUID, type, description, number, diameter, holder and preset
names. Writes nothing.

    camkit run --document HANDLE tool_library.py [--library TEXT] [--limit N]

``--library TEXT`` also lists the Fusion sample libraries whose URL contains
TEXT and reads the first one's tools ("document" is null when the design has
no Manufacture data yet; the plan skill's tool_libraries.py lists every
location). Match tools by GUID, never by
description (a "1.5mm" drill and a "15mm" drill read alike without
punctuation).
"""

from __future__ import annotations

import argparse
import json
import sys

from camkit import Workspace
from camkit.errors import CamKitError

CODE = """
import json

def rows(library, limit):
    out = []
    for i in range(min(library.count, limit)):
        tool = library.item(i)
        data = json.loads(tool.toJson())
        holder = data.get("holder") or {}
        presets = (data.get("start-values") or {}).get("presets") or []
        out.append({
            "guid": data.get("guid"),
            "type": data.get("type"),
            "description": data.get("description"),
            "number": (data.get("post-process") or {}).get("number"),
            "diameter": (data.get("geometry") or {}).get("DC"),
            "unit": data.get("unit"),
            "holder": holder.get("description"),
            "presets": [p.get("name") for p in presets],
            "identity_sha256": kit.tool_identity(tool)["sha256"],
        })
    return out

# A part opened from STEP has no Manufacture data yet, so no document library.
result = {"document": rows(cam.documentToolLibrary, args["limit"]) if cam else None}
if args["library"]:
    libraries = adsk.cam.CAMManager.get().libraryManager.toolLibraries
    root = libraries.urlByLocation(adsk.cam.LibraryLocations.Fusion360LibraryLocation)
    urls = [u for u in libraries.childAssetURLs(root)
            if args["library"].lower() in u.toString().lower()]
    result["libraries"] = [u.toString() for u in urls][:20]
    if urls:
        result["first_library"] = rows(libraries.toolLibraryAtURL(urls[0]), args["limit"])
"""


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--library", default="", help="text in a Fusion library URL")
    parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args(argv)
    try:
        with Workspace.active() as job:
            out = job.fusion_python(
                CODE, args={"library": args.library, "limit": args.limit}, timeout_s=60
            )
    except CamKitError as e:
        print(f"error [{e.code}]: {e.message}", file=sys.stderr)
        return e.exit_code
    print(out.summary())
    print(json.dumps(out.result, indent=2))
    return 0 if out.ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
