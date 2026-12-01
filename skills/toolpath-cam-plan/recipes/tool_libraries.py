"""List the tool libraries Fusion has, or read one, to choose the plan's crib.

Run pinned to the document, inside its job workspace:

    camkit run --document HANDLE tool_libraries.py [--find TEXT] [--location L]
    camkit run --document HANDLE tool_libraries.py --url URL [--limit N]

Without --url it lists each library's location (local, cloud, hub, fusion),
name and URL; --find keeps those whose name or URL holds TEXT. With --url it
reads that library: its tool count and each tool's number, type, description
and diameter. Works on a part opened from STEP (no Manufacture data needed).
Writes nothing, unmetered. Put the chosen library in shop.toml:

    [library]
    source = "fusion_library"
    url = "<url>"
"""

from __future__ import annotations

import argparse
import sys

from camkit import Workspace
from camkit.errors import CamKitError

LOCATIONS = ("local", "cloud", "hub", "fusion")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--find", default="", help="text in a library name or URL")
    parser.add_argument(
        "--location", choices=LOCATIONS, action="append", help="default: all"
    )
    parser.add_argument("--url", help="read this library's tools")
    parser.add_argument("--limit", type=int, default=40, help="rows to print")
    args = parser.parse_args(argv)
    limit: int = args.limit
    try:
        with Workspace.active(reuse_only=True) as job:
            if args.url:
                library = job.fusion.library_tools(args.url)
                print(
                    f"{args.url}: {len(library)} tool(s), sha256 {library.sha256[:12]}"
                )
                for t in list(library)[:limit]:
                    number = "-" if t.number is None else f"#{t.number}"
                    dia = "?" if t.diameter_mm is None else f"{t.diameter_mm:g} mm"
                    print(f"  {number} {t.type} {t.description!r} {dia}")
                if len(library) > limit:
                    print(f"  ... {len(library) - limit} more (raise --limit)")
                return 0
            listed = job.fusion.libraries(args.location or LOCATIONS)
    except CamKitError as e:
        print(f"error [{e.code}]: {e.message}", file=sys.stderr)
        return e.exit_code
    want = str(args.find).lower()
    rows = [r for r in listed if want in r.name.lower() or want in r.url.lower()]
    print(
        f"{len(rows)} tool librar{'y' if len(rows) == 1 else 'ies'}"
        + (" (Fusion's list was truncated)" if listed.truncated else "")
    )
    for r in rows[:limit]:
        print(f"  {r.location}: {r.name}\n    {r.url}")
    if len(rows) > limit:
        print(f"  ... {len(rows) - limit} more (raise --limit or use --find)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
