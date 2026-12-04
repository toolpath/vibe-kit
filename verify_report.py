"""`verify.report` from any directory, with no PYTHONPATH: the report of the run folder given,
written into it.

    python3 <kit>/verify_report.py <run_dir> [--part-json <path>] [--mesh <path>]
"""

import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True  # no __pycache__ in the kit, which may be a plugin's cache
    import verify  # the kit root is on the path: it is this script's folder

    verify.require()
    from verify.report import main

    main()
