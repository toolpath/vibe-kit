"""`verify.report` from any directory, with no PYTHONPATH: the report of the run folder given,
written into it, as `python3 -m verify.report` writes it from the kit root.

    python3 <kit>/verify_report.py <run_dir> [--part-json <path>] [--mesh <path>]
"""

from verify.report import main  # the kit root is on the path: it is this script's folder

if __name__ == "__main__":
    main()
