"""Find running kit add-ins from their discovery records and probe each one."""

from __future__ import annotations

import contextlib
import errno
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from camkit import paths
from camkit._json import DecodeError, boolean, integer, items, loads, obj, opt, string
from camkit._json import field as required
from camkit.errors import CamKitError, FusionError
from camkit.ids import InstanceId

from ._constants import HOST, PROTOCOL_MAJOR
from ._transport import HostTransport

log = logging.getLogger("camkit.fusion")

PROBE_TIMEOUT_S = 2.0


@dataclass(frozen=True, slots=True)
class InstanceRecord:
    """One discovery record written by a running add-in."""

    instance_id: InstanceId
    pid: int
    port: int
    token: str = field(repr=False)
    protocol_major: int
    protocol_minor: int
    addin_version: str
    fusion_build: str
    started_at: str
    path: Path


@dataclass(frozen=True, slots=True)
class HostHello:
    """The add-in's authenticated hello."""

    instance_id: InstanceId
    protocol_major: int
    protocol_minor: int
    addin_version: str
    fusion_build: str
    python: str
    capabilities: tuple[str, ...]
    dev: bool = False
    """A development add-in (``.camkit-dev``: the fixture modelling tools)."""
    api_defs: str | None = None
    """The running build's API definition folder, when the add-in reports it."""
    addin_path: str | None = None
    """The folder the running add-in was loaded from, when it reports it."""


def _port(value: object, path: str) -> int:
    port = integer(value, path)
    if not 0 < port < 65536:
        raise DecodeError(path, "a TCP port")
    return port


def _token(value: object, path: str) -> str:
    # The add-in writes secrets.token_urlsafe; anything else cannot go in a
    # header and would fail the whole discovery instead of this one record.
    token = string(value, path)
    if not token or not token.isascii() or not token.isprintable() or " " in token:
        raise DecodeError(path, "a bearer token")
    return token


def _record(path: Path) -> InstanceRecord:
    raw = obj(loads(path.read_bytes(), path.name), path.name)
    protocol = obj(required(raw, "protocol", path.name, lambda v, p: v), "protocol")
    return InstanceRecord(
        instance_id=InstanceId(required(raw, "instance_uuid", path.name, string)),
        pid=required(raw, "pid", path.name, integer),
        port=required(raw, "port", path.name, _port),
        token=required(raw, "token", path.name, _token),
        protocol_major=required(protocol, "major", "protocol", integer),
        protocol_minor=required(protocol, "minor", "protocol", integer),
        addin_version=required(raw, "addin_version", path.name, string),
        fusion_build=opt(raw, "fusion_build", path.name, string) or "",
        started_at=opt(raw, "started_at", path.name, string) or "",
        path=path,
    )


def loopback_denied(resource: str) -> FusionError:
    """The agent's sandbox refused a loopback connection to ``resource``."""
    return FusionError(
        "loopback_denied",
        f"Local network access to {resource} (the Fusion add-in) was denied. "
        "Allow this command to reach localhost in your agent's permission prompt "
        "or sandbox settings, then retry.",
        details={"resource": resource},
    )


def filesystem_denied(path: str) -> FusionError:
    """The agent's sandbox refused access to ``path``."""
    return FusionError(
        "filesystem_denied",
        f"Access to {path} was denied. Allow this command to read and write that "
        "folder in your agent's permission prompt or sandbox settings, then retry.",
        details={"resource": path},
    )


