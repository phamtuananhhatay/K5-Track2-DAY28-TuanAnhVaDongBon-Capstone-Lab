#!/usr/bin/env python3
"""Idempotent Postgres seeder for Capstone Day 28 (crm.accounts, erp.orders, erp.credit_requests)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import psycopg2
from psycopg2.extras import execute_values

from generator import DEFAULT_SEED, generate_all


def connect_with_retry(dsn: str, timeout: int = 60):
    deadline = time.time() + timeout
    last_err: Exception | None = None
    while time.time() < deadline:
        try:
            return psycopg2.connect(dsn)
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            time.sleep(2)
    raise RuntimeError(f"Could not connect to Postgres within {timeout}s: {last_err}")


def seed_database(dsn: str, data_dir: Path, seed: int, reset: bool = False) -> dict[str, int | bool]:
    req_files = ["accounts.json", "orders.json", "credit_requests.json", "documents.json"]
    if reset or not all((data_dir / f).exists() for f in req_files):
        summary = generate_all(seed=seed, out_dir=data_dir)
        print(f"[seed] Generated deterministic dataset (seed={seed}, sha256={summary['combined_sha256'][:16]}...)")

    accounts = json.loads((data_dir / "accounts.json").read_text(encoding="utf-8"))
    orders = json.loads((data_dir / "orders.json").read_text(encoding="utf-8"))
    credit_requests = json.loads((data_dir / "credit_requests.json").read_text(encoding="utf-8"))

    conn = connect_with_retry(dsn)
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM crm.accounts;")
                existing = cur.fetchone()[0]
                if existing > 0 and not reset:
                    print(f"[seed] crm.accounts already has {existing} rows; skipping (idempotent).")
                    return {"skipped": True, "accounts": existing}

                if reset:
                    cur.execute("TRUNCATE TABLE erp.credit_requests, erp.orders, crm.accounts CASCADE;")

                execute_values(
                    cur,
                    """
                    INSERT INTO crm.accounts (id, display_name, region, segment, status, credit_vnd, updated_at)
                    VALUES %s
                    ON CONFLICT (id) DO NOTHING
                    """,
                    [
                        (
                            a["id"],
                            a["display_name"],
                            a["region"],
                            a["segment"],
                            a["status"],
                            a["credit_vnd"],
                            a["updated_at"],
                        )
                        for a in accounts
                    ],
                )

                execute_values(
                    cur,
                    """
                    INSERT INTO erp.orders (id, account_id, amount_vnd, status, updated_at)
                    VALUES %s
                    ON CONFLICT (id) DO NOTHING
                    """,
                    [
                        (
                            o["id"],
                            o["account_id"],
                            o["amount_vnd"],
                            o["status"],
                            o["updated_at"],
                        )
                        for o in orders
                    ],
                )

                execute_values(
                    cur,
                    """
                    INSERT INTO erp.credit_requests (id, account_id, requested_vnd, reason, status, idempotency_key, updated_at)
                    VALUES %s
                    ON CONFLICT (id) DO NOTHING
                    """,
                    [
                        (
                            r["id"],
                            r["account_id"],
                            r["requested_vnd"],
                            r["reason"],
                            r["status"],
                            r["idempotency_key"],
                            r["updated_at"],
                        )
                        for r in credit_requests
                    ],
                )

                cur.execute("SELECT COUNT(*) FROM crm.accounts;")
                n_acc = cur.fetchone()[0]
                cur.execute("SELECT COUNT(*) FROM erp.orders;")
                n_ord = cur.fetchone()[0]
                cur.execute("SELECT COUNT(*) FROM erp.credit_requests;")
                n_req = cur.fetchone()[0]
                result = {"skipped": False, "accounts": n_acc, "orders": n_ord, "credit_requests": n_req}
                print(f"[seed] Seeded Postgres capstone DB: {result}")
                return result
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed Postgres capstone DB deterministically")
    parser.add_argument(
        "--dsn",
        default=os.environ.get("PG_ADMIN_DSN"),
        help="Postgres DSN (or set PG_ADMIN_DSN / PG_HOST + PG_ADMIN_PASSWORD)",
    )
    parser.add_argument("--data-dir", type=Path, default=Path(os.environ.get("DATA_OUT_DIR", "data/generated")))
    parser.add_argument("--seed", type=int, default=int(os.environ.get("DATA_SEED", DEFAULT_SEED)))
    parser.add_argument("--reset", action="store_true", help="Truncate and re-seed from scratch")
    args = parser.parse_args()

    dsn = args.dsn
    if not dsn:
        host = os.environ.get("PG_HOST", "postgres")
        port = os.environ.get("PG_PORT", "5432")
        user = os.environ.get("PG_ADMIN_USER", "postgres")
        pwd = os.environ.get("PG_ADMIN_PASSWORD", "")
        db = os.environ.get("PG_DB", "capstone")
        if not pwd:
            print("ERROR: Set --dsn or PG_ADMIN_PASSWORD", file=sys.stderr)
            sys.exit(1)
        dsn = f"postgresql://{user}:{pwd}@{host}:{port}/{db}"

    seed_database(dsn=dsn, data_dir=args.data_dir, seed=args.seed, reset=args.reset)


if __name__ == "__main__":
    main()
