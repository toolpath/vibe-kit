"""Run the loader in Fusion from outside it, through whichever server Fusion has (`fusion_transport.py`),
standard library only.

    python3 fusion_run.py load <run dir> [--name NAME] [--part PATH] [--local-copy [COMPONENT]]
                               [--setups FILE.json] [--library LIB.json] [--hold SETUPS:DIRECTION ...]
    python3 fusion_run.py check <run dir> [--timeout SECONDS]
    python3 fusion_run.py generate <run dir> [--timeout SECONDS]
    python3 fusion_run.py wait <run dir> [--timeout SECONDS]
    python3 fusion_run.py look [--out FILE]
    python3 fusion_run.py mark [--unmark] [--setup NAME ...] [--operation SETUP OPERATION ...]
    python3 fusion_run.py export-step OUT.step [--part "Occurrence:1/Body"]
    python3 fusion_run.py library "NAME or cloud://... URL" --out LIB.json
    python3 fusion_run.py which
    python3 fusion_run.py script FILE [--read-only]

`load` is step 1 of the skill as one command: the run's export into the open document
(`loader.load`), waiting for its result file however long the import takes, and printing the
summary, the setups and any error. `check` is the whole round after a load, in one command: wait for generation, apply the known fix
to each operation Fusion flags (`tp_import/fixes.py`), wait again, put back any fix that did not
help, and print what is clean, fixed and left. `generate` generates one setup at a time, in the
document's order, printing a line as each finishes; `wait` returns once nothing is
generating. The waiting happens here, never inside Fusion. Every status read is appended to
`<run>/fusion/status-history.jsonl`, and each command with a run its timing to `timings.jsonl`
beside the part's runs (`engine/journal.py`). Each command prints JSON on stdout (`generate` a
line per setup, then one), `{"error": ...}` with a non-zero exit on failure; progress goes to stderr.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shlex
import shutil
import sys
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

if __name__ == "__main__":
    sys.dont_write_bytecode = True  # no __pycache__ in the kit, which may be a plugin's cache
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from engine import journal  # noqa: E402
from fusion_transport import Fusion, Outcome  # noqa: E402
from kit_facts import LOAD_S, loader_script  # noqa: E402,F401  (re-exported for the kit's callers)
from tp_import import fixes, plan, stated  # noqa: E402

POLL_S = 5
WAIT_S = 600  # a command's own timeout, across the transport's per-call one
SENDS = 3  # times a read-only call is sent when Fusion does not answer it
NOTE_S = 30  # how often a wait for a write call's result says so on stderr
HISTORY = "status-history.jsonl"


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


def written(path: str, before: Optional[Tuple[int, int]], wait_s: float, name: str) -> bool:
    """Whether `path` is `rewritten` within `wait_s`, saying every NOTE_S on stderr that the loader's
    `name` call is being waited for. It watches the file, never Fusion."""
    start = time.monotonic()
    said = 0
    while not rewritten(path, before):
        waited = time.monotonic() - start
        if waited >= wait_s:
            return False
        if waited >= said + NOTE_S:
            said += NOTE_S
            print(f"Fusion has not answered {name}; watching for its result ({said} s so far)", file=sys.stderr)
        time.sleep(POLL_S)
    return True


def recorded(outcome: Outcome, name: str, read_only: bool, result: Optional[str]) -> None:
    """Note a transport failure on stderr and in `transport-errors.jsonl` beside `result`; never raises."""
    print(f"transport: {outcome.backend} {name} {outcome.error} (sent={outcome.unanswered})", file=sys.stderr)
    journal.append(os.path.join(os.path.dirname(result), "transport-errors.jsonl") if result else None,
                   {"at": journal.stamp(), "call": name, "backend": outcome.backend, "error": outcome.error,
                    "unanswered": outcome.unanswered, "readOnly": read_only})


def loader_call(fusion: Fusion, expression: str, read_only: bool = False, result: Optional[str] = None,
                wait_s: float = 0) -> None:
    """Run `loader.<expression>` in Fusion. The loader writes its result to the path it is
    given, which is read from disk; this only tells whether the call went through. A `result`
    file counts only if this call wrote it: one there before is left in place and not trusted.
    When Fusion does not answer, a write call is not sent again: the `result` file is watched for
    up to `wait_s`. A read-only call is harmless to repeat: after one POLL_S without a result it is
    sent again, up to SENDS times in all."""
    script = loader_script(expression)
    name = expression.split("(", 1)[0]
    before = state(result)
    for _ in range(SENDS if read_only else 1):
        outcome = fusion.run(script, read_only)
        if outcome.ok:
            if result and not rewritten(result, before):
                raise Failed(f"Fusion reported success but wrote no result; the output was: {outcome.text}"[:2000])
            return
        if outcome.error:
            recorded(outcome, name, read_only, result)
        if not outcome.unanswered:
            raise Failed(outcome.text[:2000])
        if not read_only:
            if result and written(result, before, wait_s, name):
                return
            raise Failed(outcome.text[:2000])
        time.sleep(POLL_S)
        if result and rewritten(result, before):
            return
    raise Failed(f"{outcome.text[:2000]} (asked {SENDS} times)")


def read(path: str) -> Dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def fusion_file(run_dir: str, name: str = "status.json") -> str:
    """A loader result's path in the run's `fusion` folder."""
    return os.path.join(os.path.abspath(run_dir), "fusion", name)


def generating(rows: List[Dict[str, Any]]) -> List[str]:
    """The operations of `loader.status` rows still generating, as `fixes.key` names them."""
    return [fixes.key(r) for r in rows if r.get("isGenerating")]


def tally(rows: List[Dict[str, Any]]) -> Dict[str, int]:
    """`loader.status` rows counted: the operations the kit reports on (`fixes.counted`), those
    generating, those it has a warning or error for, and those done with no toolpath."""
    made = [r for r in rows if fixes.counted(r)]
    return {"generating": sum(1 for r in rows if r.get("isGenerating")),
            "warnings": sum(1 for r in made if r.get("hasWarning") or r.get("hasError")),
            "noToolpath": sum(1 for r in made if not r.get("isGenerating") and not r.get("hasToolpath")),
            "operations": len(made)}


def read_status(fusion: Fusion, status_path: str, deadline: float) -> List[Dict[str, Any]]:
    """Each operation's state, read once, and its `tally` appended to `status-history.jsonl` beside it."""
    loader_call(fusion, f"status({status_path!r})", read_only=True, result=status_path,
                wait_s=max(0.0, deadline - time.monotonic()))
    rows = read(status_path)["operations"]
    journal.append(os.path.join(os.path.dirname(status_path), HISTORY), {"at": journal.stamp(), **tally(rows)})
    return rows


