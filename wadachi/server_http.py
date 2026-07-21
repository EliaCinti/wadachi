"""
Wadachi over HTTP (streamable-http transport) — for MCP clients that can't
spawn a local stdio process (e.g. Paperclip agents running in a container).

Stdio via Claude Code/Desktop remains the default and primary transport
(`wadachi` with no args); this module wraps the SAME configured `mcp`
instance from wadachi.server, so it's the identical toolset and brain.

Auth: a single shared bearer token (WADACHI_HTTP_TOKEN). This is meant for
a trusted local/LAN deployment (e.g. reached via host.docker.internal from
a local Paperclip container), not public exposure — no OAuth machinery.
"""

import os

import uvicorn
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from wadachi.server import mcp, log


class _BearerAuthMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, token: str):
        super().__init__(app)
        self._expected = f"Bearer {token}"

    async def dispatch(self, request: Request, call_next):
        if request.headers.get("authorization") != self._expected:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return await call_next(request)


def _allow_extra_hosts() -> None:
    """DNS-rebinding protection defaults to 127.0.0.1/localhost only. A container
    reaching this process via host.docker.internal sends that as the Host header,
    so it needs to be allow-listed explicitly (does not affect stdio transport)."""
    extra = [h.strip() for h in os.environ.get("WADACHI_HTTP_ALLOWED_HOSTS", "host.docker.internal:*").split(",") if h.strip()]
    sec = mcp.settings.transport_security
    for h in extra:
        if h not in sec.allowed_hosts:
            sec.allowed_hosts.append(h)
        origin = f"http://{h}"
        if origin not in sec.allowed_origins:
            sec.allowed_origins.append(origin)


def build_app():
    _allow_extra_hosts()
    # Some MCP clients (e.g. Paperclip's tool-catalog check) send one-shot
    # requests without an initialize/session handshake — stateless mode
    # accepts those instead of requiring an Mcp-Session-Id.
    mcp.settings.stateless_http = True
    app = mcp.streamable_http_app()
    token = os.environ.get("WADACHI_HTTP_TOKEN", "").strip()
    if token:
        app.add_middleware(_BearerAuthMiddleware, token=token)
    else:
        log.warning("WADACHI_HTTP_TOKEN non impostato: il server HTTP è SENZA autenticazione")
    return app


def main() -> int:
    host = os.environ.get("WADACHI_HTTP_HOST", "127.0.0.1")
    port = int(os.environ.get("WADACHI_HTTP_PORT", "8765"))
    app = build_app()
    log.info("wadachi HTTP — in ascolto su %s:%d (path: %s)", host, port, mcp.settings.streamable_http_path)
    uvicorn.run(app, host=host, port=port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
