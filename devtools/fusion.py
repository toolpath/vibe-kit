#!/usr/bin/env python3
"""Drive Fusion on the Windows host through the TpBridge add-in, one agent to an instance.

    fusion.py deploy             copy bridge/TpBridge and addin/ToolpathAddIn, with tp_import
                                 inside it, into Fusion's AddIns folder
    fusion.py sessions           the instances agents may use, and every Fusion running
    fusion.py launch [--second]  start an instance for this checkout, and claim it; with Fusion
                                 already running, only with --second and someone at the desktop,
                                 as Fusion asks there before opening another
    fusion.py claim [pid]        take a free session
    fusion.py offer <pid>        make an instance someone opened available to agents
    fusion.py release            give this checkout's session back
    fusion.py close              end this checkout's session and its Fusion, closing its open
                                 documents unsaved
    fusion.py recover [--kill] [--clear-recovery]
                                 replace this checkout's session if its Fusion has died, or with
                                 --kill, end a hung one first, as `close` does; with
                                 --clear-recovery, empty Fusion's document recovery first, whose
                                 Recovered Documents dialog takes Fusion from every job until
                                 someone answers it: what agents' instances left is deleted, the
                                 rest moved aside
    fusion.py hold | unhold      keep every agent off the host, or let them back

    fusion.py run <file.py|->    run code in this checkout's session, print stdout/result/error
    fusion.py test [file.py...]  run fusion_tests (all of them by default) in the session against
                                 the working tree's tp_import
    fusion.py push <src> <dst>   copy a file to the session (dst relative to its folder)
    fusion.py pull <src> <dst>   copy a file back from the session

Exit status is nonzero when the job raised, or a test failed. A checkout's session is in
`.fusion-session`, or in `FUSION_SESSION` (`<pid>:<token>`), so each worktree holds its own.
`FUSION_HOST` (the ssh login, `user@host`) and `FUSION_APPDATA` (the host user's
`C:/Users/<user>/AppData/Roaming`) must be set.
`bridge/TpBridge/bridge_core.py` states the protocol.
"""

import glob
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid

HOST = os.environ.get("FUSION_HOST", "")
APPDATA = os.environ.get("FUSION_APPDATA", "")
BRIDGE = f"{APPDATA}/TpBridge"
# Where Fusion keeps each user's data, its document recovery among it.
FUSION_DATA = os.environ.get("FUSION_DATA", f"{os.path.dirname(APPDATA)}/Local/Autodesk/Autodesk Fusion 360")
ADDINS = f"{APPDATA}/Autodesk/Autodesk Fusion 360/API/AddIns"
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SESSION_FILE = os.path.join(REPO, ".fusion-session")
# The keepalives end a call whose connection went away, which otherwise waits on it for many minutes.
SSH = [
    "-o", "BatchMode=yes",
    "-o", "LogLevel=ERROR",
    "-o", "ConnectTimeout=10",
    "-o", "ServerAliveInterval=10",
    "-o", "ServerAliveCountMax=3",
]  # fmt: skip

# A heartbeat this old means the add-in is not running, or Fusion has stopped altogether.
HEARTBEAT_STALE_S = 60.0
# How often a waiting client renews its lease and looks whether its Fusion is still there.
RENEW_S = 60.0
LAUNCH_WAIT_S = 300.0
KILL_WAIT_S = 30.0
# How long a Fusion has to take the job asking it to quit, and then to go, before it is killed. One
# up a few minutes went in 6.8 s, job included, twice (2706.1.17, 2026-11-12). One still starting
# up, 80 s after launch, ran Exit and stayed; it is killed, its documents closed already, and the
# next instance took jobs at once.
QUIT_JOB_S = 60.0
QUIT_WAIT_S = 20.0
# The job asking a Fusion to quit as a person would: every document closed unsaved, and then, where
# none is left, Fusion's own Exit, which runs once the job has returned, as any command a job
# executes does. A Fusion killed instead leaves its documents to recover, and the next instance
# opens on a dialog about them, taking no job until someone at the desktop answers it.
QUIT_JOB = """
import adsk.core
app = adsk.core.Application.get()
kept = [d.name for d in list(app.documents) if not d.close(False)]
if not kept:
    app.userInterface.commandDefinitions.itemById("ExitApplicationCommand").execute()
result = {"kept": kept}
"""
# What an instance reached with the eight chronicles open.
LAUNCH_MIN_FREE_GB = float(os.environ.get("FUSION_MIN_FREE_GB", 12.0))
LAUNCH_MAX_INSTANCES = 3