def wait(fusion: Fusion, status_path: str, deadline: float, setup: Optional[str] = None) -> List[Dict[str, Any]]:
    """Each operation's state once nothing is generating, or as it stands at `deadline`. With
    `setup`, one just started: once none of its operations is generating and a read showed some
    generating, or two reads in a row, `POLL_S` apart, showed none (Fusion may not have begun)."""
    seen, idle = False, 0
    while True:
        rows = read_status(fusion, status_path, deadline)
        busy = [r for r in rows if r.get("isGenerating") and setup in (None, r.get("setup"))]
        seen, idle = seen or bool(busy), 0 if busy else idle + 1
        if (not busy and (setup is None or seen or idle >= 2)) or time.monotonic() > deadline:
            return rows
        print(f"{len(busy)} of {len(rows)} operations generating", file=sys.stderr)
        time.sleep(POLL_S)


def generation_order(rows: List[Dict[str, Any]]) -> List[str]:
    """The setups with operations to generate, in the document's order: each after the first cuts
    from the stock the one before leaves, so a later toolpath generated first would be out of date."""
    return list(dict.fromkeys(r["setup"] for r in rows if fixes.generates(r)))


def generate(run_dir: str, timeout: float, fusion: Fusion, emit: Callable[[Dict[str, Any]], None]) -> Dict[str, Any]:
    """Generates one setup at a time, in `generation_order`: starts it (`loader.start_generation`),
    `wait`s for its operations, and `emit`s `{setup, operations, seconds, warnings, noToolpath}`;
    a setup where nothing could be started (protected since the status read) is not waited for,
    and says `"started": 0`. Returns the summary; once the time is up, an `error`, what `finished`
    and what is `notStarted`, the setup generating then named, no setup started after the time is up."""
    status_path, started_path = fusion_file(run_dir), fusion_file(run_dir, "generate.json")
    began = time.monotonic()
    deadline = began + timeout
    rows = read_status(fusion, status_path, deadline)
    order = generation_order(rows)
    done: List[Dict[str, Any]] = []
    for k, setup in enumerate(order):
        finished = [line["setup"] for line in done]
        start = time.monotonic()
        if start > deadline:
            return {"error": f"time ran out before {setup!r} was started", "finished": finished,
                    "notStarted": order[k:]}
        started = loader_result(fusion, f"start_generation({setup!r}, {started_path!r})", started_path, False,
                                deadline - start)["started"]
        if started:
            rows = wait(fusion, status_path, deadline, setup)
        mine = [r for r in rows if r.get("setup") == setup]
        busy = generating(mine)
        if busy:
            return {"error": f"time ran out: setup {setup!r} has been generating for "
                             f"{time.monotonic() - start:.0f} s and is not finished",
                    "setup": setup, "stillGenerating": busy, "finished": finished, "notStarted": order[k + 1:]}
        count = tally(mine)
        line = {"setup": setup, "operations": count["operations"], "seconds": round(time.monotonic() - start, 1),
                "warnings": count["warnings"], "noToolpath": count["noToolpath"], **({} if started else {"started": 0})}
        done.append(line)
        emit(line)
    return {"setups": len(done), "operations": sum(line["operations"] for line in done),
            "seconds": round(time.monotonic() - began, 1), "warnings": sum(line["warnings"] for line in done),
            "noToolpath": sum(line["noToolpath"] for line in done)}


