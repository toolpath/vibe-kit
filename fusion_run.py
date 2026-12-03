"""Run the loader in Fusion from outside it, through whichever server Fusion has (`fusion_transport.py`),
standard library only.

    python3 fusion_run.py check <run dir> [--timeout SECONDS]
    python3 fusion_run.py look [--out FILE]
    python3 fusion_run.py export-step OUT.step [--part "Occurrence:1/Body"]
    python3 fusion_run.py library "NAME or cloud://... URL" --out LIB.json
    python3 fusion_run.py which
    python3 fusion_run.py script FILE [--read-only]

`check` is the whole round after a load, in one command: wait for generation, apply the known fix
to each operation Fusion flags (`tp_import/fixes.py`), wait again, put back any fix that did not
help, and print what is clean, fixed and left. The waiting happens here, never inside Fusion.
The other commands print one JSON object each, `{"error": ...}` with a non-zero exit on failure.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from fusion_transport import Fusion  # noqa: E402
from tp_import import fixes  # noqa: E402

POLL_S = 5
WAIT_S = 600  # a command's own timeout, across the transport's per-call one


class Failed(Exception):
    """A loader call Fusion did not carry out, with what it said."""


class Refused(Failed):
    """A loader step that ran and refused: its result, `error` and any details (such as `choices`)."""

    def __init__(self, result: Dict[str, Any]) -> None:
        super().__init__(result["error"])
        self.result = result


def state(path: Optional[str]) -> Optional[Tuple[int, int]]:
    """A file's modification time and size, to tell later whether it was written; None if missing."""
    try:
        stat = os.stat(path) if path else None
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size) if stat else None


def rewritten(path: str, before: Optional[Tuple[int, int]]) -> bool:
    """Whether `path` was written since its `state` was `before`, and holds whole JSON."""
    now = state(path)
    if now is None or now == before:
        return False
    try:
        read(path)
        return True
    except ValueError:
        return False  # still being written


def written(path: str, before: Optional[Tuple[int, int]], wait_s: float) -> bool:
    """Whether `path` is `rewritten` within `wait_s`. It watches the file, never Fusion."""
    deadline = time.monotonic() + wait_s
    while not rewritten(path, before):
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_S)
    return True


def loader_call(fusion: Fusion, expression: str, read_only: bool = False, result: Optional[str] = None,
                wait_s: float = 0) -> None:
    """Run `loader.<expression>` in Fusion, once. The loader writes its result to the path it is
    given, which is read from disk; this only tells whether the call went through. A `result`
    file counts only if this call wrote it: one there before is left in place and not trusted.
    When Fusion does not answer in time, the call is not sent again: the `result` file is watched
    for up to `wait_s`."""
    script = (
        "import importlib.util\n\n"
        "def run(_context):\n"
        f"    spec = importlib.util.spec_from_file_location('loader', {os.path.join(HERE, 'loader.py')!r})\n"
        "    loader = importlib.util.module_from_spec(spec)\n"
        "    spec.loader.exec_module(loader)\n"
        f"    loader.{expression}\n"
    )
    before = state(result)
    outcome = fusion.run(script, read_only)
    if outcome.ok:
        if result and not rewritten(result, before):
            raise Failed(f"Fusion reported success but wrote no result; the output was: {outcome.text}"[:2000])
        return
    if outcome.unanswered and result and written(result, before, wait_s):
        return
    raise Failed(outcome.text[:2000])


def read(path: str) -> Dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def wait(fusion: Fusion, status_path: str, deadline: float) -> List[Dict[str, Any]]:
    """Each operation's state once nothing is generating, or as it stands at `deadline`."""
    while True:
        loader_call(fusion, f"status({status_path!r})", read_only=True, result=status_path,
                    wait_s=max(0.0, deadline - time.monotonic()))
        rows = read(status_path)["operations"]
        busy = [r for r in rows if r.get("isGenerating")]
        if not busy or time.monotonic() > deadline:
            return rows
        print(f"{len(busy)} of {len(rows)} operations generating", file=sys.stderr)
        time.sleep(POLL_S)


def check(run_dir: str, timeout: float, fusion: Optional[Fusion] = None) -> Dict[str, Any]:
    fusion = fusion or Fusion()
    folder = os.path.join(os.path.abspath(run_dir), "fusion")
    status_path, fixes_path = os.path.join(folder, "status.json"), os.path.join(folder, "fixes.json")
    document = re.sub(r" v\d+$", "", read(os.path.join(folder, "import.json")).get("document") or "")
    deadline = time.monotonic() + timeout

    def generating(rows: List[Dict[str, Any]]) -> List[str]:
        return [fixes.key(r) for r in rows if r.get("isGenerating")]

    def remaining() -> float:
        return max(0.0, deadline - time.monotonic())

    rows = wait(fusion, status_path, deadline)
    if generating(rows):
        return fixes.report(rows, [], [], generating(rows))
    loader_call(fusion, f"fix_warnings({fixes_path!r}, {document!r})", result=fixes_path, wait_s=remaining())
    kept: List[str] = []
    reverted: List[str] = []
    if read(fixes_path)["changed"]:
        rows = wait(fusion, status_path, deadline)
        if not generating(rows):
            loader_call(fusion, f"settle_fixes({fixes_path!r}, {document!r})", result=fixes_path, wait_s=remaining())
            settled = read(fixes_path)
            kept, reverted = settled["kept"], settled["reverted"]
            if reverted:
                rows = wait(fusion, status_path, deadline)
    return fixes.report(rows, kept, reverted, generating(rows))


