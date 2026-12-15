"""FastAPI Agent API service (port 28101).

Contract (docs/API-SPEC.md):
- GET  /health
- POST /auth/login       -> {access_token, token_type, role} (401 on wrong creds)
- POST /chat             -> {thread_id, status, answer, tool_calls, denied_tools, interrupt?}
- POST /chat/resume      -> analyst/admin only (viewer -> 403)
- GET  /threads/{id}     -> {thread_id, messages, checkpoint_id, last} (404 if not owned/missing)
- POST /tools/call       -> {tool, result} (403 forbidden, 404 unknown tool)
- GET  /sandbox/probe    -> {kernel, runtime}
- GET  /metrics          -> Prometheus metrics:
      day28_agent_chats_total{outcome}
      day28_agent_chat_seconds
      day28_agent_tool_denied_total{tool,role}
"""

from __future__ import annotations

import hmac
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field

from agent_runtime import AgentRuntime
from agent_metrics import AGENT_CHATS_TOTAL, AGENT_CHAT_SECONDS, AGENT_TOOL_DENIED_TOTAL
from shared.auth import (
    TOOL_ROLES,
    AuthError,
    UserClaims,
    can_approve,
    is_tool_allowed,
    issue_token,
    redact_secrets,
    verify_authorization_header,
)
from tools import call_sandbox_probe, execute_direct_tool

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s [agent-api] %(message)s",
)
logger = logging.getLogger("agent-api")

runtime = AgentRuntime()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    runtime.startup()
    try:
        yield
    finally:
        runtime.shutdown()


app = FastAPI(title="day28-agent-api", version="1.0.0", lifespan=lifespan)


def require_user(authorization: str | None = Header(default=None)) -> UserClaims:
    try:
        return verify_authorization_header(authorization)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


def _record_tool_denied(tool_name: str, role: str) -> None:
    AGENT_TOOL_DENIED_TOTAL.labels(tool=tool_name, role=role).inc()


# --- Request / Response models ---


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1)
    password: str = Field(..., min_length=1)


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    role: str


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=8000)
    thread_id: str | None = Field(default=None, max_length=128)


class ResumeRequest(BaseModel):
    thread_id: str = Field(..., min_length=1, max_length=128)
    approve: bool


class ChatResponse(BaseModel):
    thread_id: str
    status: str
    answer: str
    tool_calls: list[str]
    denied_tools: list[str]
    interrupt: dict[str, Any] | None = None


class ToolCallRequest(BaseModel):
    tool: str = Field(..., min_length=1)
    args: dict[str, Any] = Field(default_factory=dict)


class ToolCallResponse(BaseModel):
    tool: str
    result: Any


