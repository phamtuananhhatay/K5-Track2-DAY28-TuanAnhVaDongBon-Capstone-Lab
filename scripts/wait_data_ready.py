#!/usr/bin/env python3
"""Wait until all Data Plane services are ready (avoids docker compose --wait hanging on one-shot init containers)."""

from __future__ import annotations

import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


def _load_env() -> dict[str, str]:
    vals = dict(os.environ)
    env_file = Path(".env")
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            vals.setdefault(k.strip(), v.strip())
    return vals


_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _check_http(url: str, headers: dict[str, str] | None = None, expect_status: int = 200) -> bool:
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with _NO_PROXY_OPENER.open(req, timeout=5) as resp:
            return resp.status == expect_status
    except urllib.error.HTTPError as err:
        return err.code == expect_status
    except Exception:  # noqa: BLE001
        return False


def main() -> None:
    env = _load_env()
    qdrant_key = env.get("QDRANT_API_KEY", "")
    checks = [
        ("MinIO/S3 (RustFS)", "http://127.0.0.1:28103/health", {}, 200),
        ("Qdrant (auth)", "http://127.0.0.1:28107/collections", {"api-key": qdrant_key}, 200),
        ("Debezium Connect", "http://127.0.0.1:28115/connectors", {}, 200),
        ("Pipeline API", "http://127.0.0.1:28116/health", {}, 200),
        ("Airflow Webserver", "http://127.0.0.1:28102/health", {}, 200),
    ]

    deadline = time.time() + 240
    pending = {c[0] for c in checks}
    while pending and time.time() < deadline:
        for name, url, hdrs, status in checks:
            if name in pending and _check_http(url, hdrs, status):
                print(f"[wait] READY: {name} ({url})")
                pending.remove(name)
        if pending:
            time.sleep(3)

    if pending:
        print(f"[wait] TIMEOUT waiting for: {sorted(pending)}", file=sys.stderr)
        sys.exit(1)

    # Also verify Debezium connector is RUNNING
    conn_deadline = time.time() + 90
    while time.time() < conn_deadline:
        try:
            with _NO_PROXY_OPENER.open("http://127.0.0.1:28115/connectors/vin-day28-pg/status", timeout=5) as resp:
                body = resp.read().decode("utf-8")
                if '"state":"RUNNING"' in body and '"tasks":[{"id":0,"state":"RUNNING"' in body:
                    print("[wait] READY: Debezium connector vin-day28-pg is RUNNING")
                    return
        except Exception:  # noqa: BLE001
            pass
        time.sleep(3)

    print("[wait] TIMEOUT waiting for Debezium connector vin-day28-pg RUNNING", file=sys.stderr)
    sys.exit(1)


if __name__ == "__main__":
    main()