def loader_result(fusion: Fusion, expression: str, result: str, read_only: bool, wait_s: float) -> Dict[str, Any]:
    """The result file of one loader call; a result with an `error` as a refusal."""
    loader_call(fusion, expression, read_only, result, wait_s)
    value = read(result)
    if value.get("error"):
        raise Refused(value)
    return value


def look(fusion: Fusion, out: str, wait_s: float = WAIT_S) -> Dict[str, Any]:
    out = os.path.abspath(out)
    return loader_result(fusion, f"look({out!r})", out, True, wait_s)


def export_step(fusion: Fusion, out: str, part: Optional[str] = None, wait_s: float = WAIT_S) -> Dict[str, Any]:
    out = os.path.abspath(out)
    result = os.path.join(os.path.dirname(out), "fusion-export-step.json")
    return loader_result(fusion, f"export_step({out!r}, {result!r}, part={part!r})", result, False, wait_s)


def library(fusion: Fusion, name: str, out: str, wait_s: float = WAIT_S) -> Dict[str, Any]:
    out = os.path.abspath(out)
    result = os.path.join(os.path.dirname(out), "fusion-library.json")
    value = loader_result(fusion, f"read_library({name!r}, {out!r}, {result!r})", result, True, wait_s)
    engine = os.path.join(HERE, "engine", "toolpath.py")
    return {**value, "next": f"python3 {shlex.quote(engine)} library {shlex.quote(out)} uploads it and prints "
                             "its toolLibraryId"}


def script(fusion: Fusion, path: str, read_only: bool) -> Dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        outcome = fusion.run(f.read(), read_only)
    if not outcome.ok:
        raise Failed(outcome.text)
    return {"backend": outcome.backend, "output": outcome.text}


def main(argv: Optional[List[str]] = None, fusion: Optional[Fusion] = None) -> int:
    parser = argparse.ArgumentParser(prog="fusion_run.py", description="Run the loader in Fusion from outside it.")
    sub = parser.add_subparsers(dest="command", required=True)
    c = sub.add_parser("check", help="wait for generation, fix what Fusion flags, report")
    c.add_argument("run_dir")
    c.add_argument("--timeout", type=float, default=WAIT_S, help="seconds to wait for generation in all (default 600)")
    def loader_command(name: str, help: str) -> argparse.ArgumentParser:
        command = sub.add_parser(name, help=help)
        command.add_argument("--timeout", type=float, default=WAIT_S, help="seconds to wait for the result (default 600)")
        return command

    c = loader_command("look", "one read of the open document: components, bodies, setups, stock and fixtures")
    c.add_argument("--out", default="fusion-look.json", help="result file (default ./fusion-look.json)")
    c = loader_command("export-step", "the part as STEP, in world coordinates")
    c.add_argument("out")
    c.add_argument("--part", help='occurrence path, optionally with a body: "Part:1/Rail_Bottom" (default: the one part)')
    c = loader_command("library", "a Fusion tool library, by name or cloud:// address, as JSON")
    c.add_argument("name")
    c.add_argument("--out", required=True)
    sub.add_parser("which", help="which Fusion server the kit found")
    c = sub.add_parser("script", help="run a script file in Fusion and print its output")
    c.add_argument("file")
    c.add_argument("--read-only", action="store_true")
    args = parser.parse_args(argv)
    fusion = fusion or Fusion()

    if args.command == "check":
        try:
            print(json.dumps(check(args.run_dir, args.timeout, fusion), ensure_ascii=False))
        except Failed as e:
            print(f"error: Fusion did not run the step: {e}", file=sys.stderr)
            return 1
        except OSError as e:
            print(f"error: {e}. Is Fusion open with its MCP server on, and no dialog showing?", file=sys.stderr)
            return 1
        return 0

    failed = True
    try:
        if args.command == "look":
            value = look(fusion, args.out, args.timeout)
        elif args.command == "export-step":
            value = export_step(fusion, args.out, args.part, args.timeout)
        elif args.command == "library":
            value = library(fusion, args.name, args.out, args.timeout)
        elif args.command == "which":
            value = {"server": fusion.describe()}
        else:
            value = script(fusion, args.file, args.read_only)
        failed = False
    except Refused as e:
        value = e.result
    except (Failed, OSError, ValueError) as e:  # a NotConnected is an OSError
        value = {"error": str(e)}
    print(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
