"""Environment-driven settings for Day 28 MCP servers."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    """Runtime configuration loaded dynamically from environment variables."""

    jwt_secret: str
    jwt_issuer: str
    database_url: str
    pipeline_url: str
    pipeline_token: str
    qdrant_url: str
    qdrant_api_key: str
    qdrant_collection: str
    litellm_url: str
    litellm_api_key: str
    embed_model: str
    embed_dim: int
    research_allowed_min_roles: tuple[str, ...]
    http_timeout_seconds: float


def get_settings() -> Settings:
    """Load current settings from environment variables."""
    raw_roles = os.environ.get("RESEARCH_ALLOWED_MIN_ROLES", "viewer,analyst")
    research_roles = tuple(r.strip() for r in raw_roles.split(",") if r.strip())
    return Settings(
        jwt_secret=os.environ.get("JWT_SECRET", ""),
        jwt_issuer=os.environ.get("JWT_ISSUER", "vin-day28"),
        database_url=os.environ.get("DATABASE_URL", ""),
        pipeline_url=os.environ.get("PIPELINE_URL", "http://pipeline:8000").rstrip("/"),
        pipeline_token=os.environ.get("PIPELINE_TOKEN", ""),
        qdrant_url=os.environ.get("QDRANT_URL", "http://qdrant:6333").rstrip("/"),
        qdrant_api_key=os.environ.get("QDRANT_API_KEY", ""),
        qdrant_collection=os.environ.get("QDRANT_COLLECTION", "docs"),
        litellm_url=os.environ.get("LITELLM_URL", "http://litellm:4000").rstrip("/"),
        litellm_api_key=os.environ.get("LITELLM_API_KEY", ""),
        embed_model=os.environ.get("EMBED_MODEL", "embed"),
        embed_dim=int(os.environ.get("EMBED_DIM", "384")),
        research_allowed_min_roles=research_roles,
        http_timeout_seconds=float(os.environ.get("HTTP_TIMEOUT_SECONDS", "10.0")),
    )
