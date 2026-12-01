"""List the machines in Fusion's libraries, and assign one to a setup.

    camkit run --document HANDLE machines.py [--location fusion|local|cloud] [--find TEXT]
    camkit run --document HANDLE machines.py --assign URL --setup NAME

Lists by URL (``childAssetURLs`` then ``machineAtURL``): on Fusion 2706.1.17
``MachineQuery.execute()`` crashed Fusion (preflight blocks it). Listing is
read-only; ``--assign`` writes the setup's machine (mode='write').

Fusion refuses a simulation-ready machine from a library ("Setting a
simulation ready machine from an external library is currently not supported",
also after copying it to the local library). The setup gets the machine's
kinematics and limits without the simulation model (``clearSimulationModel()``
on the transient copy; the library entry is unchanged). Tell the user, since
machine simulation then has no model.
"""

from __future__ import annotations

import argparse
import json
import sys

from camkit import Workspace
from camkit.errors import CamKitError

LIST = """
lib = adsk.cam.CAMManager.get().libraryManager.machineLibrary
location = getattr(adsk.cam.LibraryLocations, args["location"])
urls = lib.childAssetURLs(lib.urlByLocation(location))
needle = args["find"].lower()
rows = []
for url in urls:
    text = url.toString()
    if needle and needle not in text.lower():
        continue
    if len(rows) >= args["limit"]:
        break
    machine = lib.machineAtURL(url)
    rows.append({"url": text, "vendor": machine.vendor, "model": machine.model,
                 "description": machine.description, "has_post": machine.hasPost})
setups = [{"setup": s.name, "machine": None if s.machine is None else
           f"{s.machine.vendor} {s.machine.model}"} for s in cam.setups]
result = {"location": args["location"], "listed": len(urls), "machines": rows, "setups": setups}
"""

ASSIGN = """
lib = adsk.cam.CAMManager.get().libraryManager.machineLibrary
machine = lib.machineAtURL(adsk.core.URL.create(args["url"]))
if machine is None:
    raise ValueError(f"No machine at {args['url']}")
dropped = machine.hasSimulationModel
if dropped:
    machine.clearSimulationModel()
setup = kit.setup(args["setup"])
setup.machine = machine
assigned = setup.machine
result = {"setup": setup.name, "vendor": assigned.vendor, "model": assigned.model,
          "simulation_model_dropped": dropped}
"""

LOCATIONS = {
    "fusion": "Fusion360LibraryLocation",
    "local": "LocalLibraryLocation",
    "cloud": "CloudLibraryLocation",
}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--location", choices=sorted(LOCATIONS), default="fusion")
    parser.add_argument("--find", default="", help="text in the machine URL")
    parser.add_argument("--limit", type=int, default=25)
    parser.add_argument("--assign", metavar="URL", help="machine URL to assign")
    parser.add_argument("--setup", help="setup name (with --assign)")
    args = parser.parse_args(argv)
    try:
        with Workspace.active() as job:
            if args.assign:
                if not args.setup:
                    parser.error("--assign needs --setup")
                out = job.fusion_python(
                    ASSIGN,
                    mode="write",
                    args={"url": args.assign, "setup": args.setup},
                )
            else:
                out = job.fusion_python(
                    LIST,
                    args={
                        "location": LOCATIONS[args.location],
                        "find": args.find,
                        "limit": args.limit,
                    },
                    timeout_s=60,
                )
    except CamKitError as e:
        print(f"error [{e.code}]: {e.message}", file=sys.stderr)
        return e.exit_code
    print(out.summary())
    print(json.dumps(out.result, indent=2))
    return 0 if out.ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
