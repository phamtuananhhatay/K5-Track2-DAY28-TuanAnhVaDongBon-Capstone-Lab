"""End-to-end Streamable HTTP tests for all 3 MCP servers."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timezone

import httpx
import pytest
import respx
from starlette.testclient import TestClient

from mcp_actions.app import app as mcp_actions_asgi
from mcp_data.app import app as mcp_data_asgi
from mcp_knowledge.app import app as mcp_knowledge_asgi
from shared import db
from shared.auth import issue_token
from tests.conftest import FakeConnection

MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


@pytest.fixture(scope="module")
def http_clients() -> Iterator[dict[str, TestClient]]:
    """Keep each FastMCP session manager alive once across tests in this module."""
    with (
        TestClient(mcp_data_asgi) as data_client,
        TestClient(mcp_knowledge_asgi) as knowledge_client,
        TestClient(mcp_actions_asgi) as actions_client,
    ):
        clients = {
            "mcp-data": data_client,
            "mcp-knowledge": knowledge_client,
            "mcp-actions": actions_client,
        }
        for client in clients.values():
            _init_session(client)
        yield clients


def _mcp_rpc(client: TestClient, payload: dict[str, object], token: str | None = None) -> dict[str, object]:
    headers = dict(MCP_HEADERS)
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    resp = client.post("/mcp", json=payload, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _init_session(client: TestClient) -> None:
    init_res = _mcp_rpc(
        client,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "pytest-mcp", "version": "0.1"},
            },
        },
    )
    assert "result" in init_res
    notify = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers=MCP_HEADERS,
    )
    assert notify.status_code in (200, 202, 204)


def test_health_and_tools_list_across_all_servers(http_clients: dict[str, TestClient]) -> None:
    expected = {
        "mcp-data": {"describe_dataset", "read_crm", "read_erp", "query_gold", "get_lineage"},
        "mcp-knowledge": {"search_documents", "get_document"},
        "mcp-actions": {"create_credit_request"},
    }

    listed_all: set[str] = set()
    for service_name, expected_tools in expected.items():
        client = http_clients[service_name]
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json() == {"status": "ok", "service": service_name}

        tools_res = _mcp_rpc(client, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = {t["name"] for t in tools_res["result"]["tools"]}
        assert names == expected_tools
        listed_all.update(names)

    assert len(listed_all) == 8


def test_http_mcp_jwt_propagation_rbac_and_metrics(
    http_clients: dict[str, TestClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def handler(sql: str, _params: tuple[object, ...]) -> list[tuple[object, ...]]:
        if "FROM crm.accounts" in sql:
            return [("C-1001", "Công ty Minh Anh", "Hà Nội", "sme", "active", 200_000_000, now)]
        return []

    monkeypatch.setattr(db, "get_connection", lambda: FakeConnection(handler))

    viewer_token = issue_token(sub="viewer-1", role="viewer")
    analyst_token = issue_token(sub="analyst-1", role="analyst")

    data_client = http_clients["mcp-data"]
    ok_res = _mcp_rpc(
        data_client,
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "read_crm", "arguments": {"account_id": "C-1001"}},
        },
        token=viewer_token,
    )
    assert ok_res["result"]["isError"] is False
    assert ok_res["result"]["structuredContent"]["count"] == 1

    denied_res = _mcp_rpc(
        data_client,
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": "read_erp", "arguments": {"account_id": "C-1001"}},
        },
        token=viewer_token,
    )
    assert denied_res["result"]["isError"] is True
    assert "Forbidden" in denied_res["result"]["content"][0]["text"]

    metrics_res = data_client.get("/metrics")
    assert metrics_res.status_code == 200
    assert 'day28_agent_tool_denied_total{role="viewer",tool="read_erp"}' in metrics_res.text

    with respx.mock(assert_all_called=True) as mock:
        mock.post("http://litellm.test/v1/embeddings").mock(
            return_value=httpx.Response(200, json={"data": [{"embedding": [0.0] * 384}]})
        )
        mock.post("http://qdrant.test/collections/docs/points/search").mock(
            return_value=httpx.Response(200, json={"result": []})
        )
        search_res = _mcp_rpc(
            http_clients["mcp-knowledge"],
            {
                "jsonrpc": "2.0",
                "id": 20,
                "method": "tools/call",
                "params": {"name": "search_documents", "arguments": {"query": "hạn mức"}},
            },
            token=analyst_token,
        )
        assert search_res["result"]["isError"] is False
        assert search_res["result"]["structuredContent"]["role"] == "analyst"

    no_auth = _mcp_rpc(
        http_clients["mcp-actions"],
        {
            "jsonrpc": "2.0",
            "id": 30,
            "method": "tools/call",
            "params": {
                "name": "create_credit_request",
                "arguments": {
                    "account_id": "C-1001",
                    "requested_vnd": 100_000_000,
                    "reason": "test",
                    "idempotency_key": "http-test-key-01",
                },
            },
        },
        token=None,
    )
    assert no_auth["result"]["isError"] is True
    assert "Unauthorized" in no_auth["result"]["content"][0]["text"]