class SessionError(Exception):
    """Something a person or an agent has to act on, with what to do in its message."""


class SessionDead(SessionError):
    pass


def require_settings():
    """Stop, naming what to set, when the host or its user's AppData folder is not given."""
    missing = [
        f"{name} (e.g. {name}={example})"
        for name, value, example in (
            ("FUSION_HOST", HOST, "user@host"),
            ("FUSION_APPDATA", APPDATA, "C:/Users/<user>/AppData/Roaming"),
        )
        if not value
    ]
    if missing:
        raise SessionError("set " + " and ".join(missing))


def win(path):
    return path.replace("/", "\\")


def parse_tasklist(text):
    """The PIDs in `tasklist /fo csv /nh`'s output, which is a sentence when there are none."""
    pids = set()
    for line in text.splitlines():
        fields = line.strip().strip('"').split('","')
        if len(fields) >= 2 and fields[1].isdigit():
            pids.add(int(fields[1]))
    return pids


class Ssh:
    """The host, through cmd.exe. `None` from a read means it could not be read, which over this
    link can mean only that the connection dropped. A step that must happen raises `SessionError`
    when it did not."""

    def run(self, cmd, check=True):
        r = subprocess.run(["ssh", *SSH, HOST, cmd], capture_output=True, text=True)
        if check and r.returncode != 0:
            raise SessionError(f"cannot reach {HOST}, or `{cmd}` failed there: {r.stderr.strip()}")
        return r

    def copy(self, *args):
        r = subprocess.run(["scp", *SSH, "-q", *args], capture_output=True, text=True)
        if r.returncode != 0:
            raise SessionError(f"cannot reach {HOST}, or copying to {args[-1]} failed: {r.stderr.strip()}")

    def powershell(self, command):
        r = self.run(f'powershell -NoProfile -Command "{command}"', check=False)
        return r.stdout.strip() if r.returncode == 0 else None

    def read(self, path):
        r = self.run(f'type "{win(path)}" 2>nul', check=False)
        return r.stdout if r.returncode == 0 else None

    def write(self, path, text):
        with tempfile.NamedTemporaryFile("w", suffix=".tmp", delete=False, encoding="utf-8") as f:
            f.write(text)
        try:
            self.push(f.name, path)
        finally:
            os.remove(f.name)

    def rename(self, src, dst):
        self.run(f'move /y "{win(src)}" "{win(dst)}" >nul')

    def mkdirs(self, path):
        self.run(f'if not exist "{win(path)}" mkdir "{win(path)}"')

    def mkdir_exclusive(self, path):
        return self.run(f'mkdir "{win(path)}" 2>nul', check=False).returncode == 0

    def listdir(self, path):
        r = self.run(f'dir /b "{win(path)}" 2>nul', check=False)
        return [n.strip() for n in r.stdout.splitlines() if n.strip()]

    def touch(self, path):
        self.run(f'echo.> "{win(path)}"', check=False)

    def remove(self, path):
        self.run(f'del /q "{win(path)}" 2>nul', check=False)

    def rmtree(self, path):
        self.run(f'if exist "{win(path)}" rmdir /s /q "{win(path)}"', check=False)

    def push(self, src, dst, recursive=False):
        self.copy(*(["-r"] if recursive else []), src, f"{HOST}:{dst}")

    def pull(self, src, dst):
        self.copy(f"{HOST}:{src}", dst)

    def processes(self):
        r = self.run('tasklist /fo csv /nh /fi "imagename eq Fusion360.exe"', check=False)
        return parse_tasklist(r.stdout) if r.returncode == 0 else None

    def now(self):
        out = self.powershell("[DateTimeOffset]::UtcNow.ToUnixTimeSeconds()")
        return float(out) if out else None

    def free_gb(self):
        out = self.powershell("(Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory")
        return float(out) / 1024**2 if out else None

    def start_fusion(self):
        """Through a scheduled task, as a program started over SSH gets no desktop to draw on."""
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "start_fusion.ps1")
        self.push(script, f"{BRIDGE}/start_fusion.ps1")
        self.run(f'powershell -NoProfile -ExecutionPolicy Bypass -File "{win(BRIDGE)}\\start_fusion.ps1"')

    def kill(self, pid):
        self.run(f"taskkill /f /pid {pid}", check=False)


