"""Bearer-token authentication around upstream's ``MCPHandler``.

``authenticated_handler`` derives a handler class that refuses every route
without ``Authorization: Bearer <token>`` before upstream dispatch, keeps the
upstream Origin check, and answers ``GET /camkit/hello`` itself.
"""

from __future__ import annotations

import hmac
import json
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler

from .constants import HELLO_PATH

type Route = Callable[[BaseHTTPRequestHandler], None]

SOCKET_TIMEOUT_S = 10.0
"""Per read or write on a connection. Without it a client that never finishes
its request holds a server thread for the life of Fusion, even after stop."""


def bearer_ok(header: str | None, token: str) -> bool:
    """Constant-time check of an ``Authorization`` header value."""
    if not header or not token:
        return False
    scheme, _, presented = header.partition(" ")
    if scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(presented.strip().encode(), token.encode())


def _send(handler: BaseHTTPRequestHandler, status: int, body: bytes) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    if status == 401:
        handler.send_header("WWW-Authenticate", 'Bearer realm="camkit"')
    handler.end_headers()
    handler.wfile.write(body)


def _refuse(handler: BaseHTTPRequestHandler) -> None:
    body = json.dumps({"error": "unauthorized"}).encode()
    _send(handler, 401, body)


def _origin_ok(handler: BaseHTTPRequestHandler) -> bool:
    check = getattr(handler, "_origin_ok", None)
    return bool(check()) if callable(check) else True


def _route(base: type[BaseHTTPRequestHandler], name: str) -> Route | None:
    found = getattr(base, name, None)
    return found if callable(found) else None


def authenticated_handler(
    base: type[BaseHTTPRequestHandler], token: str, hello: Callable[[], bytes]
) -> type[BaseHTTPRequestHandler]:
    """A subclass of ``base`` that requires the bearer ``token`` on every route."""
    if not token:
        raise ValueError("an empty session token cannot authenticate")
    base_get, base_post, base_delete = (
        _route(base, "do_GET"),
        _route(base, "do_POST"),
        _route(base, "do_DELETE"),
    )

    def guarded(route: Route | None) -> Route:
        def method(self: BaseHTTPRequestHandler) -> None:
            if not bearer_ok(self.headers.get("Authorization"), token):
                _refuse(self)
            elif route is None:
                self.send_error(405, "Method Not Allowed")
            else:
                route(self)

        return method

    def do_get(self: BaseHTTPRequestHandler) -> None:
        if self.path == HELLO_PATH:
            if not _origin_ok(self):
                self.send_error(403, "Origin not allowed")
                return
            _send(self, 200, hello())
        elif base_get is not None:
            base_get(self)
        else:
            self.send_error(404, "Not Found")

    namespace: dict[str, object] = {
        "do_GET": guarded(do_get),
        "do_POST": guarded(base_post),
        "do_DELETE": guarded(base_delete),
        "timeout": SOCKET_TIMEOUT_S,
        "__doc__": "Upstream MCP handler behind a bearer-token check.",
    }
    return type("CamKitMCPHandler", (base,), namespace)