def wait_idle(run_dir: str, timeout: float, fusion: Fusion) -> Dict[str, Any]:
    """`{generating: 0, seconds}` once nothing is generating; at `timeout`, an `error` and what still is."""
    began = time.monotonic()
    busy = generating(wait(fusion, fusion_file(run_dir), began + timeout))
    if busy:
        return {"error": f"still generating after {timeout:.0f} s", "generating": len(busy), "stillGenerating": busy}
    return {"generating": 0, "seconds": round(time.monotonic() - began, 1)}


def check(run_dir: str, timeout: float, fusion: Optional[Fusion] = None) -> Dict[str, Any]:
    fusion = fusion or Fusion()
    status_path, fixes_path = fusion_file(run_dir), fusion_file(run_dir, "fixes.json")
    # The loader holds it against the active document's, its version suffix aside (`expect_document`).
    document = read(fusion_file(run_dir, "import.json")).get("document")
    deadline = time.monotonic() + timeout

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


def mark(fusion: Fusion, setups: Optional[List[str]], operations: Optional[List[List[str]]], unmark: bool = False,
         wait_s: float = WAIT_S) -> Dict[str, Any]:
    """`loader.mark_made` (with `unmark`, `loader.unmark`) of the setups and the `[setup, operation]`
    pairs named, passed as given, its result in a folder of its own, removed after."""
    if not setups and not operations:
        raise ValueError("name what to mark: --setup NAME or --operation SETUP OPERATION")
    call = "unmark" if unmark else "mark_made"
    folder = tempfile.mkdtemp(prefix="toolpath-mark-")
    try:
        result = os.path.join(folder, "fusion-mark.json")
        pairs = [list(o) for o in operations] if operations else None
        return loader_result(fusion, f"{call}({result!r}, setups={setups or None!r}, operations={pairs!r})",
                             result, False, wait_s)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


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


def parse_hold(text: str) -> Dict[str, Any]:
    """`--hold SETUPS[:DIRECTION]` as `loader.load`'s `holds` take one: "1,2,3,4:0,1,0" is
    `{"setups": [1, 2, 3, 4], "direction": [0.0, 1.0, 0.0]}`, "1,2" one with no direction. A
    direction is made unit length; one of no length is refused."""
    members, _, direction = text.partition(":")
    try:
        hold = {"setups": [int(s) for s in members.split(",")],
                "direction": [float(c) for c in direction.split(",")] if direction.strip() else None}
    except ValueError:
        hold = None
    if hold is None or (hold["direction"] is not None and len(hold["direction"]) != 3):
        raise ValueError(f"--hold {text!r} is not SETUPS:DIRECTION, as 1,2,3,4:0,1,0 (plan setup indices from 0, "
                         "then the Fusion setup's Z), or SETUPS alone")
    if hold["direction"] is not None:
        length = math.hypot(*hold["direction"])
        if not length or not math.isfinite(length):
            raise ValueError(f"--hold {text!r}: the direction has no length")
        hold["direction"] = [c / length for c in hold["direction"]]
    return hold


