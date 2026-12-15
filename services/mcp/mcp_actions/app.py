"""mcp-actions: Controlled, idempotent write MCP server for ERP credit requests."""

from __future__ import annotations

import hashlib
from typing import Any

from mcp.server.fastmcp import Context

from shared import db
from shared.auth import authorize_tool
from shared.metrics import track_tool_call
from shared.server import build_asgi_app, create_mcp_server

SERVER_NAME = "mcp-actions"
MAX_REQUESTED_VND = 5_000_000_000

mcp = create_mcp_server(SERVER_NAME)


def deterministic_request_id(idempotency_key: str) -> str:
    """Derive a deterministic R-<number> ID from the idempotency_key."""
    digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()
    num = (int(digest[:12], 16) % 900_000_000) + 100_000_000
    return f"R-{num}"


@mcp.tool()
def create_credit_request(
    account_id: str,
    requested_vnd: int,
    reason: str,
    idempotency_key: str,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Tạo yêu cầu nâng hạn mức tín dụng trong ERP (idempotent theo idempotency_key).

    Khi nào dùng: Chỉ gọi sau khi có đề xuất nâng hạn mức rõ ràng và đã được người có quyền phê duyệt.
    Tham số:
    - account_id: Mã khách hàng tồn tại trong crm.accounts (vd: 'C-1001').
    - requested_vnd: Số tiền đề xuất (số nguyên, 0 < requested_vnd <= 5.000.000.000).
    - reason: Lý do nâng hạn mức (1..1000 ký tự).
    - idempotency_key: Khóa chống trùng lặp (8..80 ký tự). Gửi lại cùng khóa sẽ trả về bản ghi cũ.
    Quyền: CHỈ analyst, admin (viewer và research bị từ chối).
    Trả về: {request_id, status, created, idempotent_replay}.
    """
    with track_tool_call(SERVER_NAME, "create_credit_request"):
        authorize_tool("create_credit_request", ctx)

        if not isinstance(account_id, str) or not account_id.strip():
            raise ValueError("Parameter 'account_id' must be a non-empty string")
        account_clean = account_id.strip()
        if len(account_clean) > 64:
            raise ValueError("Parameter 'account_id' must not exceed 64 characters")

        if isinstance(requested_vnd, bool) or not isinstance(requested_vnd, int):
            raise ValueError("Parameter 'requested_vnd' must be an integer")
        if requested_vnd <= 0 or requested_vnd > MAX_REQUESTED_VND:
            raise ValueError(
                f"Parameter 'requested_vnd' must be between 1 and {MAX_REQUESTED_VND}"
            )

        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("Parameter 'reason' must be a non-empty string")
        reason_clean = reason.strip()
        if len(reason_clean) > 1000:
            raise ValueError("Parameter 'reason' must not exceed 1000 characters")

        if not isinstance(idempotency_key, str):
            raise ValueError("Parameter 'idempotency_key' must be a string")
        key_clean = idempotency_key.strip()
        if len(key_clean) < 8 or len(key_clean) > 80:
            raise ValueError("Parameter 'idempotency_key' length must be between 8 and 80")

        request_id = deterministic_request_id(key_clean)

        with db.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM crm.accounts WHERE id = %s", (account_clean,))
                if cur.fetchone() is None:
                    raise ValueError(f"Account not found in CRM: {account_clean}")

                cur.execute(
                    """
                    INSERT INTO erp.credit_requests (
                        id, account_id, requested_vnd, reason, status, idempotency_key, updated_at
                    )
                    VALUES (%s, %s, %s, %s, 'submitted', %s, NOW())
                    ON CONFLICT (idempotency_key) DO NOTHING
                    RETURNING id, status
                    """,
                    (request_id, account_clean, requested_vnd, reason_clean, key_clean),
                )
                inserted = cur.fetchone()
                if inserted is not None:
                    conn.commit()
                    return {
                        "request_id": inserted[0],
                        "status": inserted[1],
                        "created": True,
                        "idempotent_replay": False,
                    }

                cur.execute(
                    "SELECT id, status FROM erp.credit_requests WHERE idempotency_key = %s",
                    (key_clean,),
                )
                existing = cur.fetchone()
                conn.commit()
                if existing is None:
                    raise RuntimeError("Idempotent lookup failed after insert conflict")
                return {
                    "request_id": existing[0],
                    "status": existing[1],
                    "created": False,
                    "idempotent_replay": True,
                }


app = build_asgi_app(mcp)
