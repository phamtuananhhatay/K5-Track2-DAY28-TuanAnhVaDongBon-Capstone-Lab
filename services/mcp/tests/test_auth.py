"""Tests for JWT validation and RBAC permission matrix."""

from __future__ import annotations

import base64
import json
import os
import time

import jwt
import pytest

from shared.auth import (
    TOOL_ROLES,
    ForbiddenError,
    UnauthorizedError,
    authorize_tool,
    current_auth_header,
    issue_token,
    verify_token,
)
from shared.metrics import AGENT_TOOL_DENIED_TOTAL
from tests.conftest import as_role


def _make_alg_none_token(payload: dict[str, object]) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "none", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    return f"{header}.{body}."


def test_issue_and_verify_hs256_token() -> None:
    token = issue_token(sub="user-1", role="analyst", ttl=300)
    claims = verify_token(token)
    assert claims["sub"] == "user-1"
    assert claims["role"] == "analyst"
    assert claims["iss"] == "vin-day28"


def test_reject_alg_none_token() -> None:
    now = int(time.time())
    token = _make_alg_none_token({"iss": "vin-day28", "sub": "u", "role": "admin", "iat": now, "exp": now + 60})
    with pytest.raises(UnauthorizedError):
        verify_token(token)


def test_reject_expired_token() -> None:
    token = issue_token(sub="user-1", role="viewer", ttl=-10)
    with pytest.raises(UnauthorizedError):
        verify_token(token)


def test_reject_wrong_issuer() -> None:
    now = int(time.time())
    token = jwt.encode(
        {"iss": "other-issuer", "sub": "u", "role": "viewer", "iat": now, "exp": now + 60},
        os.environ["JWT_SECRET"],
        algorithm="HS256",
    )
    with pytest.raises(UnauthorizedError):
        verify_token(token)


@pytest.mark.parametrize("missing_claim", ["exp", "sub", "role", "iss"])
def test_reject_missing_required_claims(missing_claim: str) -> None:
    now = int(time.time())
    payload: dict[str, object] = {
        "iss": "vin-day28",
        "sub": "u1",
        "role": "viewer",
        "iat": now,
        "exp": now + 60,
    }
    payload.pop(missing_claim)
    token = jwt.encode(payload, os.environ["JWT_SECRET"], algorithm="HS256")
    with pytest.raises(UnauthorizedError):
        verify_token(token)


def test_reject_unknown_role() -> None:
    now = int(time.time())
    token = jwt.encode(
        {"iss": "vin-day28", "sub": "u1", "role": "superuser", "iat": now, "exp": now + 60},
        os.environ["JWT_SECRET"],
        algorithm="HS256",
    )
    with pytest.raises(ForbiddenError):
        verify_token(token)


def test_authorize_tool_missing_or_malformed_header() -> None:
    token_ctx = current_auth_header.set(None)
    try:
        with pytest.raises(UnauthorizedError):
            authorize_tool("read_crm")
    finally:
        current_auth_header.reset(token_ctx)

    token_ctx = current_auth_header.set("Basic abc123")
    try:
        with pytest.raises(UnauthorizedError):
            authorize_tool("read_crm")
    finally:
        current_auth_header.reset(token_ctx)


@pytest.mark.parametrize("role", ["viewer", "analyst", "admin", "research"])
def test_rbac_matrix_all_tools_and_roles(role: str) -> None:
    for tool_name, allowed_roles in TOOL_ROLES.items():
        with as_role(role):
            if role in allowed_roles:
                claims = authorize_tool(tool_name)
                assert claims["role"] == role
            else:
                before = AGENT_TOOL_DENIED_TOTAL.labels(tool=tool_name, role=role)._value.get()
                with pytest.raises(ForbiddenError):
                    authorize_tool(tool_name)
                after = AGENT_TOOL_DENIED_TOTAL.labels(tool=tool_name, role=role)._value.get()
                assert after == before + 1
