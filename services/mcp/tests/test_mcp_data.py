"""Unit tests for mcp-data tools."""

from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest
import respx

from mcp_data import app as mcp_data_app
from shared import db
from shared.auth import ForbiddenError
from tests.conftest import FakeConnection, as_role


@pytest.mark.asyncio
async def test_describe_dataset_and_live_tables() -> None:
    with respx.mock(assert_all_called=True) as mock:
        mock.get("http://pipeline.test/tables").mock(
            return_value=httpx.Response(200, json={"gold/account_facts": {"version": 3, "rows": 200}})
        )
        with as_role("research"):
            res = await mcp_data_app.describe_dataset()
            assert len(res["datasets"]) == 6
            assert res["live_tables"]["gold/account_facts"]["version"] == 3

            single = await mcp_data_app.describe_dataset(name="crm.accounts")
            assert len(single["datasets"]) == 1
            assert single["datasets"][0]["name"] == "crm.accounts"


def test_read_crm_success_and_research_denied(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def handler(_sql: str, _params: tuple[object, ...]) -> list[tuple[object, ...]]:
        return [("C-1001", "Công ty Minh Anh", "Hà Nội", "sme", "active", 200_000_000, now)]

    monkeypatch.setattr(db, "get_connection", lambda: FakeConnection(handler))

    with as_role("viewer"):
        out = mcp_data_app.read_crm(account_id="C-1001", segment="sme", limit=10)
        assert out["count"] == 1
        assert out["accounts"][0]["id"] == "C-1001"
        assert out["accounts"][0]["credit_vnd"] == 200_000_000

    with as_role("research"):
        with pytest.raises(ForbiddenError):
            mcp_data_app.read_crm(account_id="C-1001")


def test_read_erp_rbac_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)

    def handler(_sql: str, _params: tuple[object, ...]) -> list[tuple[object, ...]]:
        return [("O-5001", "C-1001", 45_000_000, "paid", now)]

    monkeypatch.setattr(db, "get_connection", lambda: FakeConnection(handler))

    with as_role("viewer"):
        with pytest.raises(ForbiddenError):
            mcp_data_app.read_erp(account_id="C-1001", kind="orders")

    with as_role("analyst"):
        out = mcp_data_app.read_erp(account_id="C-1001", kind="orders", status="paid")
        assert out["kind"] == "orders"
        assert out["count"] == 1
        assert out["records"][0]["id"] == "O-5001"

        with pytest.raises(ValueError):
            mcp_data_app.read_erp(kind="orders", status="submitted")


@pytest.mark.asyncio
async def test_query_gold_always_includes_gold_version() -> None:
    with respx.mock(assert_all_called=True) as mock:
        mock.get("http://pipeline.test/facts/C-1001").mock(
            return_value=httpx.Response(
                200,
                json={"account_id": "C-1001", "confirmed_total_vnd": 75_000_000},
            )
        )
        mock.get("http://pipeline.test/publication").mock(
            return_value=httpx.Response(200, json={"gold_version": 7})
        )
        mock.get("http://pipeline.test/gold/region_summary").mock(
            return_value=httpx.Response(
                200,
                json=[{"region": "Hà Nội", "confirmed_total_vnd": 500_000_000}],
            )
        )

        with as_role("viewer"):
            facts = await mcp_data_app.query_gold(view="account_facts", account_id="C-1001")
            assert facts["gold_version"] == 7
            assert facts["confirmed_total_vnd"] == 75_000_000

            summary = await mcp_data_app.query_gold(view="region_summary")
            assert summary["gold_version"] == 7
            assert len(summary["data"]) == 1

            with pytest.raises(ValueError):
                await mcp_data_app.query_gold(view="account_facts")

    with as_role("research"):
        with pytest.raises(ForbiddenError):
            await mcp_data_app.query_gold(view="region_summary")


@pytest.mark.asyncio
async def test_get_lineage_success_and_research_denied() -> None:
    with respx.mock(assert_all_called=True) as mock:
        mock.get("http://pipeline.test/lineage/events", params={"limit": 5}).mock(
            return_value=httpx.Response(200, json={"events": [{"step": "gold", "rowCount": 200}]})
        )
        mock.get("http://pipeline.test/publication").mock(
            return_value=httpx.Response(200, json={"gold_version": 4})
        )

        with as_role("analyst"):
            res = await mcp_data_app.get_lineage(limit=5)
            assert res["gold_version"] == 4
            assert res["count"] == 1
            assert res["events"][0]["step"] == "gold"

    with as_role("research"):
        with pytest.raises(ForbiddenError):
            await mcp_data_app.get_lineage(limit=5)
