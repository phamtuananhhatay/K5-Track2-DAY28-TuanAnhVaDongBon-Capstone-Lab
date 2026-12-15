"""Unit tests for mcp-knowledge tools (LiteLLM embeddings + Qdrant RBAC filter)."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from mcp_knowledge import app as mcp_knowledge_app
from shared.auth import ForbiddenError
from shared.metrics import AGENT_TOOL_DENIED_TOTAL
from tests.conftest import as_role


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role", "expected_min_roles"),
    [
        ("viewer", ["viewer"]),
        ("analyst", ["viewer", "analyst"]),
        ("admin", ["viewer", "analyst", "admin"]),
        ("research", ["viewer", "analyst"]),
    ],
)
async def test_search_documents_enforces_qdrant_role_filter(
    role: str,
    expected_min_roles: list[str],
) -> None:
    vec = [0.01] * 384
    with respx.mock(assert_all_called=True) as mock:
        embed_route = mock.post("http://litellm.test/v1/embeddings").mock(
            return_value=httpx.Response(200, json={"data": [{"embedding": vec}]})
        )
        search_route = mock.post("http://qdrant.test/collections/docs/points/search").mock(
            return_value=httpx.Response(
                200,
                json={
                    "result": [
                        {
                            "score": 0.91,
                            "payload": {
                                "doc_id": "DOC-CREDIT-01",
                                "title": "Chính sách hạn mức",
                                "category": "credit",
                                "min_role": "viewer",
                                "content": "Nội dung chính sách",
                            },
                        }
                    ]
                },
            )
        )

        with as_role(role):
            res = await mcp_knowledge_app.search_documents(
                query="điều kiện nâng hạn mức",
                top_k=3,
                category="credit",
            )

    assert res["count"] == 1
    assert res["documents"][0]["doc_id"] == "DOC-CREDIT-01"

    embed_body = json.loads(embed_route.calls[0].request.content)
    assert embed_body == {"model": "embed", "input": ["điều kiện nâng hạn mức"]}

    qdrant_req = search_route.calls[0].request
    assert qdrant_req.headers["api-key"] == "test-qdrant-key"
    qdrant_body = json.loads(qdrant_req.content)
    assert qdrant_body["filter"]["must"] == [
        {"key": "min_role", "match": {"any": expected_min_roles}},
        {"key": "category", "match": {"value": "credit"}},
    ]


@pytest.mark.asyncio
async def test_search_documents_rejects_wrong_embedding_dimension() -> None:
    with respx.mock(assert_all_called=True) as mock:
        mock.post("http://litellm.test/v1/embeddings").mock(
            return_value=httpx.Response(200, json={"data": [{"embedding": [0.1, 0.2]}]})
        )
        with as_role("viewer"):
            with pytest.raises(RuntimeError, match="384-dim"):
                await mcp_knowledge_app.search_documents(query="hạn mức")


@pytest.mark.asyncio
async def test_get_document_enforces_min_role() -> None:
    with respx.mock(assert_all_called=True) as mock:
        mock.post("http://qdrant.test/collections/docs/points/scroll").mock(
            return_value=httpx.Response(
                200,
                json={
                    "result": {
                        "points": [
                            {
                                "id": 42,
                                "payload": {
                                    "doc_id": "DOC-CREDIT-99",
                                    "title": "Tài liệu nội bộ analyst",
                                    "category": "credit",
                                    "min_role": "analyst",
                                    "content": "Thông tin nhạy cảm",
                                },
                            }
                        ]
                    }
                },
            )
        )

        with as_role("viewer"):
            before = AGENT_TOOL_DENIED_TOTAL.labels(tool="get_document", role="viewer")._value.get()
            with pytest.raises(ForbiddenError):
                await mcp_knowledge_app.get_document("DOC-CREDIT-99")
            after = AGENT_TOOL_DENIED_TOTAL.labels(tool="get_document", role="viewer")._value.get()
            assert after == before + 1

        with as_role("analyst"):
            doc = await mcp_knowledge_app.get_document("DOC-CREDIT-99")
            assert doc["doc_id"] == "DOC-CREDIT-99"
            assert doc["min_role"] == "analyst"
