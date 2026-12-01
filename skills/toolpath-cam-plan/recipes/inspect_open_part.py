"""What is open in Fusion: document, selection, eligible targets and tools.

Local and read-only: no workspace, no Engine call, no API key.

    camkit run inspect_open_part.py [--faces] [--instance UUID] [--limit N]
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter

from camkit.errors import CamKitError, FusionError
from camkit.fusion import Fusion


def report_error(e: CamKitError) -> int:
    print(f"error [{e.code}]: {e.message}", file=sys.stderr)
    for choice in e.choices:
        print(
            "  - " + ", ".join(f"{k}={v}" for k, v in choice.items()), file=sys.stderr
        )
    return e.exit_code


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instance", help="Fusion session UUID when several run")
    parser.add_argument("--faces", action="store_true", help="count target faces")
    parser.add_argument("--limit", type=int, default=10, help="rows per list")
    args = parser.parse_args(argv)
    instance: str | None = args.instance
    limit: int = args.limit
    want_faces: bool = args.faces

    try:
        with Fusion.connect(instance) as fusion:
            ctx = fusion.context()
            doc = ctx.document
            print(f"document: {doc.name!r}")
            print(f"handle: {ctx.handle}")
            if doc.data_file is None:
                print("saved: no (save once before planning)")
            else:
                dirty = ", unsaved changes" if doc.is_modified else ""
                print(f"saved: version {doc.data_file.version_number}{dirty}")
            print(f"has CAM: {'yes' if ctx.has_cam else 'no'}")
            paths = [p or "<root>" for p in ctx.selection.occurrence_paths]
            picked = ", ".join(paths[:limit]) if paths else "no component occurrences"
            print(f"selection: {ctx.selection.count} item(s); {picked}")
            default = ctx.default_target
            print(
                "default target: "
                + ("none" if default is None else default or "<root>")
                + f" ({ctx.default_reason})"
            )
            print(f"eligible single-solid targets: {ctx.targets.total}")
            for t in list(ctx.targets)[:limit]:
                where = t.occurrence_path or "<root>"
                print(f"  {where}: {t.component_name} / {t.body_name}")
            if ctx.targets.truncated or ctx.targets.total > limit:
                print("  ... more targets (raise --limit)")

            if ctx.has_cam:
                try:
                    tools = fusion.document_tools()
                    print(f"document tool library: {len(tools)} tool(s)")
                    for tool in list(tools)[:limit]:
                        dia = (
                            "?" if tool.diameter_mm is None else f"{tool.diameter_mm:g}"
                        )
                        print(
                            f"  #{tool.index} T{tool.number} {tool.type} d={dia} mm "
                            f"{tool.description or ''}".rstrip()
                        )
                except FusionError as e:
                    print(f"document tool library: unreadable [{e.code}] {e.message}")
            else:
                print("document tool library: none (no CAM data in this document)")

            if want_faces and default is not None:
                faces = fusion.faces(ctx.targets[default])
                kinds = Counter(f.surface_type for f in faces)
                print(f"faces on {default or '<root>'}: {len(faces)}")
                for kind, n in kinds.most_common(limit):
                    print(f"  {kind}: {n}")
    except CamKitError as e:
        return report_error(e)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
