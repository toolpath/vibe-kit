"""The public Fusion client: typed reads and guarded writes against the running add-in."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from camkit._json import JSONValue, integer, obj
from camkit._json import field as required
from camkit.errors import FusionError, InvalidInput
from camkit.geometry import Frame, Vec3
from camkit.ids import DocumentHandle, InstanceId

from ._discovery import HostHello, InstanceRecord, choose
from ._transport import READ_TIMEOUT_S, HostTransport
from .records import (
    CamTree,
    Capture,
    CaptureTarget,
    DocumentContext,
    Face,
    FaceSet,
    LibraryList,
    OperationList,
    OwnedList,
    SetupRecord,
    ToolImport,
    ToolLibrary,
    split_document_handle,
)

if TYPE_CHECKING:
    from camkit.cam_export.translate import OperationSpec, ParameterWrite

    from . import exec as _exec
    from . import pyexec as _pyexec

CAPTURE_TIMEOUT_S = 300.0


def _raw_value(value: object, path: str) -> object:
    return value


FACE_PAGE = 500
OPERATION_PAGE = 200
"""Nodes per ``kit_operation_list`` page (the host's maximum)."""


class HostCaller(Protocol):
    """Anything with :meth:`Fusion.call` (the client, or a test host)."""

    def call(
        self,
        tool: str,
        arguments: Mapping[str, JSONValue] | None = None,
        *,
        document: DocumentHandle | str | None = None,
        timeout_s: float | None = None,
    ) -> JSONValue: ...


def read_operation_list(
    host: HostCaller,
    *,
    document: DocumentHandle | str | None = None,
    page_size: int = OPERATION_PAGE,
) -> CamTree:
    """Every setup and operation of the active document, read page by page.

    With ``document``, a listing of another document raises
    ``stale_document``. A tree that changed between pages raises
    ``listing_changed``; read it again.
    """
    if not 1 <= page_size <= OPERATION_PAGE:
        raise InvalidInput("invalid_input", f"page_size must be 1..{OPERATION_PAGE}")
    pages: list[object] = []
    offset: int | None = 0
    while offset is not None:
        page = obj(
            host.call("kit_operation_list", {"offset": offset, "limit": page_size}),
            "operation_list",
        )
        pages.append(page)
        following = page.get("next_offset")
        if following is None:
            offset = None
        elif not isinstance(following, int) or following <= offset:
            raise FusionError("host_error", "The host returned a bad next_offset")
        else:
            offset = following
    tree = CamTree.decode_pages(pages)
    if document is not None:
        session = split_document_handle(str(document))[1]
        if tree.session_handle != session:
            raise FusionError(
                "stale_document", "The CAM tree was read from another document"
            )
    return tree


def read_setup(host: HostCaller, setup: int | str) -> SetupRecord:
    """One setup by native id (``int``) or exact name (``str``)."""
    if isinstance(setup, bool):
        raise InvalidInput("invalid_input", "Pass a setup id or name")
    args: dict[str, JSONValue] = (
        {"setup_id": setup} if isinstance(setup, int) else {"name": setup}
    )
    return SetupRecord.decode(host.call("kit_setup_read", args), "setup")


class Fusion:
    """A connection to one running Fusion session through the kit add-in.

    Open it with ``with Fusion.connect() as fusion:``. Reads return immutable
    records in mm. Writes accept ``document=`` (a handle from :meth:`context`)
    and are refused as ``stale_document`` if another document became active.
    """

    def __init__(
        self, transport: HostTransport, record: InstanceRecord, hello: HostHello
    ) -> None:
        self._transport = transport
        self._record = record
        self.hello = hello

    def __repr__(self) -> str:
        return (
            f"Fusion(instance={self.instance_id!r}, build={self.hello.fusion_build!r})"
        )

    @classmethod
    @contextlib.contextmanager
    def connect(
        cls,
        instance: str | None = None,
        *,
        runtime_dir: Path | None = None,
        read_timeout_s: float = READ_TIMEOUT_S,
    ) -> Iterator[Fusion]:
        """Connect to the one running add-in, or to ``instance`` when several run.

        ``read_timeout_s`` bounds the wait for a reply to a call that names no
        ``timeout_s`` of its own.

        Raises ``FusionError`` with code ``fusion_unavailable``, ``choose_instance``
        (``choices`` lists the instances) or ``host_incompatible``.
        """
        record, hello = choose(instance, runtime_dir)
        transport = HostTransport(
            record.port, record.token, read_timeout_s=read_timeout_s
        )
        try:
            transport.initialize()
            yield cls(transport, record, hello)
        finally:
            transport.close()

    @property
    def instance_id(self) -> InstanceId:
        return self._record.instance_id

    @property
    def capabilities(self) -> tuple[str, ...]:
        return self.hello.capabilities

    @property
    def record(self) -> InstanceRecord:
        """The discovery record of the connected instance (pid, port)."""
        return self._record

    def python(
        self,
        code: str,
        *,
        mode: _pyexec.Mode = "read",
        args: Mapping[str, JSONValue] | None = None,
        timeout_s: float = 30.0,
        document: DocumentHandle | str | None = None,
        preflight: _pyexec.Setting = "on",
        ledger: _pyexec.PythonLedger | None = None,
    ) -> _pyexec.PythonResult:
        """Run ``code`` in Fusion with the full ``adsk`` API (``kit_python``).

        The code runs on Fusion's main thread in a fresh namespace holding
        ``adsk``, ``app``, ``ui``, ``doc``, ``design``, ``cam``, ``args`` (this
        ``args``) and ``kit`` (hazard-aware helpers: ``camkit api show kit``);
        it leaves its answer in ``result``. ``mode='write'`` needs
        ``document`` (a handle from :meth:`context`); ``mode='read'`` code that
        changes the document comes back as ``read_mode_violation``.
        ``timeout_s`` (default 30, at most 300) stops the code between lines;
        Fusion's UI is blocked while it runs.

        Preflight runs first (syntax, API names against this Fusion build,
        known hazards): ``'on'`` raises ``preflight_blocked`` on a blocking
        finding, ``'warn'`` sends anyway, ``'off'`` skips it. Returns a
        :class:`~camkit.fusion.pyexec.PythonResult` whenever the code ran;
        see :mod:`camkit.fusion.pyexec` for the errors raised otherwise.
        For a recorded write use ``job.fusion_python`` (a workspace ledger).
        """
        from . import pyexec

        return pyexec.run(
            self,
            code,
            mode=mode,
            args=args,
            timeout_s=timeout_s,
            document=None if document is None else str(document),
            preflight=preflight,
            ledger=ledger,
        )

    def _expect(self, document: DocumentHandle | str | None) -> dict[str, JSONValue]:
        if document is None:
            return {}
        instance, session = split_document_handle(document)
        if instance != self.instance_id:
            raise FusionError(
                "stale_document",
                f"Document handle belongs to instance {instance}, not {self.instance_id}",
            )
        return {"expect_document": session}

    def call(
        self,
        tool: str,
        arguments: Mapping[str, JSONValue] | None = None,
        *,
        document: DocumentHandle | str | None = None,
        timeout_s: float | None = None,
    ) -> JSONValue:
        """Call any registered host tool and return its decoded JSON payload.

        Use this for the upstream CAM tools (``cam_create_setup``,
        ``cam_create_operation``, ``cam_select_geometry``, ``cam_edit_operation``,
        ``cam_generate``, ``cam_get_status``, ``cam_inspect_toolpaths``, ...).
        ``document`` adds ``expect_document`` for write tools.
        """
        args = {**dict(arguments or {}), **self._expect(document)}
        return self._transport.call(tool, args, timeout_s=timeout_s)

    def context(self, *, max_targets: int = 200) -> DocumentContext:
        """The active document, selection, eligible targets and default target."""
        return DocumentContext.decode(
            self.instance_id, self.call("kit_context", {"max_targets": max_targets})
        )

    def capture(
        self,
        target: CaptureTarget | str,
        path: Path | str,
        *,
        document: DocumentHandle | str | None = None,
        require_saved: bool = True,
    ) -> Capture:
        """Export ``target``'s component STEP to the new absolute ``path``.

        ``path`` must lie inside the kit's workspaces folder; the host refuses
        any other place, an existing file, and a folder reached through links
        (its folder is resolved here first). The host also refuses unless the
        target has exactly one solid, and if the body revision or placement
        changed during export. The caller computes the STEP digest.
        """
        occurrence = (
            target.occurrence_path if isinstance(target, CaptureTarget) else target
        )
        file_path = Path(path)
        if not file_path.is_absolute():
            raise InvalidInput("invalid_input", "capture path must be absolute")
        file_path = file_path.parent.resolve() / file_path.name
        payload = self.call(
            "kit_capture",
            {
                "target": occurrence,
                "file_path": str(file_path),
                "require_saved": require_saved,
            },
            document=document,
            timeout_s=CAPTURE_TIMEOUT_S,
        )
        return Capture.decode(self.instance_id, payload)

    def faces(
        self, target: CaptureTarget | str, revision: str | None = None
    ) -> FaceSet:
        """Every face of the target body at ``revision`` (default: the target's)."""
        if isinstance(target, CaptureTarget):
            occurrence, revision = (
                target.occurrence_path,
                revision or target.body_revision,
            )
        else:
            occurrence = target
        if not revision:
            raise InvalidInput(
                "invalid_input", "faces() needs the expected body revision"
            )
        rows: list[object] = []
        offset, total = 0, None
        header: Mapping[str, object] = {}
        while total is None or offset < total:
            page = obj(
                self.call(
                    "kit_faces",
                    {
                        "target": occurrence,
                        "revision": revision,
                        "offset": offset,
                        "limit": FACE_PAGE,
                    },
                ),
                "faces",
            )
            header = page
            total = required(page, "total", "faces", integer)
            chunk = page.get("faces")
            if not isinstance(chunk, list) or (not chunk and offset < total):
                raise FusionError("host_error", "The host returned a short face page")
            rows.extend(chunk)
            offset += len(chunk)
        faces = tuple(Face.decode(r, f"faces[{i}]") for i, r in enumerate(rows))
        return FaceSet(
            occurrence_path=occurrence,
            body_name=str(header.get("body_name", "")),
            body_revision=revision,
            faces=faces,
        )

    def document_tools(self) -> ToolLibrary:
        """The active document's CAM tool library (raw JSON bytes plus summary)."""
        return ToolLibrary.decode(self.call("kit_tool_library", {"source": "document"}))

    def library_tools(self, url: str) -> ToolLibrary:
        """A Fusion tool library by URL (see :meth:`libraries`)."""
        return ToolLibrary.decode(
            self.call("kit_tool_library", {"source": "url", "url": url})
        )

    def libraries(
        self, locations: Sequence[str] = (), *, max_results: int = 500
    ) -> LibraryList:
        """Available tool libraries (``local``, ``cloud``, ``hub``, ``fusion``)."""
        args: dict[str, JSONValue] = {"max_results": max_results}
        if locations:
            args["locations"] = list(locations)
        return LibraryList.decode(self.call("kit_tool_libraries", args))

    def operations(
        self,
        operation_ids: Sequence[int],
        parameter_names: Sequence[str] = (),
        *,
        all_parameters: bool = False,
    ) -> OperationList:
        """Read back operations by native ``operationId``.

        ``parameter_names`` picks parameters to read; ``all_parameters=True``
        reads every parameter (at most 10 operations a call), for example to
        capture an exemplar operation's process settings.
        """
        args: dict[str, JSONValue] = {
            "operation_ids": list(operation_ids),
            "parameter_names": list(parameter_names),
        }
        if all_parameters:
            args["all_parameters"] = True
        return OperationList.decode(self.call("kit_operation_read", args))

    def find_owned(self) -> OwnedList:
        """Setups and operations carrying ``toolpath.camkit`` attributes."""
        return OwnedList.decode(self.call("kit_find_owned"))

    def operation_list(
        self, *, document: DocumentHandle | str | None = None
    ) -> CamTree:
        """Every setup and operation of the active document with native ids,
        ``Setup / operation`` paths, strategy, tool, state flags and kit
        attributes (read 200 at a time).

        ``document`` (a handle from :meth:`context`) refuses a listing of
        another document as ``stale_document``.
        """
        if document is not None:
            self._expect(document)
        return read_operation_list(self, document=document)

    def setup(self, setup: int | str) -> SetupRecord:
        """One setup by native id or exact name: WCS origin and axes (world
        mm), stock mode and box (WCS and world mm), models, machine presence,
        operation ids and kit attributes. A name two setups share is refused
        as ``ambiguous_name`` (``details["setup_ids"]`` lists their ids)."""
        return read_setup(self, setup)

    def mark_owned(
        self,
        operation_id: int,
        *,
        kind: str = "operation",
        workspace_id: str,
        logical_id: str,
        mutation_id: str,
        document: DocumentHandle | str | None = None,
    ) -> Mapping[str, str]:
        """Stamp ownership attributes and return them as read back."""
        payload = obj(
            self.call(
                "kit_mark_owned",
                {
                    "operation_id": operation_id,
                    "kind": kind,
                    "workspace_id": workspace_id,
                    "logical_id": logical_id,
                    "mutation_id": mutation_id,
                },
                document=document,
            ),
            "mark_owned",
        )
        attrs = obj(payload.get("attributes"), "mark_owned.attributes")
        return {k: v for k, v in attrs.items() if isinstance(v, str)}

    def import_tools(
        self, library_json: bytes | str, *, document: DocumentHandle | str
    ) -> ToolImport:
        """Add a Fusion tool-library JSON's tools to the document library.

        Idempotent by tool GUID; a GUID already present with other JSON is
        refused (``tool_conflict``) before anything is added.
        """
        text = (
            library_json.decode("utf-8")
            if isinstance(library_json, bytes)
            else library_json
        )
        return ToolImport.decode(
            self.call(
                "kit_tool_library_import", {"library_json": text}, document=document
            )
        )

    def create_setup(
        self,
        name: str,
        target: CaptureTarget,
        *,
        wcs: Frame,
        stock_lower: Vec3 | None = None,
        stock_upper: Vec3 | None = None,
        stock_wcs_lower: Vec3 | None = None,
        stock_wcs_upper: Vec3 | None = None,
        document: DocumentHandle | str,
    ) -> SetupRecord:
        """Create a milling setup on ``target`` with the right-handed WCS ``wcs``
        (world mm) and a fixed box stock, verified by read-back.

        Give the stock either as a world box (``stock_lower``/``stock_upper``,
        only when every WCS axis lies along a world axis) or as a box in WCS
        coordinates (``stock_wcs_lower``/``stock_wcs_upper``). A frame other than
        world +X/+Z is set from a planar face or straight edge of the target
        body. The host refuses what it cannot express
        (``wcs_axis_geometry_missing``, ``wcs_origin_unsupported``,
        ``stock_not_wcs_aligned``), a changed body (``revision_changed``), and a
        setup whose origin, axes, model or stock read back more than 0.01 mm or
        0.1 degrees off (``write_unverified``, after removing it).
        """

        def vec(v: Vec3) -> list[JSONValue]:
            return [v.x, v.y, v.z]

        world = (stock_lower, stock_upper)
        local = (stock_wcs_lower, stock_wcs_upper)
        args: dict[str, JSONValue] = {
            "name": name,
            "target": target.occurrence_path,
            "revision": target.body_revision,
            "origin_mm": vec(wcs.origin),
            "x_axis": vec(wcs.x_axis),
            "z_axis": vec(wcs.z_axis),
        }
        if world[0] is not None and world[1] is not None and local == (None, None):
            args["stock_lower_mm"] = vec(world[0])
            args["stock_upper_mm"] = vec(world[1])
        elif local[0] is not None and local[1] is not None and world == (None, None):
            args["stock_wcs_lower_mm"] = vec(local[0])
            args["stock_wcs_upper_mm"] = vec(local[1])
        else:
            raise InvalidInput(
                "invalid_input",
                "Pass stock_lower and stock_upper, or stock_wcs_lower and "
                "stock_wcs_upper",
            )
        payload = self.call("kit_setup_create", args, document=document)
        return SetupRecord.decode(payload, "setup")

    def prepare_setup(
        self,
        name: str,
        target: CaptureTarget,
        *,
        wcs: Frame,
        stock_lower: Vec3,
        stock_upper: Vec3,
        owner: _exec.Ownership,
        specs: Sequence[OperationSpec] = (),
        sheets: Mapping[str, bytes] | None = None,
        document: DocumentHandle | str,
        setup_id: int | None = None,
        stock_mode: _exec.StockMode = "box",
        previous_setup_id: int | None = None,
    ) -> _exec.PreparedSetup:
        """An owned setup for an export setup (WCS and stock in part mm) with the
        selections of ``specs`` drawn into hidden helper geometry (with
        ``setup_id``, an adopted existing setup instead of a new one); see
        :func:`camkit.fusion.exec.prepare_setup`."""
        from . import exec as ex

        return ex.prepare_setup(
            self,
            name,
            target,
            wcs=wcs,
            stock_lower=stock_lower,
            stock_upper=stock_upper,
            owner=owner,
            specs=specs,
            sheets=sheets,
            document=document,
            setup_id=setup_id,
            stock_mode=stock_mode,
            previous_setup_id=previous_setup_id,
        )

    def replace_notes(
        self,
        setup_id: int,
        notes: Sequence[_exec.Note],
        *,
        workspace_id: str,
        mutation_id: str,
        document: DocumentHandle | str,
    ) -> tuple[_exec.NoteRow, ...]:
        """The kit's notes in an owned setup, replaced by ``notes``; see
        :func:`camkit.fusion.exec.replace_notes`."""
        from . import exec as ex

        return ex.replace_notes(
            self,
            setup_id,
            notes,
            workspace_id=workspace_id,
            mutation_id=mutation_id,
            document=document,
        )

    def execute_operation(
        self,
        setup_id: int,
        target: CaptureTarget,
        spec: OperationSpec,
        *,
        tool: _exec.ExecTool,
        owner: _exec.Ownership,
        preset: str | None = None,
        feeds: Sequence[ParameterWrite] = (),
        document: DocumentHandle | str,
        before: int | None = None,
    ) -> _exec.OperationOutcome:
        """One native operation from a translated spec, or its refusal as an
        outcome; see :func:`camkit.fusion.exec.execute_operation`."""
        from . import exec as ex

        return ex.execute_operation(
            self,
            setup_id,
            target,
            spec,
            tool=tool,
            owner=owner,
            preset=preset,
            feeds=feeds,
            document=document,
            before=before,
        )