def read_setups(path: str, job_setups: List[Dict[str, Any]], holds: Optional[List[Dict[str, Any]]]) -> List[Any]:
    """The `--setups` file's list, checked as the loader checks it (`stated.check`)."""
    try:
        with open(path, encoding="utf-8") as f:
            entries = json.load(f)
    except OSError as e:
        raise ValueError(f"--setups: {e}") from e
    except ValueError as e:
        raise ValueError(f"--setups: {path} is not JSON: {e}") from e
    stated.check(entries, job_setups, holds)
    return entries


def compact(result: Dict[str, Any], path: str) -> Dict[str, Any]:
    """A load's result as the command prints it: the importer's summary as a row per setup (its
    `operations` those the kit reports on, `fixes.counted`, as `check` counts them), and where the whole result is; the
    rest, `cleared` and `removedOwn` among it, as the loader wrote it."""
    out = {k: v for k, v in result.items() if k != "summary"}
    rows = []
    for row in result.get("summary") or []:
        ops = [op for p in row["passes"] for op in p["operations"]]
        line = {"setup": row["setup"], "fusionSetup": row.get("fusion_setup"), "passes": len(row["passes"]),
                "operations": sum(1 for op in ops if fixes.counted(op)),
                "notes": sum(1 for op in ops if op.get("strategy") == "manual")}
        for key in ("failed", "unmapped"):
            count = sum(1 for p in row["passes"] if key in p)
            if count:
                line[key] = count
        if row.get("error"):
            line["error"] = row["error"]
        rows.append(line)
    if "summary" in result:
        out["summary"] = rows
    notes = [row["frameNote"] for row in result.get("setups") or [] if row.get("frameNote")]
    if notes:
        out["frameNotes"] = notes
    return {**out, "result": path}


def load(fusion: Fusion, run_dir: str, name: Optional[str] = None, part: Optional[str] = None,
         local_copy: Any = None, setups: Optional[str] = None, library: Optional[str] = None,
         holds: Optional[List[str]] = None, wait_s: float = LOAD_S) -> Dict[str, Any]:
    """`loader.load` of the run folder's export, its result in `<run>/fusion/import.json`; named
    "<part> run-N" from the folders unless `name` is given. The holds and the setups file are
    checked here first, against the export, as the loader checks them."""
    run_dir = os.path.abspath(run_dir)
    export = os.path.join(run_dir, "cam-export.zip")
    if not os.path.isfile(export):
        raise ValueError(f"no cam-export.zip in {run_dir}: pass a run folder the toolpath-plan skill made")
    job_setups = plan.Plan(export).job["setups"]
    held = [parse_hold(h) for h in holds] if holds else None
    entries = read_setups(os.path.abspath(setups), job_setups, held) if setups else None
    if held:
        plan.check_holds(held, job_setups)
    name = name or f"{os.path.basename(os.path.dirname(run_dir))} {os.path.basename(run_dir)}"
    result = os.path.join(run_dir, "fusion", "import.json")
    progress = os.path.join(run_dir, "fusion", "progress.json")
    library = os.path.abspath(library) if library else None
    before = state(progress)
    try:
        loader_call(fusion, f"load({export!r}, {name!r}, {result!r}, holds={held!r}, library={library!r}, "
                            f"part={part!r}, local_copy={local_copy!r}, setups={entries!r})", result=result,
                    wait_s=wait_s)
    except Failed as e:
        try:
            last = read(progress) if rewritten(progress, before) else None
        except (OSError, ValueError):
            last = None
        if last is None:
            raise
        raise Failed(f"{e} The load's last progress: {json.dumps(last, ensure_ascii=False)}") from e
    value = compact(read(result), result)
    if value.get("error"):
        raise Refused(value)
    return value


