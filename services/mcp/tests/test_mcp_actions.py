"""Unit tests for mcp-actions create_credit_request tool."""

from __future__ import annotations

import pytest

from mcp_actions import app as mcp_actions_app
from shared import db
from shared.auth import ForbiddenError
from tests.conftest import FakeConnection, as_role


def test_create_credit_request_denied_for_viewer_and_research() -> None:
    for role in ("viewer", "research"):
        with as_role(role):
            with pytest.raises(ForbiddenError):
                mcp_actions_app.create_credit_request(
                    account_id="C-1001",
                    requested_vnd=100_000_000,
                    reason="Mở rộng đơn hàng",
                    idempotency_key="key-12345678",
                )


def test_create_credit_request_validation() -> None:
    with as_role("analyst"):
        with pytest.raises(ValueError, match="integer"):
            mcp_actions_app.create_credit_request(
                account_id="C-1001",
                requested_vnd=True,  # type: ignore[arg-type]
                reason="Lý do",
                idempotency_key="key-12345678",
            )
        with pytest.raises(ValueError, match="between 1 and 5000000000"):
            mcp_actions_app.create_credit_request(
                account_id="C-1001",
                requested_vnd=0,
                reason="Lý do",
                idempotency_key="key-12345678",
            )
        with pytest.raises(ValueError, match="between 1 and 5000000000"):
            mcp_actions_app.create_credit_request(
                account_id="C-1001",
                requested_vnd=5_000_000_001,
                reason="Lý do",
                idempotency_key="key-12345678",
            )
        with pytest.raises(ValueError, match="idempotency_key"):
            mcp_actions_app.create_credit_request(
                account_id="C-1001",
                requested_vnd=50_000_000,
                reason="Lý do",
                idempotency_key="short",
            )
        with pytest.raises(ValueError, match="reason"):
            mcp_actions_app.create_credit_request(
                account_id="C-1001",
                requested_vnd=50_000_000,
                reason="   ",
                idempotency_key="key-12345678",
            )


def test_create_credit_request_nonexistent_account(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(sql: str, _params: tuple[object, ...]) -> list[tuple[object, ...]]:
        if "FROM crm.accounts" in sql:
            return []
        return []

    monkeypatch.setattr(db, "get_connection", lambda: FakeConnection(handler))

    with as_role("analyst"):
        with pytest.raises(ValueError, match="Account not found"):
            mcp_actions_app.create_credit_request(
                account_id="C-9999",
                requested_vnd=100_000_000,
                reason="Tăng hạn mức",
                idempotency_key="key-12345678",
            )


def test_create_credit_request_idempotent_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    store: dict[str, tuple[str, str]] = {}

    def handler(sql: str, params: tuple[object, ...]) -> list[tuple[object, ...]]:
        if "FROM crm.accounts" in sql:
            return [(1,)]
        if sql.lstrip().startswith("INSERT INTO erp.credit_requests"):
            req_id, _acc, _amt, _reason, idem_key = params
            if idem_key in store:
                return []
            store[str(idem_key)] = (str(req_id), "submitted")
            return [(str(req_id), "submitted")]
        if "FROM erp.credit_requests WHERE idempotency_key" in sql:
            idem_key = str(params[0])
            return [store[idem_key]] if idem_key in store else []
        return []

    monkeypatch.setattr(db, "get_connection", lambda: FakeConnection(handler))

    with as_role("analyst"):
        first = mcp_actions_app.create_credit_request(
            account_id="C-1001",
            requested_vnd=300_000_000,
            reason="Khách thanh toán đúng hạn",
            idempotency_key="idem-req-0001",
        )
        second = mcp_actions_app.create_credit_request(
            account_id="C-1001",
            requested_vnd=300_000_000,
            reason="Khách thanh toán đúng hạn",
            idempotency_key="idem-req-0001",
        )

    assert first["created"] is True
    assert first["idempotent_replay"] is False
    assert first["status"] == "submitted"
    assert first["request_id"].startswith("R-")

    assert second == {
        "request_id": first["request_id"],
        "status": "submitted",
        "created": False,
        "idempotent_replay": True,
    }
    assert len(store) == 1
