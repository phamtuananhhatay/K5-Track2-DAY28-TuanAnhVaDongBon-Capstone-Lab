"""Postgres connection helper for MCP servers."""

from __future__ import annotations

import psycopg

from shared.config import get_settings


def get_connection() -> psycopg.Connection:
    """Open a Postgres connection using DATABASE_URL."""
    database_url = get_settings().database_url
    if not database_url:
        raise RuntimeError("DATABASE_URL is not configured")
    return psycopg.connect(database_url, connect_timeout=5)