# --- Routes ---


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/metrics")
def metrics() -> Response:
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/auth/login", response_model=LoginResponse)
def login(req: LoginRequest) -> LoginResponse:
    users: dict[str, tuple[str, str]] = {
        "analyst": (os.environ.get("ANALYST_PASSWORD", ""), "analyst"),
        "viewer": (os.environ.get("VIEWER_PASSWORD", ""), "viewer"),
    }
    admin_pw = os.environ.get("ADMIN_PASSWORD", "")
    if admin_pw:
        users["admin"] = (admin_pw, "admin")

    entry = users.get(req.username)
    if entry is None:
        raise HTTPException(status_code=401, detail="Invalid credentials")

    expected_pw, role = entry
    if not expected_pw or not hmac.compare_digest(req.password.encode("utf-8"), expected_pw.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Invalid credentials")

    ttl = int(os.environ.get("JWT_TTL_SECONDS", "3600"))
    token = issue_token(sub=req.username, role=role, ttl=ttl)
    return LoginResponse(access_token=token, token_type="bearer", role=role)


@app.post("/chat", response_model=ChatResponse)
def chat(req: ChatRequest, claims: UserClaims = Depends(require_user)) -> ChatResponse:
    thread_id = req.thread_id or f"th-{uuid.uuid4().hex[:12]}"
    started = time.monotonic()
    try:
        res = runtime.chat(
            claims=claims,
            thread_id=thread_id,
            message=req.message,
            on_tool_denied=_record_tool_denied,
        )
        # Pausing for human approval is a successfully handled turn.
        AGENT_CHATS_TOTAL.labels(outcome="ok").inc()
        return ChatResponse(**res)
    except HTTPException:
        AGENT_CHATS_TOTAL.labels(outcome="error").inc()
        raise
    except Exception as exc:
        AGENT_CHATS_TOTAL.labels(outcome="error").inc()
        logger.error("Chat error on thread %s: %s", thread_id, redact_secrets(str(exc)))
        raise HTTPException(status_code=500, detail="Agent execution failed") from exc
    finally:
        AGENT_CHAT_SECONDS.observe(time.monotonic() - started)


@app.post("/chat/resume", response_model=ChatResponse)
def chat_resume(req: ResumeRequest, claims: UserClaims = Depends(require_user)) -> ChatResponse:
    if not can_approve(claims.role):
        _record_tool_denied("create_credit_request", claims.role)
        raise HTTPException(
            status_code=403,
            detail=f"Role '{claims.role}' is not allowed to approve or reject requests",
        )

    started = time.monotonic()
    try:
        res = runtime.resume(
            claims=claims,
            thread_id=req.thread_id,
            approve=req.approve,
            on_tool_denied=_record_tool_denied,
        )
        AGENT_CHATS_TOTAL.labels(outcome="ok").inc()
        return ChatResponse(**res)
    except HTTPException:
        AGENT_CHATS_TOTAL.labels(outcome="error").inc()
        raise
    except Exception as exc:
        AGENT_CHATS_TOTAL.labels(outcome="error").inc()
        logger.error("Resume error on thread %s: %s", req.thread_id, redact_secrets(str(exc)))
        raise HTTPException(status_code=500, detail="Agent resume failed") from exc
    finally:
        AGENT_CHAT_SECONDS.observe(time.monotonic() - started)


@app.get("/threads/{thread_id}")
def get_thread(thread_id: str, claims: UserClaims = Depends(require_user)) -> dict[str, Any]:
    state = runtime.get_thread_state(claims=claims, thread_id=thread_id)
    if state is None:
        raise HTTPException(status_code=404, detail="Thread not found")
    return state


@app.post("/tools/call", response_model=ToolCallResponse)
def call_tool_direct(req: ToolCallRequest, claims: UserClaims = Depends(require_user)) -> ToolCallResponse:
    if req.tool not in TOOL_ROLES:
        raise HTTPException(status_code=404, detail=f"Unknown tool: {req.tool}")
    if not is_tool_allowed(req.tool, claims.role):
        _record_tool_denied(req.tool, claims.role)
        raise HTTPException(
            status_code=403,
            detail=f"Role '{claims.role}' is forbidden from calling tool '{req.tool}'",
        )
    try:
        result = execute_direct_tool(
            tool_name=req.tool,
            args=req.args,
            claims=claims,
            mcp_client=runtime.mcp_client,
        )
        return ToolCallResponse(tool=req.tool, result=result)
    except PermissionError as exc:
        _record_tool_denied(req.tool, claims.role)
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("Direct tool '%s' error: %s", req.tool, redact_secrets(str(exc)))
        raise HTTPException(status_code=502, detail=f"Tool call failed: {redact_secrets(str(exc))}") from exc


@app.get("/sandbox/probe")
def sandbox_probe(_claims: UserClaims = Depends(require_user)) -> dict[str, Any]:
    try:
        return call_sandbox_probe()
    except Exception as exc:
        logger.error("Sandbox probe failed: %s", redact_secrets(str(exc)))
        raise HTTPException(status_code=502, detail="Sandbox probe failed") from exc
