"""Set a setup's stock to the model's box plus offsets (Fusion's "relative
size box"), and read the resulting stock box back. Writes the document.

    camkit run --document HANDLE stock_from_body.py --setup NAME
        [--sides 1] [--top 2] [--bottom 0]   # millimetres

Offsets are written with units through ``kit.set_params`` (the mode switch
before its dependents; a bare number would be read in cm). The stock box is
read back from ``stock{X,Y,Z}{Low,High}`` (WCS coordinates, cm, converted to mm).
"""

from __future__ import annotations

import argparse
import json
import sys

from camkit import Workspace
from camkit.errors import CamKitError

CODE = """
setup = kit.setup(args["setup"])
written = kit.set_params(setup, {
    "job_stockMode": "default",
    "job_stockOffsetMode": "simple",
    "job_stockOffsetSides": f"{args['sides']} mm",
    "job_stockOffsetTop": f"{args['top']} mm",
    "job_stockOffsetBottom": f"{args['bottom']} mm",
})
box = {}
for name in ("stockXLow", "stockXHigh", "stockYLow", "stockYHigh", "stockZLow", "stockZHigh"):
    value = adsk.cam.FloatParameterValue.cast(setup.parameters.itemByName(name).value)
    box[name] = round(kit.mm(value.value), 6)
result = {"setup": setup.name, "params": written, "stock_box_mm": box}
"""


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--setup", required=True)
    parser.add_argument("--sides", type=float, default=1.0)
    parser.add_argument("--top", type=float, default=2.0)
    parser.add_argument("--bottom", type=float, default=0.0)
    args = parser.parse_args(argv)
    try:
        with Workspace.active() as job:
            out = job.fusion_python(
                CODE,
                mode="write",
                args={
                    "setup": args.setup,
                    "sides": args.sides,
                    "top": args.top,
                    "bottom": args.bottom,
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