host = Ssh()
sleep = time.sleep


class Session:
    def __init__(self, pid, token):
        self.pid = int(pid)
        self.token = token
        self.root = session_root(pid)

    def __str__(self):
        return f"{self.pid}:{self.token}"


def session_root(pid):
    return f"{BRIDGE}/sessions/{pid}"


def load_session():
    text = os.environ.get("FUSION_SESSION")
    if not text:
        try:
            with open(SESSION_FILE) as f:
                text = f.read().strip()
        except OSError:
            text = ""
    if not text:
        raise SessionError("this checkout holds no session: run `fusion.py launch` or `fusion.py claim`")
    pid, _, token = text.partition(":")
    return Session(pid, token)


def save_session(session):
    with open(SESSION_FILE, "w") as f:
        f.write(f"{session}\n")


def forget_session():
    try:
        os.remove(SESSION_FILE)
    except OSError:
        pass


def running():
    """Every Fusion on the host, or why nothing can be said about any of them."""
    alive = host.processes()
    if alive is None:
        raise SessionError(f"cannot reach {HOST}")
    return alive


def sessions():
    """Every session on the host, with whether its Fusion is there and whether it answers."""
    alive = host.processes()
    now = host.now()
    rows = []
    for name in host.listdir(f"{BRIDGE}/sessions"):
        root = session_root(name)
        details = name.isdigit() and host.read(f"{root}/session.json")
        if not details or not details.strip():
            continue
        status = json.loads(host.read(f"{root}/status.json") or "{}")
        beat = status.get("time")
        rows.append(
            {
                "pid": int(name),
                "details": json.loads(details),
                "is_alive": alive is None or int(name) in alive,
                "is_answering": beat is not None and now is not None and now - beat < HEARTBEAT_STALE_S,
                "is_leased": bool(host.read(f"{root}/lease/token")),
                "job": status.get("job"),
            }
        )
    return rows


def claim(pid=None):
    running()
    for row in sessions():
        if pid is not None and row["pid"] != pid:
            continue
        if not row["is_alive"] or row["is_leased"]:
            continue
        root = session_root(row["pid"])
        if not host.mkdir_exclusive(f"{root}/lease"):
            continue
        session = Session(row["pid"], uuid.uuid4().hex[:12])
        host.touch(f"{root}/lease/renewed")
        host.write(f"{root}/lease/token", session.token + "\n")
        save_session(session)
        return session
    raise SessionError(
        f"no free session{'' if pid is None else f' for {pid}'}: see `fusion.py sessions`, or `fusion.py launch`"
    )


def release():
    session = load_session()
    running()
    if (host.read(f"{session.root}/lease/token") or "").strip() == session.token:
        host.rmtree(f"{session.root}/lease")
    forget_session()


def offer(pid):
    if pid not in running():
        raise SessionError(f"no Fusion is running as {pid}")
    host.mkdirs(f"{BRIDGE}/offers")
    host.touch(f"{BRIDGE}/offers/{pid}")


def prune():
    """Removes the sessions whose Fusion is gone. Nothing can be told apart if the host cannot
    be asked, so then it removes nothing."""
    alive = host.processes()
    if alive is None:
        return
    for name in host.listdir(f"{BRIDGE}/sessions"):
        if name.isdigit() and int(name) not in alive:
            host.rmtree(session_root(name))


