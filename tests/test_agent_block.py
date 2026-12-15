"""Automated unit & integration tests for Block 1 (Agent role in TEAM.md).

Verifies:
- JWT HS256 auth, alg=none rejection, RBAC matrix, secret redaction
- sandbox-runner hardening flags, timeout cleanup, token auth, metrics
- agent-api login, /tools/call RBAC, /chat/resume viewer 403, HITL pre-validation,
  HITL approve/reject + deterministic idempotency_key, thread isolation, Prometheus metrics
"""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[1]
SERVICES_DIR = ROOT / "services"
AGENT_API_DIR = SERVICES_DIR / "agent-api"
SANDBOX_DIR = SERVICES_DIR / "sandbox-runner"

# Ensure shared and agent-api modules are importable
for p in (str(SERVICES_DIR), str(AGENT_API_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-key-at-least-32-chars!!")
os.environ.setdefault("SANDBOX_TOKEN", "test-sandbox-bearer-token-32chars!")
os.environ.setdefault("A2A_TOKEN", "test-a2a-bearer-token-32chars-xyz!")
os.environ.setdefault("ANALYST_PASSWORD", "analyst-secret-pw")
os.environ.setdefault("VIEWER_PASSWORD", "viewer-secret-pw")
os.environ.setdefault("ALLOW_INMEMORY_CHECKPOINTER", "true")

from shared.auth import (  # noqa: E402
    AuthError,
    can_approve,
    is_tool_allowed,
    issue_token,
    normalize_tool_name,
    redact_secrets,
    verify_token,
)


_LOADED_MODULES: dict[str, Any] = {}


def _load_module(name: str, file_path: Path) -> Any:
    key = str(file_path.resolve())
    if key in _LOADED_MODULES:
        return _LOADED_MODULES[key]
    spec = importlib.util.spec_from_file_location(name, str(file_path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _LOADED_MODULES[key] = mod
    return mod


# ---------------------------------------------------------------------------
# 1. Shared JWT & RBAC tests
# ---------------------------------------------------------------------------


def test_jwt_issue_and_verify_roundtrip() -> None:
    token = issue_token(sub="analyst", role="analyst", ttl=300)
    claims = verify_token(token)
    assert claims.sub == "analyst"
    assert claims.role == "analyst"
    assert claims.exp > claims.iat


def test_jwt_rejects_alg_none() -> None:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "none", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(
        json.dumps({"iss": "vin-day28", "sub": "admin", "role": "admin", "iat": int(time.time()), "exp": int(time.time()) + 300}).encode()
    ).rstrip(b"=").decode()
    forged = f"{header}.{payload}."
    with pytest.raises(AuthError) as exc_info:
        verify_token(forged)
    assert exc_info.value.status_code == 401


def test_rbac_matrix_and_helpers() -> None:
    assert is_tool_allowed("read_crm", "viewer") is True
    assert is_tool_allowed("read_erp", "viewer") is False
    assert is_tool_allowed("create_credit_request", "viewer") is False
    assert is_tool_allowed("ask_research_agent", "viewer") is False
    assert is_tool_allowed("run_python", "viewer") is True

    assert is_tool_allowed("read_erp", "analyst") is True
    assert is_tool_allowed("create_credit_request", "analyst") is True
    assert is_tool_allowed("ask_research_agent", "analyst") is True
    assert is_tool_allowed("search_documents", "research") is True
    assert is_tool_allowed("read_crm", "research") is False

    assert can_approve("viewer") is False
    assert can_approve("research") is False
    assert can_approve("analyst") is True
    assert can_approve("admin") is True

    assert normalize_tool_name("mcp_data-read_crm") == "read_crm"
    assert normalize_tool_name("mcp_actions-create_credit_request") == "create_credit_request"
    assert normalize_tool_name("query_gold") == "query_gold"


def test_secret_redaction() -> None:
    raw = "Authorization: Bearer supersecret123 key=sk-or-v1-abcdef1234567890 password=my_pw"
    cleaned = redact_secrets(raw)
    assert "supersecret123" not in cleaned
    assert "sk-or-v1-abcdef1234567890" not in cleaned
    assert "my_pw" not in cleaned


# ---------------------------------------------------------------------------
# 2. sandbox-runner tests (mocked Docker SDK)
# ---------------------------------------------------------------------------


def test_sandbox_runner_hardening_and_auth() -> None:
    from fastapi.testclient import TestClient

    sb_mod = _load_module("sandbox_app_test", SANDBOX_DIR / "app.py")

    fake_container = MagicMock()
    fake_container.wait.return_value = {"StatusCode": 0}
    fake_container.attrs = {"State": {"OOMKilled": False}, "HostConfig": {"Runtime": "runc"}}
    fake_container.logs.side_effect = [b"5050\n", b""]

    fake_docker = MagicMock()
    fake_docker.info.return_value = {"Runtimes": {"runc": {}}, "DefaultRuntime": "runc"}
    fake_docker.containers.create.return_value = fake_container

    sb_mod._docker_client = fake_docker
    sb_mod._resolved_runtime = None

    client = TestClient(sb_mod.app)

    # Health & metrics are public
    assert client.get("/health").status_code == 200

    # Missing / wrong bearer token -> 401
    assert client.post("/run", json={"code": "print(1)"}).status_code == 401
    assert client.post("/run", headers={"Authorization": "Bearer wrong"}, json={"code": "print(1)"}).status_code == 401

    # Valid run checks all hardening flags
    headers = {"Authorization": f"Bearer {os.environ['SANDBOX_TOKEN']}"}
    resp = client.post("/run", headers=headers, json={"code": "print(sum(range(1, 101)))"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["exit_code"] == 0
    assert body["timed_out"] is False
    assert body["stdout"].strip() == "5050"
    assert body["runtime"] == "runc"

    _, kwargs = fake_docker.containers.create.call_args
    assert kwargs["network_mode"] == "none"
    assert kwargs["read_only"] is True
    assert kwargs["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in kwargs["security_opt"]
    assert kwargs["user"] == "65534:65534"
    assert kwargs["mem_limit"] == kwargs["memswap_limit"]
    assert "noexec" in kwargs["tmpfs"]["/tmp"]
    fake_container.remove.assert_called_once_with(force=True)

    # Metrics recorded
    metrics_text = client.get("/metrics").text
    assert "day28_sandbox_runs_total" in metrics_text


def test_sandbox_runner_timeout_kills_and_removes_container() -> None:
    from fastapi.testclient import TestClient

    sb_mod = _load_module("sandbox_app_timeout_test", SANDBOX_DIR / "app.py")

    fake_container = MagicMock()
    fake_container.wait.side_effect = TimeoutError("Read timed out")
    fake_container.attrs = {"State": {"OOMKilled": False}, "HostConfig": {"Runtime": "runsc"}}
    fake_container.logs.side_effect = [b"", b""]

    fake_docker = MagicMock()
    fake_docker.info.return_value = {"Runtimes": {"runsc": {}, "runc": {}}, "DefaultRuntime": "runc"}
    fake_docker.containers.create.return_value = fake_container

    sb_mod._docker_client = fake_docker
    sb_mod._resolved_runtime = None

    client = TestClient(sb_mod.app)
    headers = {"Authorization": f"Bearer {os.environ['SANDBOX_TOKEN']}"}
    resp = client.post("/run", headers=headers, json={"code": "while True: pass"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["timed_out"] is True
    assert body["exit_code"] == 137
    assert body["runtime"] == "runsc"
    fake_container.kill.assert_called_once()
    fake_container.remove.assert_called_once_with(force=True)


# ---------------------------------------------------------------------------
# 3. agent-api tests (login, RBAC, HITL, idempotency, thread isolation)
# ---------------------------------------------------------------------------


def test_credit_request_pre_validation_and_idempotency() -> None:
    from tools import compute_idempotency_key, validate_credit_request_args

    assert validate_credit_request_args("N/A", 100_000_000, "Lý do") is not None
    assert validate_credit_request_args("C-1001", 0, "Lý do") is not None
    assert validate_credit_request_args("C-1001", 6_000_000_000, "Lý do") is not None
    assert validate_credit_request_args("C-1001", 100_000_000, " ") is not None
    assert validate_credit_request_args("C-1001", 200_000_000, "Mở rộng chi nhánh") is None

    k1 = compute_idempotency_key("analyst:th-1", "C-1001", 200_000_000, "Mở rộng chi nhánh")
    k2 = compute_idempotency_key("analyst:th-1", "c-1001 ", 200_000_000, "  Mở rộng chi nhánh ")
    k3 = compute_idempotency_key("analyst:th-1", "C-1001", 300_000_000, "Mở rộng chi nhánh")
    assert 8 <= len(k1) <= 80
    assert k1 == k2
    assert k1 != k3


def test_agent_api_auth_rbac_hitl_and_threads() -> None:
    from fastapi.testclient import TestClient
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage
    from langgraph.checkpoint.memory import MemorySaver

    import app as agent_app_mod
    from agent_runtime import AgentRuntime

    mock_mcp = MagicMock()
    mock_mcp.call_tool.side_effect = lambda short_name, arguments, role, user_jwt, traceparent=None: (
        {
            "request_id": "R-9001",
            "status": "submitted",
            "created": True,
            "idempotent_replay": False,
            "idempotency_key": arguments.get("idempotency_key"),
        }
        if short_name == "create_credit_request"
        else {"account_id": "C-1001", "display_name": "Công ty TNHH Sao Việt", "credit_vnd": 300_000_000}
    )

    # Scripted model: turn 1 calls create_credit_request -> triggers HITL interrupt;
    # after resume, model replies with final Vietnamese confirmation.
    class ScriptedToolModel(GenericFakeChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

    responses = iter(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "create_credit_request",
                        "args": {
                            "account_id": "C-1001",
                            "requested_vnd": 500_000_000,
                            "reason": "Khách thanh toán đúng hạn",
                        },
                        "id": "call_hitl_1",
                    }
                ],
            ),
            AIMessage(content="Đã tạo yêu cầu nâng hạn mức R-9001 cho C-1001 thành công."),
        ]
    )

    test_runtime = AgentRuntime(
        mcp_client=mock_mcp,
        model_factory=lambda _tp: ScriptedToolModel(messages=responses),
        checkpointer=MemorySaver(),
    )
    agent_app_mod.runtime = test_runtime

    client = TestClient(agent_app_mod.app)

    # 1. Login analyst & viewer + bad password
    assert client.post("/auth/login", json={"username": "analyst", "password": "wrong"}).status_code == 401
    analyst_tok = client.post(
        "/auth/login", json={"username": "analyst", "password": os.environ["ANALYST_PASSWORD"]}
    ).json()["access_token"]
    viewer_tok = client.post(
        "/auth/login", json={"username": "viewer", "password": os.environ["VIEWER_PASSWORD"]}
    ).json()["access_token"]

    analyst_h = {"Authorization": f"Bearer {analyst_tok}"}
    viewer_h = {"Authorization": f"Bearer {viewer_tok}"}

    # 2. Direct /tools/call RBAC
    assert client.post("/tools/call", headers=viewer_h, json={"tool": "read_erp", "args": {}}).status_code == 403
    assert client.post("/tools/call", headers=viewer_h, json={"tool": "create_credit_request", "args": {}}).status_code == 403
    assert client.post("/tools/call", headers=analyst_h, json={"tool": "unknown_tool", "args": {}}).status_code == 404
    ok_crm = client.post("/tools/call", headers=viewer_h, json={"tool": "read_crm", "args": {"account_id": "C-1001"}})
    assert ok_crm.status_code == 200
    assert ok_crm.json()["result"]["account_id"] == "C-1001"

    # 3. HITL chat -> approval_required
    from prometheus_client import REGISTRY
    writes_before = REGISTRY.get_sample_value(
        "day28_agent_tool_calls_total", {"tool": "create_credit_request", "outcome": "ok"}
    ) or 0
    successes_before = REGISTRY.get_sample_value("day28_agent_chats_total", {"outcome": "ok"}) or 0
    chat_res = client.post(
        "/chat",
        headers=analyst_h,
        json={"message": "Tạo yêu cầu nâng hạn mức 500 triệu cho C-1001, lý do khách thanh toán đúng hạn", "thread_id": "t-hitl"},
    )
    assert chat_res.status_code == 200
    chat_data = chat_res.json()
    assert chat_data["status"] == "approval_required"
    assert chat_data["interrupt"]["account_id"] == "C-1001"
    assert chat_data["interrupt"]["requested_vnd"] == 500_000_000
    assert (REGISTRY.get_sample_value(
        "day28_agent_tool_calls_total", {"tool": "create_credit_request", "outcome": "ok"}
    ) or 0) == writes_before
    assert REGISTRY.get_sample_value("day28_agent_chats_total", {"outcome": "ok"}) == successes_before + 1

    # 4. Viewer CANNOT approve (must be 403)
    viewer_resume = client.post(
        "/chat/resume",
        headers=viewer_h,
        json={"thread_id": "t-hitl", "approve": True},
    )
    assert viewer_resume.status_code == 403

    # 5. Analyst approves -> executes create_credit_request with deterministic idempotency_key
    resume_res = client.post(
        "/chat/resume",
        headers=analyst_h,
        json={"thread_id": "t-hitl", "approve": True},
    )
    assert resume_res.status_code == 200
    resume_data = resume_res.json()
    assert resume_data["status"] == "done"
    assert "R-9001" in resume_data["answer"]
    assert "create_credit_request" in resume_data["tool_calls"]
    assert REGISTRY.get_sample_value(
        "day28_agent_tool_calls_total", {"tool": "create_credit_request", "outcome": "ok"}
    ) == writes_before + 1

    # 6. Thread isolation: analyst sees thread, viewer gets 404
    t_owner = client.get("/threads/t-hitl", headers=analyst_h)
    assert t_owner.status_code == 200
    assert t_owner.json()["messages"] >= 2
    assert client.get("/threads/t-hitl", headers=viewer_h).status_code == 404

    # 7. Required Prometheus metrics exposed
    metrics_text = client.get("/metrics").text
    assert "day28_agent_chats_total" in metrics_text
    assert "day28_agent_chat_seconds" in metrics_text
    assert "day28_agent_tool_denied_total" in metrics_text
    assert "day28_agent_tool_calls_total" in metrics_text


def test_tool_execution_metrics_count_errors_and_timeouts(monkeypatch) -> None:
    from prometheus_client import REGISTRY
    import tools
    claims = verify_token(issue_token(sub="analyst", role="analyst", ttl=300))
    client = MagicMock()

    def counter(tool, outcome):
        return REGISTRY.get_sample_value("day28_agent_tool_calls_total", {"tool": tool, "outcome": outcome}) or 0

    for error, outcome in [(RuntimeError("upstream unavailable"), "error"), (PermissionError("forbidden"), "denied")]:
        before = counter("read_crm", outcome)
        client.call_tool.side_effect = error
        with pytest.raises(type(error)):
            tools.execute_direct_tool("read_crm", {}, claims, client)
        assert counter("read_crm", outcome) == before + 1
    before = counter("run_python", "timeout")
    monkeypatch.setattr(tools, "call_sandbox_python", lambda code: {"exit_code": 137, "timed_out": True})
    tools.execute_direct_tool("run_python", {"code": "while True: pass"}, claims, client)
    assert counter("run_python", "timeout") == before + 1
