"""List CAM templates in Fusion's libraries, and apply one to a setup.

    camkit run --document HANDLE apply_template.py [--location local|fusion|cloud]
    camkit run --document HANDLE apply_template.py --apply URL --setup NAME
    camkit run --document HANDLE apply_template.py --from-setup NAME --setup NAME

``--from-setup`` builds a template in memory from another setup's operations
(``CAMTemplate.createFromOperations``) and applies it: a copy of those
operations, with nothing stored in any library. Applies a library template object (``CreateFromCAMTemplateInput`` and
``Setup.createFromCAMTemplate2``), generation skipped; never opens a template
file (opening a multi-reference template file crashed Fusion). The new
operations keep the template's tools: check them with tool_library.py.
"""

from __future__ import annotations

import argparse
import json
import sys

from camkit import Workspace
from camkit.errors import CamKitError

LIST = """
lib = adsk.cam.CAMManager.get().libraryManager.templateLibrary
root = lib.urlByLocation(getattr(adsk.cam.LibraryLocations, args["location"]))
rows = []
for url in lib.childAssetURLs(root)[: args["limit"]]:
    template = lib.templateAtURL(url)
    rows.append({"url": url.toString(), "name": template.name,
                 "description": template.description})
result = {"location": args["location"], "templates": rows,
          "folders": [u.toString() for u in lib.childFolderURLs(root)][:20]}
"""

APPLY = """
if args["from_setup"]:
    template = adsk.cam.CAMTemplate.createFromOperations(kit.operations(args["from_setup"]))
    template.name = "from " + args["from_setup"]
else:
    lib = adsk.cam.CAMManager.get().libraryManager.templateLibrary
    template = lib.templateAtURL(adsk.core.URL.create(args["url"]))
if template is None:
    raise ValueError("No template")
setup = kit.setup(args["setup"])
apply = adsk.cam.CreateFromCAMTemplateInput.create()
apply.camTemplate = template
apply.mode = adsk.cam.AutomaticGenerationModes.SkipGeneration
made = setup.createFromCAMTemplate2(apply)
result = {"setup": setup.name, "template": template.name,
          "created": [{"name": m.name, "id": m.operationId} for m in made]}
"""

LOCATIONS = {
    "local": "LocalLibraryLocation",
    "fusion": "Fusion360LibraryLocation",
    "cloud": "CloudLibraryLocation",
}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--location", choices=sorted(LOCATIONS), default="fusion")
    parser.add_argument("--limit", type=int, default=25)
    parser.add_argument("--apply", metavar="URL", help="template URL to apply")
    parser.add_argument("--from-setup", help="copy this setup's operations")
    parser.add_argument("--setup", help="setup name to apply to")
    args = parser.parse_args(argv)
    try:
        with Workspace.active() as job:
            if args.apply or args.from_setup:
                if not args.setup:
                    parser.error("--apply/--from-setup need --setup")
                out = job.fusion_python(
                    APPLY,
                    mode="write",
                    args={
                        "url": args.apply or "",
                        "from_setup": args.from_setup or "",
                        "setup": args.setup,
                    },
                )
            else:
                out = job.fusion_python(
                    LIST,
                    args={"location": LOCATIONS[args.location], "limit": args.limit},
                )
    except CamKitError as e:
        print(f"error [{e.code}]: {e.message}", file=sys.stderr)
        return e.exit_code
    print(out.summary())
    print(json.dumps(out.result, indent=2))
    return 0 if out.ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
