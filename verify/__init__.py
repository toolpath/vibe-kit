"""Check tool motion against the part: gouges, unmachined surface, and what the plan and the
import say, per run (`python3 <kit>/verify_report.py <run_dir>`). Pure Python: no Fusion, but
numpy, scipy and trimesh; its entry points stop at once without them (`require`), saying how to
install them. Importing the package never stops."""

import importlib.util
import os
import sys

PACKAGES = ("numpy", "scipy", "trimesh")


def require() -> None:
    """For the entry points: exit with code 2 and one line naming the packages missing and how to
    install them, if any is."""
    missing = [m for m in PACKAGES if importlib.util.find_spec(m) is None]
    if missing:
        requirements = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "requirements.txt")
        print(f"verify needs {', '.join(missing)}, not installed for this Python: pip install -r {requirements}",
              file=sys.stderr)
        raise SystemExit(2)
