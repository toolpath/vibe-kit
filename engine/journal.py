"""What the kit's commands note as they go, one JSON line at a time: `engine/toolpath.py` and
`fusion_run.py` each append their own timing to `timings.jsonl` beside a part's runs, and
`fusion_run.py` each status read to `<run>/fusion/status-history.jsonl`. Standard library only
(Python 3.9+). A note that cannot be written is left out: it never fails a command.
"""

from __future__ import annotations

import datetime
import json
import time
from typing import Any, Callable, Dict, Optional

TIMINGS = "timings.jsonl"


def stamp(at: Optional[float] = None) -> str:
    """`at` (seconds since the epoch; now by default) as local ISO time, to the second."""
    return datetime.datetime.fromtimestamp(time.time() if at is None else at).astimezone().isoformat(timespec="seconds")


def append(path: Optional[str], line: Dict[str, Any]) -> None:
    """`line` appended to `path` as one JSON line; nothing where there is no path or its folder."""
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
    except (OSError, TypeError, ValueError):
        pass


def timed(path: Optional[str], command: str, run: Callable[[], int]) -> int:
    """`run()`'s exit code, its `{command, started, seconds, ok}` appended to `path` however it ends."""
    started, clock, ok = stamp(), time.monotonic(), False
    try:
        code = run()
        ok = code == 0
        return code
    finally:
        append(path, {"command": command, "started": started, "seconds": round(time.monotonic() - clock, 1), "ok": ok})