def launch(agent=None, min_free_gb=LAUNCH_MIN_FREE_GB, max_instances=LAUNCH_MAX_INSTANCES, second=False):
    """Starts an instance for this checkout and claims it, once there is room for one.

    With Fusion already running, even stuck on its way out, a new instance stops at Fusion's own
    "Multiple instances are not supported" dialog until someone answers it on the desktop, so it
    is started only for someone there to do that, with `second`.
    """
    if host.read(f"{BRIDGE}/hold") is not None:
        raise SessionError("the host is on hold: `fusion.py unhold` when it is free")
    prune()
    alive = running()
    if alive and not second:
        raise SessionError(
            f"Fusion is already running as {', '.join(map(str, sorted(alive)))}, so a new instance would stop at "
            "its \"Multiple instances are not supported\" dialog: close that, or `launch --second` with someone at "
            "the desktop to click Launch"
        )
    if len(alive) >= max_instances:
        raise SessionError(f"{len(alive)} Fusion instances are running, at most {max_instances} are wanted")
    free = host.free_gb()
    if free is not None and free < min_free_gb:
        raise SessionError(f"{free:.1f} GB free on the host, {min_free_gb:.0f} GB wanted for another instance")
    ticket = uuid.uuid4().hex[:12]
    host.mkdirs(f"{BRIDGE}/tickets")
    path = f"{BRIDGE}/tickets/{ticket}"
    host.write(path + ".part", json.dumps({"agent": agent or os.path.basename(REPO)}))
    host.rename(path + ".part", path + ".json")
    host.start_fusion()
    deadline = time.time() + LAUNCH_WAIT_S
    while time.time() < deadline:
        for row in sessions():
            if row["details"].get("ticket") == ticket:
                return claim(row["pid"])
        sleep(5)
    host.remove(path + ".json")
    stalled = sorted((host.processes() or set()) - alive)
    raise SessionError(
        f"no instance took the ticket within {LAUNCH_WAIT_S:.0f} s, and "
        + (f"{', '.join(map(str, stalled))} started and stalled" if stalled else "none started")
        + ": Fusion may be waiting at a sign-in or a dialog, or TpBridge may not be deployed. "
        "An instance that comes up after all takes no ticket: `offer` it, then `claim` it"
    )


def end(pid):
    """Ends this checkout's Fusion, and returns once it is gone: asked to quit (`QUIT_JOB`), and
    killed where it cannot be asked, keeps a document, or does not go."""
    if asked_to_quit() and is_gone_within(pid, QUIT_WAIT_S):
        return
    host.kill(pid)
    if not is_gone_within(pid, KILL_WAIT_S):
        raise SessionError(f"session {pid} did not end within {KILL_WAIT_S:.0f} s of being killed")


def asked_to_quit():
    """Whether this checkout's Fusion closed every document and was asked to quit."""
    try:
        reply = run(QUIT_JOB, timeout_s=QUIT_JOB_S)
    except (SessionError, TimeoutError):
        return False
    return reply["ok"] and not reply["result"]["kept"]


def is_gone_within(pid, wait_s):
    deadline = time.time() + wait_s
    while pid in running():
        if time.time() >= deadline:
            return False
        sleep(1)
    return True


def close():
    session = load_session()
    if session.pid in running():
        # Only a session this checkout holds, which can never be someone's own instance.
        if (host.read(f"{session.root}/lease/token") or "").strip() != session.token:
            raise SessionError(f"session {session.pid} is no longer this checkout's")
        end(session.pid)
    forget_session()
    prune()


def recover(kill=False, clear_recovery=False):
    session = load_session()
    if not kill and session.pid in running():
        raise SessionError(f"session {session.pid} is still running: `recover --kill` ends it")
    close()
    if clear_recovery:
        for line in clear_recovered_documents():
            print(line)
    return launch()


def recovery_stores():
    """Each Fusion user's document recovery folder that has an index: `CrashRecovery` beside
    their logs, whose `AutoSavedFileList.xml` lists what the Recovered Documents dialog offers."""
    stores = []
    for user in host.listdir(FUSION_DATA):
        store = f"{FUSION_DATA}/{user}/CrashRecovery"
        if "AutoSavedFileList.xml" in host.listdir(store):
            stores.append(store)
    return stores


def recovered_documents(index):
    """The documents a recovery index lists: `{id, name, pid, saved}`, `pid` the Fusion that saved
    it and `id` its backup's name, `<id>.backup`. Fusion writes the index as UTF-16 XML."""
    return [
        {"id": m.group(1), "name": attrs.get("Name", "?"), "pid": int(attrs.get("Fusion_PID") or -1), "saved": attrs.get("SavedTime")}
        for m in re.finditer(r"<ID_([0-9a-f]+)\s([^>]*)>", index)
        for attrs in [dict(re.findall(r'(\w+)="([^"]*)"', m.group(2)))]
    ]


def agent_pids():
    """The PIDs whose latest instance an agent launched, as their bridges marked them."""
    return {int(n[: -len(".json")]) for n in host.listdir(f"{BRIDGE}/agents") if n[: -len(".json")].isdigit()}


