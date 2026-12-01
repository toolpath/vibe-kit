"""Create an NC program from a setup's operations and post it with a post
from Fusion's library, into this job's ``artifacts/nc/`` folder.

    camkit run --document HANDLE post_nc_program.py --setup NAME [--post fanuc.cps]
        [--program 1001] [--list-posts TEXT]

Generates the operations first when their toolpaths are missing (one at a
time, ``kit.generate``). Finds the post by its library file name, listed by
URL (``PostConfigurationQuery.execute()`` crashed Fusion 2706.1.17). Writes
the document (a new NC program) and files under the job folder only.
"""

from __future__ import annotations

import argparse
import json
import sys
import time

from camkit import Workspace
from camkit.errors import CamKitError

LIST_POSTS = """
lib = adsk.cam.CAMManager.get().libraryManager.postLibrary
urls = [u.toString() for u in lib.childAssetURLs(
    lib.urlByLocation(adsk.cam.LibraryLocations.Fusion360LibraryLocation))]
result = [u for u in urls if args["find"].lower() in u.lower()][:50]
"""

POST = """
import os
setup = kit.setup(args["setup"])
ops = kit.operations(setup)
missing = [op for op in ops if not (op.hasToolpath and op.isToolpathValid)]
generated = kit.generate(missing) if missing else None
lib = adsk.cam.CAMManager.get().libraryManager.postLibrary
root = lib.urlByLocation(adsk.cam.LibraryLocations.Fusion360LibraryLocation)
hits = [u for u in lib.childAssetURLs(root) if u.toString() == "system://" + args["post"]]
if len(hits) != 1:
    raise ValueError(f"{len(hits)} library posts are named {args['post']!r}")
post = lib.postConfigurationAtURL(hits[0])
program_input = cam.ncPrograms.createInput()
program_input.displayName = args["program"]
program_input.operations = ops
written = kit.set_params(program_input, {
    "nc_program_name": args["program"],
    "nc_program_filename": args["program"],
    "nc_program_output_folder": args["folder"],
    "nc_program_openInEditor": False,
})
program = cam.ncPrograms.add(program_input)
program.postConfiguration = post
options = adsk.cam.NCProgramPostProcessOptions.create()
posted = program.postProcess(options)
files = sorted(os.listdir(args["folder"]))
result = {"program": program.name, "post": hits[0].toString(), "posted": posted,
          "files": files, "operations": [op.name for op in ops],
          "generated": generated, "params": written}
"""


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--setup", help="setup whose operations to post")
    parser.add_argument("--post", default="fanuc.cps", help="library post file name")
    parser.add_argument("--program", default="1001", help="program name/number")
    parser.add_argument("--list-posts", metavar="TEXT", help="list matching posts")
    args = parser.parse_args(argv)
    try:
        with Workspace.active() as job:
            if args.list_posts is not None:
                out = job.fusion_python(LIST_POSTS, args={"find": args.list_posts})
            else:
                if not args.setup:
                    parser.error("pass --setup (or --list-posts)")
                folder = job.path / "artifacts" / "nc" / time.strftime("%Y%m%dT%H%M%S")
                folder.mkdir(parents=True)
                out = job.fusion_python(
                    POST,
                    mode="write",
                    timeout_s=120,
                    args={
                        "setup": args.setup,
                        "post": args.post,
                        "program": args.program,
                        "folder": str(folder),
                    },
                )
    except CamKitError as e:
        print(f"error [{e.code}]: {e.message}", file=sys.stderr)
        return e.exit_code
    print(out.summary())
    print(json.dumps(out.result, indent=2))
    return 0 if out.ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
