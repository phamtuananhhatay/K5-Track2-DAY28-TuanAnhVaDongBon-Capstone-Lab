#!/usr/bin/env python3
"""Idempotently initialize .env with strong random secrets (>= 24 chars) if not present."""

from __future__ import annotations

import base64
import os
import secrets
from pathlib import Path

REQUIRED_SECRET_KEYS = [
    "PG_ADMIN_PASSWORD",
    "CDC_PASSWORD",
    "INGEST_DB_PASSWORD",
    "APP_DB_PASSWORD",
    "AIRFLOW_DB_PASSWORD",
    "LITELLM_DB_PASSWORD",
    "LANGFUSE_DB_PASSWORD",
    "AGENT_DB_PASSWORD",
    "MINIO_ROOT_PASSWORD",
    "QDRANT_API_KEY",
    "LITELLM_MASTER_KEY",
    "JWT_SECRET",
    "PIPELINE_TOKEN",
    "SANDBOX_TOKEN",
    "A2A_TOKEN",
    "ANALYST_PASSWORD",
    "VIEWER_PASSWORD",
    "AIRFLOW_ADMIN_PASSWORD",
    "AIRFLOW_WEBSERVER_SECRET",
]


def _parse_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        k, v = stripped.split("=", 1)
        values[k.strip()] = v.strip()
    return values


def main() -> None:
    env_path = Path(".env")
    existing = _parse_env(env_path)
    changed = False

    for key in REQUIRED_SECRET_KEYS:
        if not existing.get(key):
            existing[key] = secrets.token_hex(16)  # 32 hex chars >= 24
            changed = True

    if not existing.get("AIRFLOW_FERNET_KEY"):
        existing["AIRFLOW_FERNET_KEY"] = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")
        changed = True

    if not existing.get("DATA_SEED"):
        existing["DATA_SEED"] = "20260428"
        changed = True

    if changed or not env_path.exists():
        lines = [
            "# Auto-generated local secrets (NEVER commit this file)",
            *[f"{k}={v}" for k, v in existing.items()],
            "",
        ]
        env_path.write_text("\n".join(lines), encoding="utf-8")
        try:
            os.chmod(env_path, 0o600)
        except OSError:
            pass
        print(f"[init_env] Updated {env_path} with missing random secrets.")
    else:
        print(f"[init_env] {env_path} already populated; nothing changed.")


if __name__ == "__main__":
    main()