def clear_recovered_documents():
    """Empty every store of Fusion's document recovery, with no Fusion running: delete what
    agents' instances saved, and move the rest aside, with the index, into a folder beside the
    store, to move back with Fusion closed. Returns what it did, a line each."""
    alive = running()
    if alive:
        raise SessionError(
            f"Fusion is running as {', '.join(map(str, sorted(alive)))}: document recovery is every instance's, "
            "so it is cleared only with none running"
        )
    agents = agent_pids()
    lines = []
    for store in recovery_stores():
        index = host.read(f"{store}/AutoSavedFileList.xml")
        if index is None:
            raise SessionError(f"cannot read {store}/AutoSavedFileList.xml")
        documents = recovered_documents(index)
        kept = [d for d in documents if d["pid"] not in agents]
        listed = {f"{d['id']}.backup" for d in documents}
        # Backups the index does not list are no agent's to tell: aside too.
        strays = [n for n in host.listdir(store) if n.endswith(".backup") and n not in listed]
        for d in documents:
            if d["pid"] in agents:
                host.remove(f"{store}/{d['id']}.backup")
                lines.append(f"deleted {d['name']}, saved by agent instance {d['pid']} at {d['saved']}")
        if kept or strays:
            # The index goes with them as it is, UTF-16 and all, so moving the folder's files back
            # restores the list; the entries deleted above Fusion then finds no backup for.
            aside = f"{store}.aside-{time.strftime('%Y%m%d-%H%M%S')}"
            host.mkdirs(aside)
            for name in [f"{d['id']}.backup" for d in kept] + strays + ["AutoSavedFileList.xml"]:
                host.rename(f"{store}/{name}", f"{aside}/{name}")
            names = ", ".join(d["name"] for d in kept) + (f" and {len(strays)} unlisted backups" if strays else "")
            lines.append(f"moved aside to {aside}: {names}")
        else:
            host.remove(f"{store}/AutoSavedFileList.xml")
    return lines


def is_job_gone(session, job):
    """Whether the host has a job neither waiting nor running, and no reply from it."""
    status = host.read(f"{session.root}/status.json")
    if not status or not status.strip() or json.loads(status).get("job") == job:
        return False
    if any(name.startswith(job) for name in host.listdir(f"{session.root}/inbox")):
        return False
    return host.read(f"{session.root}/outbox/{job}.json") is None


# The packages a job imports from its session's lib folder, as `push_lib` left them.
LIB = (os.path.join("addin", "ToolpathAddIn", "tp_import"), "fusion_tests")


def push_lib():
    """Replace the session's copies of `LIB`, which `IMPORT_LIB` makes a job import."""
    for package in LIB:
        clear(f"lib/{os.path.basename(package)}")
        push(os.path.join(REPO, package), "lib/", recursive=True)


# A job's opening: `LIB` imported afresh, so an edit is live without restarting Fusion.
IMPORT_LIB = """
import os, sys
lib = os.path.join(session_root, "lib")
if lib not in sys.path:
    sys.path.insert(0, lib)
for m in [m for m in list(sys.modules) if m.split(".")[0] in ("tp_import", "fusion_tests")]:
    del sys.modules[m]
import tp_import
"""


def test_job(path):
    """A job running the test file at `path`, whose result is `{passed, log}`."""
    name = os.path.basename(path)
    with open(path, encoding="utf-8") as f:
        source = f.read()
    return IMPORT_LIB + f"""
import io, types, unittest
module = types.ModuleType({os.path.splitext(name)[0]!r})
exec(compile({source!r}, {name!r}, "exec"), module.__dict__)
log = io.StringIO()
outcome = unittest.TextTestRunner(stream=log, verbosity=2).run(unittest.defaultTestLoader.loadTestsFromModule(module))
result = {{"passed": outcome.wasSuccessful(), "log": log.getvalue()}}
"""


def test(paths):
    """Run each test file in Fusion; returns whether every test passed."""
    push_lib()
    passed = True
    for path in paths or sorted(glob.glob(os.path.join(REPO, "fusion_tests", "test_*.py"))):
        reply = run(test_job(path))
        if reply["stdout"]:
            print(reply["stdout"], end="")
        if not reply["ok"]:
            print(reply["error"], file=sys.stderr)
            passed = False
            continue
        print(reply["result"]["log"], end="")
        passed = passed and reply["result"]["passed"]
    return passed


