"""Check tool motion against the part: gouges, unmachined surface, and what the plan and the
import say, per run (`python3 <kit>/verify_report.py <run_dir>`). Pure Python: no Fusion, but
numpy, scipy and trimesh; without them this stops at once, saying how to install them."""

import importlib.util
import os

_MISSING = [m for m in ("numpy", "scipy", "trimesh") if importlib.util.find_spec(m) is None]
if _MISSING:
    _REQUIREMENTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "requirements.txt")
    raise SystemExit(f"verify needs {', '.join(_MISSING)}, not installed for this Python: "
                     f"pip install -r {_REQUIREMENTS}")