def _permission_denied(exc: BaseException) -> bool:
    """A permission refusal anywhere in ``exc``'s cause chain."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, OSError) and current.errno in (
            errno.EPERM,
            errno.EACCES,
        ):
            return True
        current = current.__cause__ or current.__context__
    return False


def _pid_alive(pid: int) -> bool:
    from camkit.engine.engine import _pid_alive as alive

    return alive(pid)


def read_records(directory: Path | None = None) -> list[InstanceRecord]:
    """Every well-formed record of a running process in the runtime directory
    (oldest first). A record whose process is gone (Fusion crashed or was
    killed, so the add-in never removed it) is deleted, never probed.

    Raises ``filesystem_denied`` (naming the path) when the directory or a
    record cannot be read for lack of permission, as under an agent sandbox.
    """
    root = directory or paths.runtime_dir()
    try:
        paths_found = sorted(p for p in root.iterdir() if p.suffix == ".json")
    except (FileNotFoundError, NotADirectoryError):
        return []
    except PermissionError as e:
        raise filesystem_denied(str(root)) from e
    out: list[InstanceRecord] = []
    for path in paths_found:
        try:
            record = _record(path)
        except PermissionError as e:
            raise filesystem_denied(str(path)) from e
        except (OSError, CamKitError) as e:
            log.debug(
                "skipping discovery record",
                extra={"resource": path.name, "reason": str(e)},
            )
            continue
        if _pid_alive(record.pid):
            out.append(record)
            continue
        log.debug("removing a dead session's record", extra={"resource": path.name})
        with contextlib.suppress(OSError):
            path.unlink()
    return sorted(out, key=lambda r: r.started_at)


def parse_hello(raw: Mapping[str, object]) -> HostHello:
    protocol = obj(required(raw, "protocol", "hello", lambda v, p: v), "hello.protocol")
    return HostHello(
        instance_id=InstanceId(required(raw, "instance_uuid", "hello", string)),
        protocol_major=required(protocol, "major", "hello.protocol", integer),
        protocol_minor=required(protocol, "minor", "hello.protocol", integer),
        addin_version=required(raw, "addin_version", "hello", string),
        fusion_build=opt(raw, "fusion_build", "hello", string) or "",
        python=opt(raw, "python", "hello", string) or "",
        capabilities=items(
            required(raw, "capabilities", "hello", lambda v, p: v),
            "hello.capabilities",
            string,
        ),
        dev=opt(raw, "dev", "hello", boolean) or False,
        api_defs=opt(raw, "api_defs", "hello", string),
        addin_path=opt(raw, "addin_path", "hello", string),
    )


def probe(record: InstanceRecord) -> HostHello | None:
    """The record's hello, or None when it is stale (unreachable, refused, other
    instance). Raises ``loopback_denied`` (naming host:port) when the connection
    itself was refused for lack of permission, as under an agent sandbox.
    A record whose process is gone is stale without being asked: its token
    must not go to whatever listens on that port now."""
    if not _pid_alive(record.pid):
        return None
    transport = HostTransport(record.port, record.token, read_timeout_s=PROBE_TIMEOUT_S)
    try:
        hello = parse_hello(transport.hello())
    except CamKitError as e:
        if _permission_denied(e):
            raise loopback_denied(f"{HOST}:{record.port}") from e
        log.debug(
            "stale discovery record",
            extra={"resource": record.instance_id, "reason": e.code},
        )
        return None
    finally:
        transport.close()
    if hello.instance_id != record.instance_id:
        return None
    return hello


def choose(
    instance: str | None = None, directory: Path | None = None
) -> tuple[InstanceRecord, HostHello]:
    """The live, compatible instance to talk to.

    Raises ``fusion_unavailable`` when none answers, ``host_incompatible`` when
    only other protocol majors answer, and ``choose_instance`` (with choices)
    when several answer and ``instance`` does not name one.
    """
    live: list[tuple[InstanceRecord, HostHello]] = []
    incompatible: list[HostHello] = []
    for record in read_records(directory):
        if instance and record.instance_id != instance:
            continue
        hello = probe(record)
        if hello is None:
            continue
        if hello.protocol_major != PROTOCOL_MAJOR:
            incompatible.append(hello)
            continue
        live.append((record, hello))
    if not live:
        if incompatible:
            raise FusionError(
                "host_incompatible",
                f"The running add-in speaks protocol {incompatible[0].protocol_major}.x; "
                f"this client needs {PROTOCOL_MAJOR}.x. Update the kit.",
            )
        named = f" instance {instance}" if instance else ""
        raise FusionError(
            "fusion_unavailable",
            f"No running Toolpath CAM Kit add-in{named} found. Run `camkit fusion "
            "start` (it launches Fusion and waits for the add-in), or check that "
            "the add-in is running (Utilities > Add-Ins).",
        )
    if len(live) > 1:
        raise FusionError(
            "choose_instance",
            f"{len(live)} Fusion sessions are running; pass one instance id.",
            choices=[
                {
                    "instance": r.instance_id,
                    "fusion_build": h.fusion_build,
                    "started_at": r.started_at,
                    "pid": str(r.pid),
                }
                for r, h in live
            ],
        )
    return live[0]
