"""FastMCP Streamable HTTP server factory and ASGI auth header middleware."""

from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from shared.auth import current_auth_header


class AuthHeaderMiddleware:
    """Pure ASGI middleware propagating HTTP Authorization header via ContextVar."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        auth_value: str | None = None
        for key, value in scope.get("headers", []):
            if key.lower() == b"authorization":
                auth_value = value.decode("latin-1")
                break

        token = current_auth_header.set(auth_value)
        try:
            await self.app(scope, receive, send)
        finally:
            current_auth_header.reset(token)


def create_mcp_server(name: str) -> FastMCP:
    """Create a stateless Streamable HTTP FastMCP server with /health and /metrics."""
    mcp = FastMCP(
        name,
        host="0.0.0.0",
        stateless_http=True,
        json_response=True,
        streamable_http_path="/mcp",
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    @mcp.custom_route("/health", methods=["GET"])
    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "service": name})

    @mcp.custom_route("/metrics", methods=["GET"])
    async def metrics(_request: Request) -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return mcp


def build_asgi_app(mcp: FastMCP) -> AuthHeaderMiddleware:
    """Wrap FastMCP Streamable HTTP ASGI app with Authorization header propagation."""
    return AuthHeaderMiddleware(mcp.streamable_http_app())
