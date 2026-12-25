"""backend/core/http_guard.py - Protects the local API from other web pages.

The API has no login, so any page open in the same browser could try to reach it. This
middleware refuses requests for an unexpected host name (DNS rebinding) and writes that come
from another origin (cross-site request forgery). It also caps body size and sets
security headers. No CORS headers are sent, so other origins cannot read responses.
"""

from __future__ import annotations

from typing import Callable, Iterable
from urllib.parse import urlsplit

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

def content_security_policy(offline: bool) -> str:
    """Only our own scripts, styles and data. Images may come from map tile and camera hosts unless offline."""
    return "; ".join([
        "default-src 'self'",
        "script-src 'self'",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data: blob:" + ("" if offline else " https:"),
        "connect-src 'self'",
        "worker-src 'self' blob:",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ])


class LocalApiGuard:
    def __init__(self, app: ASGIApp, allowed_hosts: Iterable[str], max_body_bytes: int, offline: Callable[[], bool] = lambda: False) -> None:
        self.app = app
        self.allowed_hosts = LOCAL_HOSTS | {h.strip("[]").lower() for h in allowed_hosts if h}
        self.max_body_bytes = max_body_bytes
        self.offline = offline

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Content-Type-Options"] = "nosniff"
                headers["X-Frame-Options"] = "DENY"
                headers["Referrer-Policy"] = "same-origin"
                if not scope["path"].startswith(("/docs", "/redoc")):  # Swagger UI needs an inline script
                    # Only the page itself loads images, so only it needs to know whether that is allowed
                    headers["Content-Security-Policy"] = content_security_policy(scope["path"] != "/" or self.offline())
            await send(message)

        refusal = self._refusal(scope["method"], Headers(scope=scope))
        await (refusal or self.app)(scope, receive, send_with_headers)

    def _refusal(self, method: str, headers: Headers) -> JSONResponse | None:
        host, origin = headers.get("host", ""), headers.get("origin")
        try:
            hostname = urlsplit(f"//{host}").hostname or ""
            origin_host = urlsplit(origin or "").netloc.lower()
        except ValueError:
            return JSONResponse({"detail": "Malformed Host or Origin header."}, status_code=400)
        if hostname not in self.allowed_hosts:
            return JSONResponse(
                {"detail": "Unknown host name. Add it to LOCALOSINT_ALLOWED_HOSTS to allow it."}, status_code=400
            )

        if method not in WRITE_METHODS:
            return None
        if origin is not None and origin_host != host.lower():
            return JSONResponse({"detail": "Requests from other origins are not allowed."}, status_code=403)
        if "transfer-encoding" in headers and "content-length" not in headers:
            return JSONResponse({"detail": "Content-Length is required."}, status_code=411)
        try:
            size = int(headers.get("content-length") or 0)
        except ValueError:
            return JSONResponse({"detail": "Invalid Content-Length."}, status_code=400)
        if size > self.max_body_bytes:
            return JSONResponse({"detail": "Request body is too large."}, status_code=413)
        return None
