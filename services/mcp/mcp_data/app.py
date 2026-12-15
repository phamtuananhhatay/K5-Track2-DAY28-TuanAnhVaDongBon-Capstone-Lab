"""mcp-data: Read-only MCP server for CRM, ERP, Gold lakehouse, and lineage."""

from __future__ import annotations

from typing import Any

import httpx
from mcp.server.fastmcp import Context

from shared import db
from shared.auth import authorize_tool
from shared.config import get_settings
from shared.metrics import track_tool_call
from shared.server import build_asgi_app, create_mcp_server

SERVER_NAME = "mcp-data"
VALID_SEGMENTS = frozenset({"sme", "mid", "enterprise"})
VALID_ERP_KINDS = frozenset({"orders", "credit_requests"})
VALID_ERP_STATUSES: dict[str, frozenset[str]] = {
    "orders": frozenset({"draft", "confirmed", "paid"}),
    "credit_requests": frozenset({"submitted", "approved", "rejected"}),
}
VALID_GOLD_VIEWS = frozenset({"account_facts", "region_summary"})

DATASET_CATALOG: dict[str, dict[str, Any]] = {
    "crm.accounts": {
        "name": "crm.accounts",
        "layer": "source_postgres",
        "description": "Danh sách khách hàng B2B (mã C-..., tên, vùng, phân khúc, hạn mức hiện tại).",
        "columns": ["id", "display_name", "region", "segment", "status", "credit_vnd", "updated_at"],
        "allowed_roles": ["viewer", "analyst", "admin"],
    },
    "erp.orders": {
        "name": "erp.orders",
        "layer": "source_postgres",
        "description": "Đơn hàng của khách hàng trong ERP (mã O-..., giá trị VND, trạng thái).",
        "columns": ["id", "account_id", "amount_vnd", "status", "updated_at"],
        "allowed_roles": ["analyst", "admin"],
    },
    "erp.credit_requests": {
        "name": "erp.credit_requests",
        "layer": "source_postgres",
        "description": "Yêu cầu nâng hạn mức tín dụng trong ERP (mã R-..., số tiền, lý do, trạng thái).",
        "columns": ["id", "account_id", "requested_vnd", "reason", "status", "idempotency_key", "updated_at"],
        "allowed_roles": ["analyst", "admin"],
    },
    "gold.account_facts": {
        "name": "gold.account_facts",
        "layer": "lakehouse_gold",
        "description": "Bảng Gold tổng hợp theo khách hàng: hạn mức, số đơn xác nhận, tổng doanh thu xác nhận, số yêu cầu mở.",
        "columns": ["account_id", "display_name", "region", "segment", "credit_vnd", "confirmed_orders_count", "confirmed_total_vnd", "open_credit_requests_count"],
        "allowed_roles": ["viewer", "analyst", "admin"],
    },
    "gold.region_summary": {
        "name": "gold.region_summary",
        "layer": "lakehouse_gold",
        "description": "Bảng Gold tổng hợp theo vùng địa lý: số khách hàng, tổng hạn mức, tổng doanh thu xác nhận.",
        "columns": ["region", "accounts_count", "total_credit_vnd", "confirmed_total_vnd"],
        "allowed_roles": ["viewer", "analyst", "admin"],
    },
    "docs": {
        "name": "docs",
        "layer": "qdrant",
        "description": "Kho tài liệu chính sách nội bộ trong Qdrant, lọc theo min_role.",
        "columns": ["doc_id", "title", "category", "min_role", "content"],
        "allowed_roles": ["viewer", "analyst", "admin", "research"],
    },
}

mcp = create_mcp_server(SERVER_NAME)


