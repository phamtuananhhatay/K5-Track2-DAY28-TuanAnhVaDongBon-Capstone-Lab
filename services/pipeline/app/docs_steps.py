"""Document pipeline steps: docs_bronze -> docs_silver -> docs_contract -> docs_embed (Qdrant)."""

from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb
import httpx
import pyarrow as pa

from app.cdc_steps import run_contract_checks
from app.config import settings
from app.lineage import emit_lineage, make_run_uuid
from app.metrics import PIPELINE_STEP_DURATION_SECONDS, PIPELINE_STEPS_TOTAL
from app.storage import read_delta_arrow, write_delta_arrow

_docs_lock = threading.Lock()

DOCS_BRONZE_SCHEMA = pa.schema(
    [
        ("snapshot_id", pa.string()),
        ("snapshot_hash", pa.string()),
        ("doc_id", pa.string()),
        ("revision", pa.string()),
        ("title", pa.string()),
        ("category", pa.string()),
        ("min_role", pa.string()),
        ("content", pa.string()),
        ("ingested_at", pa.string()),
    ]
)

DOCS_SILVER_SCHEMA = pa.schema(
    [
        ("id", pa.string()),
        ("title", pa.string()),
        ("category", pa.string()),
        ("min_role", pa.string()),
        ("content", pa.string()),
        ("revision", pa.string()),
    ]
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _doc_revision(doc: dict[str, Any]) -> str:
    canonical = json.dumps(
        {
            "id": doc.get("id", ""),
            "title": doc.get("title", ""),
            "category": doc.get("category", ""),
            "min_role": doc.get("min_role", ""),
            "content": doc.get("content", ""),
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _deterministic_point_id(doc_id: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"vin-day28:qdrant:doc:{doc_id}"))


def step_docs_bronze(airflow_run_id: str) -> dict[str, Any]:
    t0 = time.monotonic()
    run_uuid = make_run_uuid(airflow_run_id, "docs_bronze")
    emit_lineage(
        event_type="START",
        step="docs_bronze",
        run_uuid=run_uuid,
        airflow_run_id=airflow_run_id,
        inputs=["files/documents.json"],
    )

    with _docs_lock:
        try:
            docs_path = Path(settings.docs_json_path)
            if not docs_path.exists():
                raise FileNotFoundError(f"Documents JSON not found at {docs_path}")

            raw_docs = json.loads(docs_path.read_text(encoding="utf-8"))
            if not isinstance(raw_docs, list):
                raise ValueError("documents.json must be a JSON array")

            revisions: list[tuple[str, str]] = []
            enriched: list[dict[str, Any]] = []
            for d in raw_docs:
                rev = _doc_revision(d)
                doc_id = str(d.get("id", ""))
                revisions.append((doc_id, rev))
                enriched.append({**d, "_rev": rev})

            snapshot_hash = hashlib.sha256(
                "|".join(f"{k}:{v}" for k, v in sorted(revisions)).encode("utf-8")
            ).hexdigest()

            existing = read_delta_arrow("bronze/documents")
            if existing is not None and existing.num_rows > 0:
                con = duckdb.connect(":memory:")
                try:
                    con.register("b_docs", existing)
                    last_hash = con.execute(
                        "SELECT snapshot_hash FROM b_docs ORDER BY ingested_at DESC LIMIT 1"
                    ).fetchone()
                    if last_hash and last_hash[0] == snapshot_hash:
                        PIPELINE_STEPS_TOTAL.labels(step="docs_bronze", outcome="ok").inc()
                        PIPELINE_STEP_DURATION_SECONDS.labels(step="docs_bronze").observe(time.monotonic() - t0)
                        emit_lineage(
                            event_type="COMPLETE",
                            step="docs_bronze",
                            run_uuid=run_uuid,
                            airflow_run_id=airflow_run_id,
                            inputs=["files/documents.json"],
                            outputs=[{"name": "bronze/documents", "rowCount": 0}],
                        )
                        return {"changed": False, "rows": 0, "snapshot_hash": snapshot_hash}
                finally:
                    con.close()

            now_iso = _now_iso()
            snapshot_id = f"snap-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ')}"
            rows = [
                {
                    "snapshot_id": snapshot_id,
                    "snapshot_hash": snapshot_hash,
                    "doc_id": str(d.get("id", "")),
                    "revision": d["_rev"],
                    "title": str(d.get("title", "")),
                    "category": str(d.get("category", "")),
                    "min_role": str(d.get("min_role", "")),
                    "content": str(d.get("content", "")),
                    "ingested_at": now_iso,
                }
                for d in enriched
            ]
            arrow_tbl = pa.Table.from_pylist(rows, schema=DOCS_BRONZE_SCHEMA)
            ver = write_delta_arrow("bronze/documents", arrow_tbl, mode="append")

            PIPELINE_STEPS_TOTAL.labels(step="docs_bronze", outcome="ok").inc()
            PIPELINE_STEP_DURATION_SECONDS.labels(step="docs_bronze").observe(time.monotonic() - t0)
            emit_lineage(
                event_type="COMPLETE",
                step="docs_bronze",
                run_uuid=run_uuid,
                airflow_run_id=airflow_run_id,
                inputs=["files/documents.json"],
                outputs=[{"name": "bronze/documents", "rowCount": len(rows), "version": ver}],
            )
            return {
                "changed": True,
                "rows": len(rows),
                "snapshot_id": snapshot_id,
                "snapshot_hash": snapshot_hash,
                "version": ver,
            }
        except Exception as exc:
            PIPELINE_STEPS_TOTAL.labels(step="docs_bronze", outcome="error").inc()
            PIPELINE_STEP_DURATION_SECONDS.labels(step="docs_bronze").observe(time.monotonic() - t0)
            emit_lineage(
                event_type="FAIL",
                step="docs_bronze",
                run_uuid=run_uuid,
                airflow_run_id=airflow_run_id,
                inputs=["files/documents.json"],
                error_message=str(exc),
            )
            raise


def step_docs_silver(airflow_run_id: str) -> dict[str, Any]:
    t0 = time.monotonic()
    run_uuid = make_run_uuid(airflow_run_id, "docs_silver")
    emit_lineage(
        event_type="START",
        step="docs_silver",
        run_uuid=run_uuid,
        airflow_run_id=airflow_run_id,
        inputs=["bronze/documents"],
    )

    with _docs_lock:
        try:
            bronze_tbl = read_delta_arrow("bronze/documents")
            if bronze_tbl is None or bronze_tbl.num_rows == 0:
                raise RuntimeError("bronze/documents is empty; run docs_bronze first.")

            con = duckdb.connect(":memory:")
            try:
                con.register("b_docs", bronze_tbl)
                latest_snap = con.execute(
                    "SELECT snapshot_id FROM b_docs ORDER BY ingested_at DESC LIMIT 1"
                ).fetchone()[0]
                cur = con.execute(
                    """
                    WITH latest AS (
                        SELECT
                            doc_id AS id,
                            title,
                            category,
                            min_role,
                            content,
                            revision,
                            ROW_NUMBER() OVER (PARTITION BY doc_id ORDER BY ingested_at DESC) AS rn
                        FROM b_docs
                        WHERE snapshot_id = ?
                    )
                    SELECT id, title, category, min_role, content, revision
                    FROM latest
                    WHERE rn = 1
                    ORDER BY id
                    """,
                    [latest_snap],
                )
                cols = [d[0] for d in cur.description]
                silver_rows = [dict(zip(cols, r)) for r in cur.fetchall()]
            finally:
                con.close()

            arrow_tbl = pa.Table.from_pylist(silver_rows, schema=DOCS_SILVER_SCHEMA)
            ver = write_delta_arrow("silver/documents", arrow_tbl, mode="overwrite")

            PIPELINE_STEPS_TOTAL.labels(step="docs_silver", outcome="ok").inc()
            PIPELINE_STEP_DURATION_SECONDS.labels(step="docs_silver").observe(time.monotonic() - t0)
            emit_lineage(
                event_type="COMPLETE",
                step="docs_silver",
                run_uuid=run_uuid,
                airflow_run_id=airflow_run_id,
                inputs=["bronze/documents"],
                outputs=[{"name": "silver/documents", "rowCount": len(silver_rows), "version": ver}],
            )
            return {"changed": True, "rows": len(silver_rows), "version": ver}
        except Exception as exc:
            PIPELINE_STEPS_TOTAL.labels(step="docs_silver", outcome="error").inc()
            PIPELINE_STEP_DURATION_SECONDS.labels(step="docs_silver").observe(time.monotonic() - t0)
            emit_lineage(
                event_type="FAIL",
                step="docs_silver",
                run_uuid=run_uuid,
                airflow_run_id=airflow_run_id,
                inputs=["bronze/documents"],
                error_message=str(exc),
            )
            raise


def step_docs_contract(airflow_run_id: str) -> dict[str, Any]:
    with _docs_lock:
        docs_tbl = read_delta_arrow("silver/documents")
        if docs_tbl is None:
            raise RuntimeError("silver/documents missing; run docs_silver first.")
        return run_contract_checks(
            dataset_key="documents_silver",
            step_name="docs_contract",
            tables={"documents": docs_tbl},
            airflow_run_id=airflow_run_id,
        )


def _qdrant_headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if settings.qdrant_api_key:
        headers["api-key"] = settings.qdrant_api_key
    return headers


def _ensure_qdrant_collection(client: httpx.Client) -> None:
    base = settings.qdrant_url.rstrip("/")
    col = settings.qdrant_collection
    resp = client.get(f"{base}/collections/{col}", headers=_qdrant_headers())
    if resp.status_code == 404:
        create_resp = client.put(
            f"{base}/collections/{col}",
            headers=_qdrant_headers(),
            json={
                "vectors": {
                    "size": settings.embed_expected_dim,
                    "distance": "Cosine",
                }
            },
        )
        create_resp.raise_for_status()
    else:
        resp.raise_for_status()

    # Ensure keyword payload indexes on doc_id, category, min_role
    for field in ("doc_id", "category", "min_role"):
        idx_resp = client.put(
            f"{base}/collections/{col}/index",
            headers=_qdrant_headers(),
            params={"wait": "true"},
            json={"field_name": field, "field_schema": "keyword"},
        )
        idx_resp.raise_for_status()


def _fetch_embeddings(client: httpx.Client, texts: list[str]) -> list[list[float]]:
    headers = {"Content-Type": "application/json"}
    if settings.embed_api_key:
        headers["Authorization"] = f"Bearer {settings.embed_api_key}"

    resp = client.post(
        settings.embed_api_url,
        headers=headers,
        json={"model": settings.embed_model, "input": texts},
        timeout=120.0,
    )
    resp.raise_for_status()
    data = resp.json().get("data", [])
    data.sort(key=lambda x: x.get("index", 0))
    vectors = [item["embedding"] for item in data]
    if len(vectors) != len(texts):
        raise ValueError(f"Embedding count mismatch: expected {len(texts)}, got {len(vectors)}")
    for idx, vec in enumerate(vectors):
        if len(vec) != settings.embed_expected_dim:
            raise ValueError(
                f"Embedding dim mismatch at item {idx}: expected {settings.embed_expected_dim}, got {len(vec)}"
            )
    return vectors


def _scroll_existing_point_ids(client: httpx.Client) -> dict[str, str]:
    """Return mapping of point_id -> doc_id currently stored in Qdrant."""
    base = settings.qdrant_url.rstrip("/")
    col = settings.qdrant_collection
    existing: dict[str, str] = {}
    offset = None
    while True:
        body: dict[str, Any] = {"limit": 256, "with_payload": ["doc_id"], "with_vector": False}
        if offset is not None:
            body["offset"] = offset
        resp = client.post(
            f"{base}/collections/{col}/points/scroll",
            headers=_qdrant_headers(),
            json=body,
        )
        resp.raise_for_status()
        result = resp.json().get("result", {})
        for pt in result.get("points", []):
            pid = str(pt["id"])
            doc_id = str((pt.get("payload") or {}).get("doc_id", ""))
            existing[pid] = doc_id
        offset = result.get("next_page_offset")
        if offset is None:
            break
    return existing


def step_docs_embed(airflow_run_id: str) -> dict[str, Any]:
    t0 = time.monotonic()
    run_uuid = make_run_uuid(airflow_run_id, "docs_embed")
    emit_lineage(
        event_type="START",
        step="docs_embed",
        run_uuid=run_uuid,
        airflow_run_id=airflow_run_id,
        inputs=["silver/documents"],
    )

    with _docs_lock:
        try:
            docs_tbl = read_delta_arrow("silver/documents")
            if docs_tbl is None or docs_tbl.num_rows == 0:
                raise RuntimeError("silver/documents missing or empty; run docs_silver first.")

            docs = docs_tbl.to_pylist()
            base = settings.qdrant_url.rstrip("/")
            col = settings.qdrant_collection
            batch_size = max(1, settings.embed_batch_size)
            upserted = 0
            desired_point_ids: set[str] = set()

            with httpx.Client(timeout=60.0) as client:
                _ensure_qdrant_collection(client)

                for start in range(0, len(docs), batch_size):
                    batch = docs[start : start + batch_size]
                    texts = [f"{d['title']}\n\n{d['content']}" for d in batch]
                    vectors = _fetch_embeddings(client, texts)

                    points = []
                    for d, vec in zip(batch, vectors):
                        pid = _deterministic_point_id(d["id"])
                        desired_point_ids.add(pid)
                        points.append(
                            {
                                "id": pid,
                                "vector": vec,
                                "payload": {
                                    "doc_id": d["id"],
                                    "id": d["id"],
                                    "title": d["title"],
                                    "category": d["category"],
                                    "min_role": d["min_role"],
                                    "content": d["content"],
                                    "revision": d["revision"],
                                },
                            }
                        )

                    upsert_resp = client.put(
                        f"{base}/collections/{col}/points",
                        headers=_qdrant_headers(),
                        params={"wait": "true"},
                        json={"points": points},
                    )
                    upsert_resp.raise_for_status()
                    upserted += len(points)

                existing_map = _scroll_existing_point_ids(client)
                stale_ids = [pid for pid in existing_map if pid not in desired_point_ids]
                if stale_ids:
                    del_resp = client.post(
                        f"{base}/collections/{col}/points/delete",
                        headers=_qdrant_headers(),
                        params={"wait": "true"},
                        json={"points": stale_ids},
                    )
                    del_resp.raise_for_status()

            PIPELINE_STEPS_TOTAL.labels(step="docs_embed", outcome="ok").inc()
            PIPELINE_STEP_DURATION_SECONDS.labels(step="docs_embed").observe(time.monotonic() - t0)
            emit_lineage(
                event_type="COMPLETE",
                step="docs_embed",
                run_uuid=run_uuid,
                airflow_run_id=airflow_run_id,
                inputs=["silver/documents"],
                outputs=[{"name": f"qdrant/{col}", "rowCount": upserted}],
            )
            return {
                "changed": True,
                "upserted": upserted,
                "deleted": len(stale_ids),
                "vector_dim": settings.embed_expected_dim,
            }
        except Exception as exc:
            PIPELINE_STEPS_TOTAL.labels(step="docs_embed", outcome="error").inc()
            PIPELINE_STEP_DURATION_SECONDS.labels(step="docs_embed").observe(time.monotonic() - t0)
            emit_lineage(
                event_type="FAIL",
                step="docs_embed",
                run_uuid=run_uuid,
                airflow_run_id=airflow_run_id,
                inputs=["silver/documents"],
                error_message=str(exc),
            )
            raise
