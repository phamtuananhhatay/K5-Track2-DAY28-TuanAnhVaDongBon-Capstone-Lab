"""Shared pytest fixtures for MCP server unit and HTTP tests."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator

import pytest

from shared.auth import current_auth_header, issue_token


@pytest.fixture(autouse=True)
def mcp_test_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Set deterministic test configuration via environment variables."""
    monkeypatch.setenv("JWT_SECRET", "test-jwt-secret-key-at-least-32-bytes")
    monkeypatch.setenv("JWT_ISSUER", "vin-day28")
    monkeypatch.setenv("DATABASE_URL", "postgresql://postgres@localhost:5432/capstone")
    monkeypatch.setenv("PIPELINE_URL", "http://pipeline.test")
    monkeypatch.setenv("PIPELINE_TOKEN", "test-pipeline-token")
    monkeypatch.setenv("QDRANT_URL", "http://qdrant.test")
    monkeypatch.setenv("QDRANT_API_KEY", "test-qdrant-key")
    monkeypatch.setenv("QDRANT_COLLECTION", "docs")
    monkeypatch.setenv("LITELLM_URL", "http://litellm.test")
    monkeypatch.setenv("LITELLM_API_KEY", "test-litellm-key")
    monkeypatch.setenv("EMBED_MODEL", "embed")
    monkeypatch.setenv("EMBED_DIM", "384")
    monkeypatch.setenv("RESEARCH_ALLOWED_MIN_ROLES", "viewer,analyst")


@contextmanager
def as_role(role: str, sub: str = "test-user") -> Iterator[str]:
    """Set current_auth_header ContextVar to a signed JWT for the given role."""
    token = issue_token(sub=sub, role=role)
    ctx_token = current_auth_header.set(f"Bearer {token}")
    try:
        yield token
    finally:
        current_auth_header.reset(ctx_token)


class FakeCursor:
    """Minimal DB cursor stub for unit tests."""

    def __init__(self, conn: FakeConnection) -> None:
        self.conn = conn
        self._results: list[tuple[Any, ...]] = []

    def __enter__(self) -> FakeCursor:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> None:
        self.conn.executed.append((sql, params))
        self._results = self.conn.handler(sql, params or ())

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._results)

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._results[0] if self._results else None


class FakeConnection:
    """Minimal DB connection stub for unit tests."""

    def __init__(self, handler: Any) -> None:
        self.handler = handler
        self.executed: list[tuple[str, tuple[Any, ...] | None]] = []
        self.committed = False

    def __enter__(self) -> FakeConnection:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def cursor(self) -> FakeCursor:
        return FakeCursor(self)

    def commit(self) -> None:
        self.committed = True
