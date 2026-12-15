"""JWT verification and RBAC enforcement for Day 28 MCP servers."""

from __future__ import annotations

import time
from contextvars import ContextVar
from typing import Any

import jwt

from shared.config import get_settings
from shared.metrics import AGENT_TOOL_DENIED_TOTAL


class AuthError(Exception):
    """Base authentication/authorization error."""

    metric_outcome = "auth_error"


class UnauthorizedError(AuthError):
    """Raised when JWT is missing, malformed, expired, or invalid."""

    metric_outcome = "unauthorized"


class ForbiddenError(AuthError):
    """Raised when caller role lacks permission for the requested resource/tool."""

    metric_outcome = "denied"


current_auth_header: ContextVar[str | None] = ContextVar("current_auth_header", default=None)

VALID_ROLES: frozenset[str] = frozenset({"viewer", "analyst", "admin", "research"})

TOOL_ROLES: dict[str, frozenset[str]] = {
    "describe_dataset": frozenset({"viewer", "analyst", "admin", "research"}),
    "read_crm": frozenset({"viewer", "analyst", "admin"}),
    "read_erp": frozenset({"analyst", "admin"}),
    "query_gold": frozenset({"viewer", "analyst", "admin"}),
    "get_lineage": frozenset({"viewer", "analyst", "admin"}),
    "search_documents": frozenset({"viewer", "analyst", "admin", "research"}),
    "get_document": frozenset({"viewer", "analyst", "admin", "research"}),
    "create_credit_request": frozenset({"analyst", "admin"}),
}


def get_allowed_min_roles(role: str) -> list[str]:
    """Return document min_role values visible to the given caller role."""
    if role == "viewer":
        return ["viewer"]
    if role == "analyst":
        return ["viewer", "analyst"]
    if role == "admin":
        return ["viewer", "analyst", "admin"]
    if role == "research":
        return list(get_settings().research_allowed_min_roles)
    raise ForbiddenError(f"Forbidden: unknown role '{role}'")


def issue_token(
    sub: str,
    role: str,
    ttl: int = 3600,
    secret: str | None = None,
) -> str:
    """Issue a signed HS256 JWT matching the vin-day28 contract."""
    settings = get_settings()
    signing_secret = secret if secret is not None else settings.jwt_secret
    if not signing_secret:
        raise ValueError("JWT_SECRET is not configured")
    now = int(time.time())
    payload = {
        "iss": settings.jwt_issuer,
        "sub": sub,
        "role": role,
        "iat": now,
        "exp": now + ttl,
    }
    return jwt.encode(payload, signing_secret, algorithm="HS256")


def verify_token(token: str, secret: str | None = None) -> dict[str, Any]:
    """Verify HS256 JWT strictly (rejects alg=none, checks iss/exp/sub/role)."""
    if not token or not isinstance(token, str):
        raise UnauthorizedError("Unauthorized: missing JWT token")

    settings = get_settings()
    signing_secret = secret if secret is not None else settings.jwt_secret
    if not signing_secret:
        raise UnauthorizedError("Unauthorized: JWT_SECRET is not configured")

    try:
        header = jwt.get_unverified_header(token)
    except jwt.InvalidTokenError as exc:
        raise UnauthorizedError(f"Unauthorized: invalid JWT header ({exc})") from exc

    if header.get("alg") != "HS256":
        raise UnauthorizedError("Unauthorized: unsupported JWT algorithm")

    try:
        claims = jwt.decode(
            token,
            signing_secret,
            algorithms=["HS256"],
            issuer=settings.jwt_issuer,
            options={"require": ["exp", "sub", "role", "iss"]},
        )
    except jwt.InvalidTokenError as exc:
        raise UnauthorizedError(f"Unauthorized: invalid or expired JWT ({exc})") from exc

    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub.strip():
        raise UnauthorizedError("Unauthorized: invalid sub claim")

    role = claims.get("role")
    if not isinstance(role, str) or role not in VALID_ROLES:
        raise ForbiddenError(f"Forbidden: invalid role '{role}'")

    return claims


def extract_bearer_token(ctx: Any = None) -> str:
    """Extract bearer token from HTTP request ContextVar or MCP request context."""
    auth_header = current_auth_header.get()
    if not auth_header and ctx is not None:
        request_ctx = getattr(ctx, "request_context", None)
        request = getattr(request_ctx, "request", None) if request_ctx is not None else None
        headers = getattr(request, "headers", None) if request is not None else None
        if headers is not None:
            auth_header = headers.get("authorization") or headers.get("Authorization")

    if not auth_header or not isinstance(auth_header, str):
        raise UnauthorizedError("Unauthorized: missing Authorization header")

    parts = auth_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise UnauthorizedError("Unauthorized: expected 'Authorization: Bearer <token>'")

    return parts[1].strip()


def authorize_tool(tool_name: str, ctx: Any = None) -> dict[str, Any]:
    """Verify caller JWT and enforce TOOL_ROLES matrix for the given tool."""
    token = extract_bearer_token(ctx)
    claims = verify_token(token)
    role = claims["role"]
    allowed_roles = TOOL_ROLES.get(tool_name, frozenset())
    if role not in allowed_roles:
        AGENT_TOOL_DENIED_TOTAL.labels(tool=tool_name, role=role).inc()
        raise ForbiddenError(f"Forbidden: role '{role}' is not allowed to call '{tool_name}'")
    return claims