def _validate_int_range(value: Any, name: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Parameter '{name}' must be an integer")
    if value < minimum or value > maximum:
        raise ValueError(f"Parameter '{name}' must be between {minimum} and {maximum}")
    return value


def _serialize_row(columns: list[str], row: tuple[Any, ...]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for col, val in zip(columns, row):
        out[col] = val.isoformat() if hasattr(val, "isoformat") else val
    return out


async def _pipeline_get(path: str, params: dict[str, Any] | None = None) -> Any:
    settings = get_settings()
    headers: dict[str, str] = {}
    if settings.pipeline_token:
        headers["Authorization"] = f"Bearer {settings.pipeline_token}"
    async with httpx.AsyncClient(timeout=settings.http_timeout_seconds) as client:
        response = await client.get(f"{settings.pipeline_url}{path}", params=params, headers=headers)
        response.raise_for_status()
        return response.json()


async def _fetch_publication_version() -> int | str | None:
    try:
        pub = await _pipeline_get("/publication")
        if isinstance(pub, dict):
            return pub.get("gold_version", pub.get("version"))
    except Exception:
        return None
    return None


@mcp.tool()
async def describe_dataset(name: str | None = None, ctx: Context | None = None) -> dict[str, Any]:
    """Liệt kê hoặc mô tả chi tiết cấu trúc các bảng dữ liệu (CRM, ERP, Gold, Docs).

    Khi nào dùng: Khi cần biết tên bảng, cột, ý nghĩa dữ liệu hoặc phiên bản/số dòng Delta hiện tại.
    Tham số:
    - name (tùy chọn): Tên dataset (vd: 'crm.accounts', 'erp.orders', 'gold.account_facts'). Bỏ trống để xem tất cả.
    Quyền: viewer, analyst, admin, research.
    """
    with track_tool_call(SERVER_NAME, "describe_dataset"):
        authorize_tool("describe_dataset", ctx)

        if name is not None:
            key = name.strip()
            if key not in DATASET_CATALOG:
                raise ValueError(f"Unknown dataset '{name}'. Valid options: {sorted(DATASET_CATALOG)}")
            datasets = {key: dict(DATASET_CATALOG[key])}
        else:
            datasets = {k: dict(v) for k, v in DATASET_CATALOG.items()}

        live_tables: Any = None
        try:
            live_tables = await _pipeline_get("/tables")
        except Exception:
            live_tables = None

        return {
            "datasets": list(datasets.values()),
            "live_tables": live_tables,
        }


@mcp.tool()
def read_crm(
    account_id: str | None = None,
    region: str | None = None,
    segment: str | None = None,
    limit: int = 20,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Đọc thông tin khách hàng từ bảng nguồn CRM (crm.accounts).

    Khi nào dùng: Tra cứu tên công ty, vùng, phân khúc (sme/mid/enterprise), trạng thái và hạn mức tín dụng hiện tại.
    Tham số:
    - account_id (tùy chọn): Mã khách hàng, vd 'C-1001'.
    - region (tùy chọn): Lọc theo vùng.
    - segment (tùy chọn): 'sme', 'mid' hoặc 'enterprise'.
    - limit (mặc định 20, 1..200): Số bản ghi tối đa.
    Quyền: viewer, analyst, admin.
    """
    with track_tool_call(SERVER_NAME, "read_crm"):
        authorize_tool("read_crm", ctx)
        limit_val = _validate_int_range(limit, "limit", 1, 200)

        if segment is not None and segment not in VALID_SEGMENTS:
            raise ValueError(f"Invalid segment '{segment}'. Must be one of: {sorted(VALID_SEGMENTS)}")

        clauses: list[str] = []
        params: list[Any] = []
        if account_id is not None:
            account_clean = account_id.strip()
            if not account_clean:
                raise ValueError("Parameter 'account_id' cannot be empty")
            clauses.append("id = %s")
            params.append(account_clean)
        if region is not None:
            region_clean = region.strip()
            if not region_clean:
                raise ValueError("Parameter 'region' cannot be empty")
            clauses.append("region = %s")
            params.append(region_clean)
        if segment is not None:
            clauses.append("segment = %s")
            params.append(segment)

        columns = ["id", "display_name", "region", "segment", "status", "credit_vnd", "updated_at"]
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT {', '.join(columns)} FROM crm.accounts "
            f"{where_sql} ORDER BY id ASC LIMIT %s"
        )
        params.append(limit_val)

        with db.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params))
                rows = [_serialize_row(columns, row) for row in cur.fetchall()]

        return {"count": len(rows), "accounts": rows}


@mcp.tool()
def read_erp(
    account_id: str | None = None,
    kind: str = "orders",
    status: str | None = None,
    limit: int = 20,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Đọc dữ liệu vận hành ERP (đơn hàng hoặc yêu cầu nâng hạn mức).

    Khi nào dùng: Xem danh sách đơn hàng (kind='orders') hoặc yêu cầu tín dụng (kind='credit_requests').
    Tham số:
    - account_id (tùy chọn): Mã khách hàng, vd 'C-1001'.
    - kind: 'orders' (mặc định) hoặc 'credit_requests'.
    - status (tùy chọn): Trạng thái ('draft'/'confirmed'/'paid' cho orders; 'submitted'/'approved'/'rejected' cho credit_requests).
    - limit (mặc định 20, 1..200): Số bản ghi tối đa.
    Quyền: CHỈ analyst, admin (viewer và research bị từ chối).
    """
    with track_tool_call(SERVER_NAME, "read_erp"):
        authorize_tool("read_erp", ctx)
        limit_val = _validate_int_range(limit, "limit", 1, 200)

        if kind not in VALID_ERP_KINDS:
            raise ValueError(f"Invalid kind '{kind}'. Must be 'orders' or 'credit_requests'")
        if status is not None and status not in VALID_ERP_STATUSES[kind]:
            raise ValueError(
                f"Invalid status '{status}' for kind '{kind}'. "
                f"Valid: {sorted(VALID_ERP_STATUSES[kind])}"
            )

        clauses: list[str] = []
        params: list[Any] = []
        if account_id is not None:
            account_clean = account_id.strip()
            if not account_clean:
                raise ValueError("Parameter 'account_id' cannot be empty")
            clauses.append("account_id = %s")
            params.append(account_clean)
        if status is not None:
            clauses.append("status = %s")
            params.append(status)

        if kind == "orders":
            table = "erp.orders"
            columns = ["id", "account_id", "amount_vnd", "status", "updated_at"]
        else:
            table = "erp.credit_requests"
            columns = ["id", "account_id", "requested_vnd", "reason", "status", "idempotency_key", "updated_at"]

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT {', '.join(columns)} FROM {table} "
            f"{where_sql} ORDER BY updated_at DESC, id ASC LIMIT %s"
        )
        params.append(limit_val)

        with db.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params))
                rows = [_serialize_row(columns, row) for row in cur.fetchall()]

        return {"kind": kind, "count": len(rows), "records": rows}


