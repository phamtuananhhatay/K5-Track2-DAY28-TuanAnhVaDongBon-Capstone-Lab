"""mcp-knowledge: Policy document retrieval MCP server backed by LiteLLM embeddings and Qdrant."""

from __future__ import annotations

from typing import Any

import httpx
from mcp.server.fastmcp import Context

from shared.auth import ForbiddenError, authorize_tool, get_allowed_min_roles
from shared.config import get_settings
from shared.metrics import AGENT_TOOL_DENIED_TOTAL, track_tool_call
from shared.server import build_asgi_app, create_mcp_server

SERVER_NAME = "mcp-knowledge"
VALID_CATEGORIES = frozenset({"credit", "order", "data", "ops", "privacy", "agent", "vendor"})

mcp = create_mcp_server(SERVER_NAME)


def _qdrant_headers(api_key: str) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["api-key"] = api_key
    return headers


def _format_doc_payload(payload: dict[str, Any], score: float | None = None) -> dict[str, Any]:
    doc = {
        "doc_id": payload.get("doc_id") or payload.get("id"),
        "title": payload.get("title", ""),
        "category": payload.get("category", ""),
        "min_role": payload.get("min_role", ""),
        "content": payload.get("content", ""),
    }
    if score is not None:
        doc["score"] = score
    return doc


async def embed_query(query: str) -> list[float]:
    """Generate a 384-dimensional embedding via LiteLLM alias 'embed'."""
    settings = get_settings()
    headers = {"Content-Type": "application/json"}
    if settings.litellm_api_key:
        headers["Authorization"] = f"Bearer {settings.litellm_api_key}"

    async with httpx.AsyncClient(timeout=settings.http_timeout_seconds) as client:
        response = await client.post(
            f"{settings.litellm_url}/v1/embeddings",
            headers=headers,
            json={"model": settings.embed_model, "input": [query]},
        )
        response.raise_for_status()
        body = response.json()

    data = body.get("data") or []
    if not data or not isinstance(data[0], dict) or "embedding" not in data[0]:
        raise RuntimeError("Embedding response missing data[0].embedding")

    vector = data[0]["embedding"]
    if not isinstance(vector, list) or len(vector) != settings.embed_dim:
        actual = len(vector) if isinstance(vector, list) else type(vector).__name__
        raise RuntimeError(f"Expected {settings.embed_dim}-dim embedding, got {actual}")
    return vector


@mcp.tool()
async def search_documents(
    query: str,
    top_k: int = 5,
    category: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Tìm kiếm ngữ nghĩa trong kho tài liệu chính sách nội bộ (Qdrant) có lọc theo vai trò.

    Khi nào dùng: Tra cứu quy định nâng hạn mức, trần phân khúc, quy trình phê duyệt, bảo mật dữ liệu.
    Tham số:
    - query: Câu hỏi hoặc từ khóa tìm kiếm (1..2000 ký tự).
    - top_k (mặc định 5, 1..20): Số tài liệu liên quan tối đa.
    - category (tùy chọn): credit | order | data | ops | privacy | agent | vendor.
    Quyền: viewer, analyst, admin, research (chỉ thấy tài liệu có min_role <= vai trò của mình).
    """
    with track_tool_call(SERVER_NAME, "search_documents"):
        claims = authorize_tool("search_documents", ctx)

        if not isinstance(query, str) or not query.strip():
            raise ValueError("Parameter 'query' must be a non-empty string")
        query_clean = query.strip()
        if len(query_clean) > 2000:
            raise ValueError("Parameter 'query' must not exceed 2000 characters")

        if isinstance(top_k, bool) or not isinstance(top_k, int) or top_k < 1 or top_k > 20:
            raise ValueError("Parameter 'top_k' must be an integer between 1 and 20")

        if category is not None and category not in VALID_CATEGORIES:
            raise ValueError(
                f"Invalid category '{category}'. Must be one of: {sorted(VALID_CATEGORIES)}"
            )

        allowed_roles = get_allowed_min_roles(claims["role"])
        must_filters: list[dict[str, Any]] = [
            {"key": "min_role", "match": {"any": allowed_roles}},
        ]
        if category is not None:
            must_filters.append({"key": "category", "match": {"value": category}})

        vector = await embed_query(query_clean)
        settings = get_settings()

        async with httpx.AsyncClient(timeout=settings.http_timeout_seconds) as client:
            response = await client.post(
                f"{settings.qdrant_url}/collections/{settings.qdrant_collection}/points/search",
                headers=_qdrant_headers(settings.qdrant_api_key),
                json={
                    "vector": vector,
                    "limit": top_k,
                    "with_payload": True,
                    "filter": {"must": must_filters},
                },
            )
            response.raise_for_status()
            result = response.json()

        hits = result.get("result", [])
        docs = [
            _format_doc_payload(hit.get("payload") or {}, score=hit.get("score"))
            for hit in hits
        ]
        return {
            "query": query_clean,
            "role": claims["role"],
            "count": len(docs),
            "documents": docs,
        }


@mcp.tool()
async def get_document(doc_id: str, ctx: Context | None = None) -> dict[str, Any]:
    """Đọc toàn văn một tài liệu chính sách theo mã doc_id (vd: 'DOC-CREDIT-01').

    Khi nào dùng: Khi cần đọc đầy đủ nội dung một tài liệu đã biết mã hoặc thấy từ search_documents.
    Tham số:
    - doc_id: Mã tài liệu chính sách (1..100 ký tự).
    Quyền: viewer, analyst, admin, research (từ chối nếu min_role tài liệu vượt quá quyền người gọi).
    """
    with track_tool_call(SERVER_NAME, "get_document"):
        claims = authorize_tool("get_document", ctx)

        if not isinstance(doc_id, str) or not doc_id.strip():
            raise ValueError("Parameter 'doc_id' must be a non-empty string")
        doc_id_clean = doc_id.strip()
        if len(doc_id_clean) > 100:
            raise ValueError("Parameter 'doc_id' must not exceed 100 characters")

        settings = get_settings()
        async with httpx.AsyncClient(timeout=settings.http_timeout_seconds) as client:
            response = await client.post(
                f"{settings.qdrant_url}/collections/{settings.qdrant_collection}/points/scroll",
                headers=_qdrant_headers(settings.qdrant_api_key),
                json={
                    "filter": {
                        "should": [
                            {"key": "doc_id", "match": {"value": doc_id_clean}},
                            {"key": "id", "match": {"value": doc_id_clean}},
                        ]
                    },
                    "limit": 1,
                    "with_payload": True,
                },
            )
            response.raise_for_status()
            body = response.json()

        points = (body.get("result") or {}).get("points") or []
        if not points:
            raise ValueError(f"Document not found: {doc_id_clean}")

        payload = points[0].get("payload") or {}
        doc_min_role = payload.get("min_role", "admin")
        allowed_roles = get_allowed_min_roles(claims["role"])
        if doc_min_role not in allowed_roles:
            AGENT_TOOL_DENIED_TOTAL.labels(tool="get_document", role=claims["role"]).inc()
            raise ForbiddenError(
                f"Forbidden: role '{claims['role']}' cannot access document '{doc_id_clean}' "
                f"(min_role='{doc_min_role}')"
            )

        return _format_doc_payload(payload)


app = build_asgi_app(mcp)
