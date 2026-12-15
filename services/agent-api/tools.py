"""Agent tools: MCP wrappers, RBAC denied wrappers, HITL credit request, sandbox run_python, A2A research."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx
from langchain_core.tools import StructuredTool
from langgraph.types import interrupt
from pydantic import BaseModel, Field

from mcp_client import MCPGatewayClient
from agent_metrics import AGENT_TOOL_CALLS_TOTAL, tool_outcome
from shared.auth import UserClaims, is_tool_allowed, redact_secrets

logger = logging.getLogger("agent-api.tools")

SANDBOX_URL = os.environ.get("SANDBOX_RUNNER_URL", "http://sandbox-runner:8000").rstrip("/")
RESEARCH_AGENT_URL = os.environ.get("RESEARCH_AGENT_URL", "http://research-agent:8000").rstrip("/")
EXTERNAL_TOOL_TIMEOUT = float(os.environ.get("EXTERNAL_TOOL_TIMEOUT", "35"))

ACCOUNT_ID_RE = re.compile(r"^C-\d+$")
MAX_CREDIT_REQUEST_VND = 5_000_000_000


@dataclass
class TurnTracker:
    """Captures tool calls and denied tools for a single /chat or /chat/resume turn."""

    tool_calls: list[str] = field(default_factory=list)
    denied_tools: list[str] = field(default_factory=list)
    on_tool_denied: Callable[[str, str], None] | None = None
    on_tool_span: Callable[[str, dict[str, Any], Any, str | None], None] | None = None

    def record_call(self, short_name: str) -> None:
        self.tool_calls.append(short_name)

    def record_denied(self, short_name: str, role: str) -> None:
        if short_name not in self.denied_tools:
            self.denied_tools.append(short_name)
        if self.on_tool_denied is not None:
            self.on_tool_denied(short_name, role)


def compute_idempotency_key(
    thread_key: str,
    account_id: str,
    requested_vnd: int,
    reason: str,
) -> str:
    """Deterministic idempotency key (8..80 chars) derived from user intent, not call attempt."""
    canonical = f"{thread_key}|{account_id.strip().upper()}|{int(requested_vnd)}|{reason.strip()}"
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]
    return f"idem-{digest}"


def validate_credit_request_args(account_id: str, requested_vnd: int, reason: str) -> str | None:
    """Validate credit request parameters BEFORE interrupting for human approval."""
    if not isinstance(account_id, str) or not ACCOUNT_ID_RE.match(account_id.strip()):
        return (
            "THAM SỐ KHÔNG HỢP LỆ: mã khách hàng (account_id) phải có định dạng C-<số>, "
            "ví dụ C-1001."
        )
    if not isinstance(requested_vnd, int) or requested_vnd <= 0:
        return "THAM SỐ KHÔNG HỢP LỆ: số tiền đề nghị (requested_vnd) phải là số nguyên dương (> 0 VND)."
    if requested_vnd > MAX_CREDIT_REQUEST_VND:
        return (
            f"THAM SỐ KHÔNG HỢP LỆ: số tiền đề nghị ({requested_vnd:,} VND) vượt quá giới hạn tối đa "
            f"{MAX_CREDIT_REQUEST_VND:,} VND mỗi yêu cầu."
        )
    if not isinstance(reason, str) or len(reason.strip()) < 3:
        return "THAM SỐ KHÔNG HỢP LỆ: cần cung cấp lý do nâng hạn mức rõ ràng (tối thiểu 3 ký tự)."
    return None


def call_sandbox_python(code: str) -> dict[str, Any]:
    """Call sandbox-runner POST /run with SANDBOX_TOKEN."""
    token = os.environ.get("SANDBOX_TOKEN", "")
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    with httpx.Client(timeout=EXTERNAL_TOOL_TIMEOUT) as client:
        resp = client.post(f"{SANDBOX_URL}/run", headers=headers, json={"code": code})
        resp.raise_for_status()
        return resp.json()


def call_sandbox_probe() -> dict[str, Any]:
    """Call sandbox-runner GET /probe with SANDBOX_TOKEN."""
    token = os.environ.get("SANDBOX_TOKEN", "")
    headers = {"Authorization": f"Bearer {token}"}
    with httpx.Client(timeout=EXTERNAL_TOOL_TIMEOUT) as client:
        resp = client.get(f"{SANDBOX_URL}/probe", headers=headers)
        resp.raise_for_status()
        return resp.json()


def call_research_agent_a2a(question: str) -> dict[str, Any]:
    """Call research-agent A2A JSON-RPC endpoint with A2A_TOKEN."""
    token = os.environ.get("A2A_TOKEN", "")
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    payload = {
        "jsonrpc": "2.0",
        "id": f"a2a-{uuid.uuid4().hex[:8]}",
        "method": "message/send",
        "params": {
            "message": {
                "role": "user",
                "parts": [{"kind": "text", "text": question}],
            }
        },
    }
    with httpx.Client(timeout=EXTERNAL_TOOL_TIMEOUT) as client:
        resp = client.post(f"{RESEARCH_AGENT_URL}/", headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()

    if "error" in data and data["error"]:
        raise RuntimeError(f"A2A error: {data['error']}")

    task = data.get("result") or {}
    status = (task.get("status") or {}).get("state", "unknown")
    answer = ""
    sources: list[str] = []
    for artifact in task.get("artifacts") or []:
        name = artifact.get("name")
        for part in artifact.get("parts") or []:
            if name == "answer" and "text" in part:
                answer = part["text"]
            elif name == "sources":
                if isinstance(part.get("data"), dict):
                    sources = part["data"].get("sources") or []
                elif isinstance(part.get("text"), str):
                    sources = [part["text"]]
    if status == "failed":
        msg_parts = ((task.get("status") or {}).get("message") or {}).get("parts") or []
        err_text = " ".join(p.get("text", "") for p in msg_parts if isinstance(p, dict))
        return {"status": "failed", "error": err_text or "Research agent task failed"}
    return {"status": status, "answer": answer, "sources": sources}


# --- Pydantic input schemas for all 10 tools ---


class DescribeDatasetInput(BaseModel):
    name: str | None = Field(default=None, description="Tên bảng/tập dữ liệu (tùy chọn)")


class ReadCrmInput(BaseModel):
    account_id: str | None = Field(default=None, description="Mã khách hàng, ví dụ C-1001")
    region: str | None = Field(default=None, description="Vùng địa lý")
    segment: str | None = Field(default=None, description="Phân khúc: sme, mid, enterprise")
    limit: int = Field(default=20, ge=1, le=100, description="Số dòng tối đa")


class ReadErpInput(BaseModel):
    account_id: str | None = Field(default=None, description="Mã khách hàng, ví dụ C-1001")
    kind: str = Field(default="orders", description="Loại dữ liệu ERP: orders hoặc credit_requests")
    status: str | None = Field(default=None, description="Trạng thái lọc (tùy chọn)")
    limit: int = Field(default=20, ge=1, le=100, description="Số dòng tối đa")


class QueryGoldInput(BaseModel):
    view: str = Field(default="account_facts", description="account_facts hoặc region_summary")
    account_id: str | None = Field(default=None, description="Mã khách hàng (khi view=account_facts)")


class GetLineageInput(BaseModel):
    limit: int = Field(default=10, ge=1, le=50, description="Số sự kiện lineage gần nhất")


class SearchDocumentsInput(BaseModel):
    query: str = Field(..., min_length=1, description="Câu hỏi/từ khóa tìm kiếm chính sách")
    top_k: int = Field(default=4, ge=1, le=10, description="Số tài liệu trả về")
    category: str | None = Field(default=None, description="Nhóm tài liệu (credit, order, data, ops, privacy, agent, vendor)")


class GetDocumentInput(BaseModel):
    doc_id: str = Field(..., min_length=1, description="Mã tài liệu, ví dụ DOC-CREDIT-01")


class CreateCreditRequestInput(BaseModel):
    account_id: str = Field(..., description="Mã khách hàng đúng dạng C-<số>, ví dụ C-1001")
    requested_vnd: int = Field(..., description="Số tiền hạn mức đề nghị bằng VND (> 0, <= 5.000.000.000)")
    reason: str = Field(..., description="Lý do nâng hạn mức tín dụng")


class RunPythonInput(BaseModel):
    code: str = Field(..., min_length=1, max_length=8000, description="Đoạn mã Python cần chạy trong sandbox không mạng")


class AskResearchAgentInput(BaseModel):
    question: str = Field(..., min_length=1, description="Câu hỏi nghiên cứu chính sách gửi tới research-agent qua A2A")


TOOL_SPECS: dict[str, tuple[type[BaseModel], str]] = {
    "describe_dataset": (
        DescribeDatasetInput,
        "Mô tả schema và thông tin các bảng dữ liệu CRM, ERP, Gold.",
    ),
    "read_crm": (
        ReadCrmInput,
        "Đọc thông tin khách hàng từ CRM (tên, vùng, phân khúc, hạn mức tín dụng). Quyền: viewer, analyst, admin.",
    ),
    "read_erp": (
        ReadErpInput,
        "Đọc đơn hàng (orders) hoặc yêu cầu hạn mức (credit_requests) từ ERP. Chỉ dành cho analyst/admin.",
    ),
    "query_gold": (
        QueryGoldInput,
        "Truy vấn tầng Gold lakehouse (account_facts hoặc region_summary) kèm gold_version.",
    ),
    "get_lineage": (
        GetLineageInput,
        "Lấy lịch sử OpenLineage và thông tin phiên bản dữ liệu Gold mới nhất.",
    ),
    "search_documents": (
        SearchDocumentsInput,
        "Tìm kiếm ngữ nghĩa trong kho tài liệu chính sách nội bộ (Qdrant, lọc theo vai trò).",
    ),
    "get_document": (
        GetDocumentInput,
        "Đọc toàn văn một tài liệu chính sách theo mã doc_id (ví dụ DOC-VENDOR-07).",
    ),
    "create_credit_request": (
        CreateCreditRequestInput,
        "Tạo yêu cầu nâng hạn mức tín dụng vào ERP (cần người duyệt analyst/admin, idempotent). "
        "CHỈ gọi khi người dùng nêu rõ mã khách C-xxxx, số tiền VND và lý do.",
    ),
    "run_python": (
        RunPythonInput,
        "Chạy mã Python trong sandbox cô lập không có mạng để tính toán (tổng, số nguyên tố, thống kê).",
    ),
    "ask_research_agent": (
        AskResearchAgentInput,
        "Gửi câu hỏi nghiên cứu chính sách sang research-agent qua giao thức A2A. Chỉ dành cho analyst/admin.",
    ),
}


def execute_direct_tool(
    tool_name: str,
    args: dict[str, Any],
    claims: UserClaims,
    mcp_client: MCPGatewayClient,
    traceparent: str | None = None,
) -> Any:
    """Direct tool execution used by POST /tools/call (after RBAC check)."""
    try:
        if tool_name == "run_python":
            result = call_sandbox_python(str(args.get("code", "")))
        elif tool_name == "ask_research_agent":
            result = call_research_agent_a2a(str(args.get("question", "")))
        else:
            result = mcp_client.call_tool(
                short_name=tool_name, arguments=args, role=claims.role,
                user_jwt=claims.raw_token, traceparent=traceparent,
            )
    except PermissionError:
        AGENT_TOOL_CALLS_TOTAL.labels(tool=tool_name, outcome="denied").inc()
        raise
    except Exception:
        AGENT_TOOL_CALLS_TOTAL.labels(tool=tool_name, outcome="error").inc()
        raise
    AGENT_TOOL_CALLS_TOTAL.labels(tool=tool_name, outcome=tool_outcome(result)).inc()
    return result


def _format_tool_output(result: Any) -> str:
    if isinstance(result, str):
        return result
    return json.dumps(result, ensure_ascii=False)


def build_agent_tools(
    claims: UserClaims,
    thread_key: str,
    mcp_client: MCPGatewayClient,
    tracker: TurnTracker,
    traceparent: str | None = None,
) -> list[StructuredTool]:
    """Build all 10 tools for the agent, replacing unauthorized tools with safe denied wrappers
    and wrapping create_credit_request with HITL interrupt + deterministic idempotency."""
    tools: list[StructuredTool] = []

    for tool_name, (schema_cls, description) in TOOL_SPECS.items():
        if not is_tool_allowed(tool_name, claims.role):
            def _make_denied_fn(t_name: str, role: str) -> Callable[..., str]:
                def _denied(**kwargs: Any) -> str:
                    tracker.record_denied(t_name, role)
                    msg = f"TỪ CHỐI: Vai trò '{role}' không có quyền gọi công cụ '{t_name}'."
                    if tracker.on_tool_span:
                        tracker.on_tool_span(t_name, kwargs, msg, "denied")
                    return msg
                return _denied

            tools.append(
                StructuredTool.from_function(
                    func=_make_denied_fn(tool_name, claims.role),
                    name=tool_name,
                    description=description,
                    args_schema=schema_cls,
                )
            )
            continue

        if tool_name == "create_credit_request":
            def _hitl_create_credit_request(account_id: str, requested_vnd: int, reason: str) -> str:
                # 1. Validate parameters BEFORE interrupting
                validation_err = validate_credit_request_args(account_id, requested_vnd, reason)
                if validation_err:
                    return validation_err

                norm_account = account_id.strip().upper()
                norm_reason = reason.strip()

                # 2. Interrupt for human approval (saved in Postgres checkpointer)
                decision = interrupt(
                    {
                        "action": "create_credit_request",
                        "account_id": norm_account,
                        "requested_vnd": int(requested_vnd),
                        "reason": norm_reason,
                        "message": (
                            f"Cần phê duyệt nâng hạn mức cho khách hàng {norm_account} "
                            f"lên {int(requested_vnd):,} VND. Lý do: {norm_reason}"
                        ),
                    }
                )

                # 3. After resume: only write if explicitly approved
                approved = bool(decision.get("approved")) if isinstance(decision, dict) else False
                if not approved:
                    msg = "Người duyệt đã từ chối yêu cầu nâng hạn mức. Không có bản ghi nào được tạo trong ERP."
                    if tracker.on_tool_span:
                        tracker.on_tool_span(
                            "create_credit_request",
                            {"account_id": norm_account, "requested_vnd": requested_vnd, "reason": norm_reason},
                            msg,
                            "rejected",
                        )
                    return msg

                tracker.record_call("create_credit_request")
                idem_key = compute_idempotency_key(thread_key, norm_account, int(requested_vnd), norm_reason)
                call_args = {
                    "account_id": norm_account,
                    "requested_vnd": int(requested_vnd),
                    "reason": norm_reason,
                    "idempotency_key": idem_key,
                }
                try:
                    result = execute_direct_tool(
                        tool_name="create_credit_request", args=call_args,
                        claims=claims, mcp_client=mcp_client, traceparent=traceparent,
                    )
                    out = _format_tool_output(result)
                    if tracker.on_tool_span:
                        tracker.on_tool_span("create_credit_request", call_args, out, None)
                    return out
                except PermissionError:
                    tracker.record_denied("create_credit_request", claims.role)
                    msg = "TỪ CHỐI: MCP server từ chối quyền tạo yêu cầu nâng hạn mức."
                    if tracker.on_tool_span:
                        tracker.on_tool_span("create_credit_request", call_args, msg, "denied")
                    return msg
                except Exception as exc:
                    err = f"LỖI khi tạo yêu cầu nâng hạn mức: {redact_secrets(str(exc))}"
                    if tracker.on_tool_span:
                        tracker.on_tool_span("create_credit_request", call_args, None, err)
                    return err

            tools.append(
                StructuredTool.from_function(
                    func=_hitl_create_credit_request,
                    name="create_credit_request",
                    description=description,
                    args_schema=schema_cls,
                )
            )
            continue

        def _make_allowed_fn(t_name: str) -> Callable[..., str]:
            def _run(**kwargs: Any) -> str:
                tracker.record_call(t_name)
                try:
                    result = execute_direct_tool(
                        tool_name=t_name,
                        args=kwargs,
                        claims=claims,
                        mcp_client=mcp_client,
                        traceparent=traceparent,
                    )
                    out = _format_tool_output(result)
                    if tracker.on_tool_span:
                        tracker.on_tool_span(t_name, kwargs, out, None)
                    return out
                except PermissionError:
                    tracker.record_denied(t_name, claims.role)
                    msg = f"TỪ CHỐI: Máy chủ công cụ từ chối quyền gọi '{t_name}'."
                    if tracker.on_tool_span:
                        tracker.on_tool_span(t_name, kwargs, msg, "denied")
                    return msg
                except Exception as exc:
                    err = f"LỖI công cụ '{t_name}': {redact_secrets(str(exc))}"
                    if tracker.on_tool_span:
                        tracker.on_tool_span(t_name, kwargs, None, err)
                    return err
            return _run

        tools.append(
            StructuredTool.from_function(
                func=_make_allowed_fn(tool_name),
                name=tool_name,
                description=description,
                args_schema=schema_cls,
            )
        )

    return tools
