"""Status-first error mapping for SDK detailed responses, and message hygiene.

Every SDK call goes through ``call``: it checks the HTTP status before using
``parsed``, retries 429/503 a bounded number of times honoring ``Retry-After``,
and turns decoder exceptions into ``EngineError`` naming the route.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextvars import ContextVar
from email.utils import parsedate_to_datetime
from http import HTTPStatus
from typing import cast

import httpx
from toolpath.generated.models import ProblemDetails
from toolpath.generated.types import Response

from camkit.errors import AccessError, AuthError, EngineError, PaymentError

log = logging.getLogger("camkit.engine")

MAX_ATTEMPTS = 3
MAX_RETRY_AFTER_S = 60.0
_BACKOFF_S = (1.0, 2.0)

_LAST_RESPONSE: ContextVar[httpx.Response | None] = ContextVar(
    "camkit_engine_last_response", default=None
)


async def remember_response(response: httpx.Response) -> None:
    """httpx response hook on the API client: keeps the raw response so
    ``send`` still knows the status when the SDK cannot parse the body."""
    _LAST_RESPONSE.set(response)


_URL = re.compile(r"https?://[^\s'\"<>]+")
_TOKENISH = re.compile(r"\b(?:tp|sk|pk)_[A-Za-z0-9_\-]{8,}")
_BEARER = re.compile(r"(?i)bearer\s+\S+")


def sanitize(text: str, secrets: Iterable[str] = ()) -> str:
    """Drop URL queries (presigned signatures), bearer tokens and any secret."""
    for s in secrets:
        if s:
            text = text.replace(s, "[redacted]")
    text = _URL.sub(lambda m: m.group(0).split("?", 1)[0].split("#", 1)[0], text)
    text = _BEARER.sub("Bearer [redacted]", text)
    return _TOKENISH.sub("[redacted]", text)


def retry_after_s(headers: Mapping[str, str] | None) -> float | None:
    """Seconds from a ``Retry-After`` header (delay-seconds or HTTP date)."""
    value = None if headers is None else headers.get("Retry-After")
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        pass
    else:
        return max(0.0, seconds) if math.isfinite(seconds) else None
    try:
        at = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, at.timestamp() - time.time())


def problem_of(status: int, parsed: object, content: bytes) -> tuple[str | None, str]:
    """(problem code, short title/detail) from a parsed or raw problem body."""
    if isinstance(parsed, ProblemDetails):
        detail = parsed.detail if isinstance(parsed.detail, str) else ""
        return parsed.code, f"{parsed.title}{': ' + detail if detail else ''}"
    try:
        raw = json.loads(content)
    except ValueError:
        return None, f"HTTP {status}"
    if isinstance(raw, dict):
        code = raw.get("code")
        title = raw.get("title") or raw.get("detail") or f"HTTP {status}"
        return (code if isinstance(code, str) else None), str(title)
    return None, f"HTTP {status}"


def status_error(
    status: int,
    route: str,
    code: str | None,
    text: str,
    *,
    retry_after: float | None = None,
    secrets: Iterable[str] = (),
) -> EngineError:
    """The kit exception for an HTTP error status on ``route``."""
    msg = sanitize(f"{route} returned {status} ({code or 'no code'}): {text}", secrets)
    if status == 401:
        return AuthError(code or "unauthorized", msg, status=status, route=route)
    if status == 403:
        return AccessError(code or "forbidden", msg, status=status, route=route)
    if status == 402:
        return PaymentError(code or "payment_required", msg, status=status, route=route)
    return EngineError(
        code or f"http_{status}",
        msg,
        status=status,
        route=route,
        retry_after_s=retry_after,
    )


async def send[R](
    route: str,
    fn: Callable[[], Awaitable[Response[R]]],
    *,
    secrets: Iterable[str] = (),
) -> Response[R]:
    """Send, retrying 429/503 at most ``MAX_ATTEMPTS`` times (``Retry-After``
    honored up to ``MAX_RETRY_AFTER_S``). Returns the last response; decoder
    and transport failures raise ``EngineError`` naming the route."""
    secrets = tuple(secrets)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        started = time.monotonic()
        _LAST_RESPONSE.set(None)
        try:
            resp = await fn()
        except (KeyError, ValueError, TypeError, AttributeError) as e:
            # The SDK parses documented error bodies strictly, so a gateway's
            # HTML 503 or a problem body without ``code`` raises here. Keep the
            # status (and its retry) rather than reporting a decode failure.
            raw = _LAST_RESPONSE.get()
            if raw is None or not raw.is_error:
                not_json = isinstance(e, json.JSONDecodeError)
                raise EngineError(
                    "decode_failed" if not_json else "incompatible_payload",
                    f"{route}: response body is not JSON"
                    if not_json
                    else sanitize(
                        f"{route}: this SDK could not decode the response "
                        f"({type(e).__name__}: {e})",
                        secrets,
                    ),
                    status=None if raw is None else raw.status_code,
                    route=route,
                ) from e
            resp = Response(
                status_code=cast(HTTPStatus, raw.status_code),
                content=raw.content,
                headers=raw.headers,
                parsed=None,
            )
        except httpx.TimeoutException as e:
            raise EngineError(
                "timeout", f"{route}: timed out ({type(e).__name__})", route=route
            ) from e
        except httpx.HTTPError as e:
            raise EngineError(
                "transport",
                sanitize(f"{route}: {type(e).__name__}: {e}", secrets),
                route=route,
            ) from e
        status = int(resp.status_code)
        log.debug(
            "engine call",
            extra={
                "route": route,
                "status": status,
                "duration_s": round(time.monotonic() - started, 3),
            },
        )
        if status in (429, 503) and attempt < MAX_ATTEMPTS:
            wait = retry_after_s(resp.headers)
            delay = wait if wait is not None else _BACKOFF_S[attempt - 1]
            if delay <= MAX_RETRY_AFTER_S:
                log.info(
                    "engine retry",
                    extra={"route": route, "status": status, "delay_s": delay},
                )
                await asyncio.sleep(delay)
                continue
        return resp
    raise AssertionError("unreachable")  # pragma: no cover


async def call[R, T](
    route: str,
    fn: Callable[[], Awaitable[Response[R]]],
    *,
    ok: int,
    model: type[T],
    secrets: Iterable[str] = (),
) -> T:
    """``send``, then require status ``ok`` and a ``model`` body, else raise
    the mapped kit error (status checked before ``parsed`` is used)."""
    secrets = tuple(secrets)
    resp = await send(route, fn, secrets=secrets)
    status = int(resp.status_code)
    parsed: object = resp.parsed
    if status == ok:
        if isinstance(parsed, model):
            return parsed
        raise EngineError(
            "incompatible_payload",
            f"{route}: {status} body did not decode as {model.__name__}",
            status=status,
            route=route,
        )
    code, text = problem_of(status, parsed, resp.content)
    raise status_error(
        status,
        route,
        code,
        text,
        retry_after=retry_after_s(resp.headers),
        secrets=secrets,
    )
