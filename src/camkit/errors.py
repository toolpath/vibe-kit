"""Exceptions with stable machine codes.

Exceptions are for invalid calls, authentication, transport and unusable
sessions. Per-item outcomes (a blocked action, an ambiguous face) are returned
as typed records instead.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence


class CamKitError(Exception):
    """Base error. ``code`` is stable; ``message`` is for people."""

    exit_code = 1

    def __init__(
        self,
        code: str,
        message: str,
        *,
        choices: Sequence[Mapping[str, str]] = (),
        details: Mapping[str, str | int | float | bool | None] | None = None,
    ) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.choices: tuple[Mapping[str, str], ...] = tuple(choices)
        self.details: Mapping[str, str | int | float | bool | None] = dict(
            details or {}
        )


class InvalidInput(CamKitError):
    """The caller passed something unusable. CLI exit status 2."""

    exit_code = 2


class FusionError(CamKitError):
    """The local Fusion host is unavailable, ambiguous or refused a call.

    Codes include ``fusion_unavailable``, ``choose_instance``,
    ``no_active_design``, ``save_required``, ``stale_document``,
    ``host_incompatible``, ``host_error`` and, for ``Fusion.python``,
    ``fusion_crashed``, ``fusion_unresponsive``, ``fusion_blocked`` and
    ``python_reply_lost``. ``payload`` is the host's whole refusal body, when
    there was one.
    """

    payload: Mapping[str, object] | None = None


class EngineError(CamKitError):
    """An Engine request failed.

    ``status`` is the HTTP status when there was one, ``route`` the method and
    path template, and ``code`` the service problem code or a kit code such as
    ``transport``, ``decode_failed`` or ``job_failed``.
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status: int | None = None,
        route: str | None = None,
        retry_after_s: float | None = None,
    ) -> None:
        super().__init__(code, message, details={"status": status, "route": route})
        self.status = status
        self.route = route
        self.retry_after_s = retry_after_s


class AuthError(EngineError):
    """401: the key is missing, invalid, revoked or expired."""


class AccessError(EngineError):
    """403: the key lacks access to this product area, or is read-only."""


class PaymentError(EngineError):
    """402: quota, credits or spend limit."""


class WorkspaceError(CamKitError):
    """The job workspace is unusable (schema, identity mismatch, lock)."""