def script(fusion: Fusion, path: str, read_only: bool) -> Dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        outcome = fusion.run(f.read(), read_only)
    if not outcome.ok:
        raise Failed(outcome.text)
    return {"backend": outcome.backend, "output": outcome.text}


def main(argv: Optional[List[str]] = None, fusion: Optional[Fusion] = None) -> int:
    parser = argparse.ArgumentParser(prog="fusion_run.py", description="Run the loader in Fusion from outside it.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help in (("check", "wait for generation, fix what Fusion flags, report"),
                       ("generate", "generate one setup at a time, in order, a line for each"),
                       ("wait", "return once nothing is generating")):
        c = sub.add_parser(name, help=help)
        c.add_argument("run_dir")
        c.add_argument("--timeout", type=float, default=WAIT_S,
                       help=f"seconds to wait for generation in all (default {WAIT_S})")

    def loader_command(name: str, help: str, timeout: float = WAIT_S) -> argparse.ArgumentParser:
        command = sub.add_parser(name, help=help)
        command.add_argument("--timeout", type=float, default=timeout,
                             help=f"seconds to wait for the result (default {timeout:.0f})")
        return command

    c = loader_command("load", "load a run's plan into the open document (step 1), waiting for it", LOAD_S)
    c.add_argument("run_dir")
    c.add_argument("--name", help="a new document's name, where one is made (default: <part> run-N)")
    c.add_argument("--part", help='the part\'s path as look prints it: "Part:1/Rail_Bottom" (default: the one part)')
    c.add_argument("--local-copy", nargs="?", const=True, default=None, metavar="COMPONENT",
                   help='program a copy of a linked part, in a new "Toolpath part" component or the occurrence named')
    c.add_argument("--setups", help="a JSON file: the setups to put the plan into (tp_import/stated.py)")
    c.add_argument("--library", help="a tool library JSON file the library command wrote")
    c.add_argument("--hold", action="append", metavar="SETUPS:DIRECTION",
                   help="plan setups to hold as one Fusion setup, as 1,2,3,4:0,1,0 (repeatable)")

    c = loader_command("look", "one read of the open document: components, bodies, setups, stock and fixtures")
    c.add_argument("--out", default="fusion-look.json", help="result file (default ./fusion-look.json)")
    c = loader_command("mark", "mark setups or operations you made as the kit's, so the next load replaces them")
    c.add_argument("--setup", action="append", metavar="NAME", help="a setup to mark: the next load replaces it whole "
                                                                   "(repeatable)")
    c.add_argument("--operation", action="append", nargs=2, metavar=("SETUP", "OPERATION"),
                   help="an operation to mark, by its setup's name and its own (repeatable)")
    c.add_argument("--unmark", action="store_true", help="take an agent's mark off instead")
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
    run = getattr(args, "run_dir", None)
    timings = os.path.join(os.path.dirname(os.path.abspath(run)), journal.TIMINGS) if run else None
    return journal.timed(timings, args.command, lambda: command(args, fusion or Fusion()))


def command(args: argparse.Namespace, fusion: Fusion) -> int:
    failed = True
    try:
        if args.command == "check":
            value = check(args.run_dir, args.timeout, fusion)
        elif args.command == "generate":
            value = generate(args.run_dir, args.timeout, fusion,
                             lambda line: print(json.dumps(line, ensure_ascii=False, separators=(",", ":")), flush=True))
        elif args.command == "wait":
            value = wait_idle(args.run_dir, args.timeout, fusion)
        elif args.command == "load":
            value = load(fusion, args.run_dir, args.name, args.part, args.local_copy, args.setups, args.library,
                         args.hold, args.timeout)
        elif args.command == "look":
            value = look(fusion, args.out, args.timeout)
        elif args.command == "mark":
            value = mark(fusion, args.setup, args.operation, args.unmark, args.timeout)
        elif args.command == "export-step":
            value = export_step(fusion, args.out, args.part, args.timeout)
        elif args.command == "library":
            value = library(fusion, args.name, args.out, args.timeout)
        elif args.command == "which":
            value = {"server": fusion.describe()}
        else:
            value = script(fusion, args.file, args.read_only)
        failed = "error" in value
    except Refused as e:
        value = e.result
    except (Failed, OSError, ValueError) as e:  # a NotConnected is an OSError
        value = {"error": str(e)}
    print(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