@mcp.tool()
async def query_gold(
    view: str = "account_facts",
    account_id: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Truy vấn tầng dữ liệu Gold đã công bố (doanh thu xác nhận, tổng hợp theo vùng) kèm gold_version.

    Khi nào dùng: Lấy số liệu phân tích chuẩn hóa từ Gold như doanh thu xác nhận của khách hàng hoặc tổng hợp vùng.
    Tham số:
    - view: 'account_facts' (bắt buộc có account_id) hoặc 'region_summary'.
    - account_id (bắt buộc khi view='account_facts'): Mã khách hàng, vd 'C-1001'.
    Quyền: viewer, analyst, admin. Luôn trả kèm 'gold_version'.
    """
    with track_tool_call(SERVER_NAME, "query_gold"):
        authorize_tool("query_gold", ctx)

        if view not in VALID_GOLD_VIEWS:
            raise ValueError(f"Invalid view '{view}'. Must be 'account_facts' or 'region_summary'")

        if view == "account_facts":
            if not account_id or not isinstance(account_id, str) or not account_id.strip():
                raise ValueError("Parameter 'account_id' is required when view='account_facts'")
            data = await _pipeline_get(f"/facts/{account_id.strip()}")
        else:
            data = await _pipeline_get("/gold/region_summary")

        if isinstance(data, dict):
            result = dict(data)
            if result.get("gold_version") is None:
                gold_version = result.get("version")
                if gold_version is None:
                    gold_version = await _fetch_publication_version()
                result["gold_version"] = gold_version
            result.setdefault("view", view)
            return result

        gold_version = await _fetch_publication_version()
        return {
            "view": view,
            "gold_version": gold_version,
            "data": data,
        }


@mcp.tool()
async def get_lineage(limit: int = 20, ctx: Context | None = None) -> dict[str, Any]:
    """Lấy lịch sử dòng chảy dữ liệu (OpenLineage events) và phiên bản Gold hiện hành.

    Khi nào dùng: Kiểm tra nguồn gốc dữ liệu, số dòng qua các bước bronze/silver/gold/publish và gold_version.
    Tham số:
    - limit (mặc định 20, 1..100): Số sự kiện lineage gần nhất.
    Quyền: viewer, analyst, admin.
    """
    with track_tool_call(SERVER_NAME, "get_lineage"):
        authorize_tool("get_lineage", ctx)
        limit_val = _validate_int_range(limit, "limit", 1, 100)

        payload = await _pipeline_get("/lineage/events", params={"limit": limit_val})
        gold_version = await _fetch_publication_version()

        if isinstance(payload, dict):
            events = payload.get("events", payload.get("items", []))
            if gold_version is None:
                gold_version = payload.get("gold_version")
        elif isinstance(payload, list):
            events = payload
        else:
            events = []

        return {
            "gold_version": gold_version,
            "count": len(events),
            "events": events,
        }


app = build_asgi_app(mcp)