def run(code, timeout_s=600):
    """Runs a job in this checkout's session and returns its reply, however long the host stays
    out of reach once the job is in. A Fusion that dies, or a job the host has lost, is reported
    within a minute or two rather than at the deadline."""
    session = load_session()
    job = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
    host.write(f"{session.root}/inbox/{job}.part", code)
    host.rename(f"{session.root}/inbox/{job}.part", f"{session.root}/inbox/{job}.{session.token}.py")
    out = f"{session.root}/outbox/{job}.json"
    deadline = time.time() + timeout_s
    renewed = time.time()
    delay = 0.3
    was_gone = False
    while time.time() < deadline:
        text = host.read(out)
        if text and text.strip():
            host.remove(out)
            return json.loads(text)
        if time.time() - renewed >= RENEW_S:
            renewed = time.time()
            host.touch(f"{session.root}/lease/renewed")
            alive = host.processes()
            if alive is not None and session.pid not in alive:
                raise SessionDead(f"session {session.pid}'s Fusion died during job {job}: `fusion.py recover` replaces it")
            # Seen twice, as a job just being taken is for a moment in neither place.
            is_gone = is_job_gone(session, job)
            if is_gone and was_gone:
                raise SessionError(f"session {session.pid} took job {job} and no reply will come: run it again")
            was_gone = is_gone
        sleep(delay)
        delay = min(delay * 1.5, 3)
    if any(name.startswith(job) for name in host.listdir(f"{session.root}/inbox")):
        raise TimeoutError(
            f"session {session.pid} never took job {job}, though its bridge is up: Fusion is likely waiting at a "
            "dialog, as the Recovered Documents one at startup: `fusion.py recover --kill --clear-recovery`"
        )
    raise TimeoutError(f"no reply for job {job} from session {session.pid}: see `fusion.py sessions`")


def push(src, dst, recursive=False):
    host.push(src, f"{load_session().root}/{dst}", recursive=recursive)


def pull(src, dst):
    host.pull(f"{load_session().root}/{src}", dst)


def clear(path):
    host.rmtree(f"{load_session().root}/{path}")


def deploy():
    win_addins = win(ADDINS)
    host.run(f'if not exist "{win_addins}" mkdir "{win_addins}"')
    host.push(os.path.join(REPO, "bridge", "TpBridge"), f"{ADDINS}/", recursive=True)
    # The importer is replaced whole, so a module deleted here does not linger there.
    host.run(f'if exist "{win_addins}\\ToolpathAddIn\\tp_import" rmdir /s /q "{win_addins}\\ToolpathAddIn\\tp_import"')
    host.push(os.path.join(REPO, "addin", "ToolpathAddIn"), f"{ADDINS}/", recursive=True)
    print(f"deployed TpBridge and ToolpathAddIn to {ADDINS}")


def print_sessions():
    alive = running()
    rows = sessions()
    for row in rows:
        state = "dead" if not row["is_alive"] else "not answering" if not row["is_answering"] else "leased" if row["is_leased"] else "free"
        job = f", running {row['job']}" if row["job"] else ""
        print(f"{row['pid']}: {state}{job} ({row['details'].get('agent') or 'offered'})")
    others = sorted(alive - {row["pid"] for row in rows})
    if others:
        print("not for agents:", ", ".join(map(str, others)))
    if host.read(f"{BRIDGE}/hold") is not None:
        print("the host is on hold")


def main():
    require_settings()
    cmd, args = sys.argv[1], sys.argv[2:]
    if cmd == "deploy":
        deploy()
    elif cmd == "sessions":
        print_sessions()
    elif cmd == "launch":
        print(f"session {launch(second='--second' in args)}")
    elif cmd == "claim":
        print(f"session {claim(int(args[0]) if args else None)}")
    elif cmd == "offer":
        offer(int(args[0]))
    elif cmd == "release":
        release()
    elif cmd == "close":
        close()
    elif cmd == "recover":
        print(f"session {recover(kill='--kill' in args, clear_recovery='--clear-recovery' in args)}")
    elif cmd == "hold":
        host.touch(f"{BRIDGE}/hold")
    elif cmd == "unhold":
        host.remove(f"{BRIDGE}/hold")
    elif cmd == "run":
        code = sys.stdin.read() if args[0] == "-" else open(args[0]).read()
        reply = run(code)
        if reply["stdout"]:
            print(reply["stdout"], end="")
        if reply["result"] is not None:
            print(json.dumps(reply["result"], indent=2))
        if not reply["ok"]:
            print(reply["error"], file=sys.stderr)
            sys.exit(1)
    elif cmd == "test":
        if not test(args):
            sys.exit(1)
    elif cmd == "push":
        push(args[0], args[1], recursive=os.path.isdir(args[0]))
    elif cmd == "pull":
        pull(args[0], args[1])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    try:
        main()
    except SessionError as e:
        sys.exit(str(e))
