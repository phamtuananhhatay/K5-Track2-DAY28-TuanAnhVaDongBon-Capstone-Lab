"""CDC Lakehouse steps: bronze -> silver -> contract -> gold -> publish + Gold read helpers."""

from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb
import psycopg2
import pyarrow as pa
import yaml
from confluent_kafka import Consumer, TopicPartition
from psycopg2.extras import execute_values

from app.config import settings
from app.lineage import emit_lineage, make_run_uuid
from app.metrics import (
    PIPELINE_CDC_DELAY_SECONDS,
    PIPELINE_CONTRACT_FAILURES_TOTAL,
    PIPELINE_GOLD_VERSION,
    PIPELINE_PUBLISHED_SECONDS,
    PIPELINE_STEP_DURATION_SECONDS,
    PIPELINE_STEPS_TOTAL,
)
from app.storage import (
    get_json,
    open_delta,
    put_json,
    read_delta_arrow,
    write_delta_arrow,
)

_cdc_lock = threading.Lock()

TOPIC_SPECS: dict[str, dict[str, Any]] = {
    "vin.crm.accounts": {"table": "accounts", "id_re": re.compile(r"^C-[0-9]+$")},
    "vin.erp.orders": {"table": "orders", "id_re": re.compile(r"^O-[0-9]+$")},
    "vin.erp.credit_requests": {"table": "credit_requests", "id_re": re.compile(r"^R-[0-9]+$")},
}

VALID_OPS = {"c", "r", "u", "d"}

BRONZE_SCHEMA = pa.schema(
    [
        ("topic", pa.string()),
        ("partition_id", pa.int32()),
        ("offset_id", pa.int64()),
        ("key_id", pa.string()),
        ("op", pa.string()),
        ("after_json", pa.string()),
        ("source_ms", pa.int64()),
        ("ingested_at", pa.string()),
    ]
)

ACCOUNTS_SCHEMA = pa.schema(
    [
        ("id", pa.string()),
        ("display_name", pa.string()),
        ("region", pa.string()),
        ("segment", pa.string()),
        ("status", pa.string()),
        ("credit_vnd", pa.int64()),
        ("updated_at", pa.string()),
    ]
)

ORDERS_SCHEMA = pa.schema(
    [
        ("id", pa.string()),
        ("account_id", pa.string()),
        ("amount_vnd", pa.int64()),
        ("status", pa.string()),
        ("updated_at", pa.string()),
    ]
)

CREDIT_REQUESTS_SCHEMA = pa.schema(
    [
        ("id", pa.string()),
        ("account_id", pa.string()),
        ("requested_vnd", pa.int64()),
        ("reason", pa.string()),
        ("status", pa.string()),
        ("idempotency_key", pa.string()),
        ("updated_at", pa.string()),
    ]
)

OFFSETS_CHECKPOINT_KEY = "bronze/_offsets.json"
MANIFEST_KEY = "manifests/latest.json"


class ContractViolationError(Exception):
    def __init__(self, payload: dict[str, Any]):
        super().__init__(payload.get("message", "Data contract violation"))
        self.payload = payload


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _load_max_offsets() -> dict[str, dict[str, int]]:
    """Combine max offsets from Delta bronze/cdc and checkpoint JSON (for tombstones/quarantined msgs)."""
    merged: dict[str, dict[str, int]] = {}
    saved = get_json(OFFSETS_CHECKPOINT_KEY)
    if isinstance(saved, dict):
        for topic, parts in saved.items():
            if isinstance(parts, dict):
                merged[topic] = {str(p): int(off) for p, off in parts.items()}

    bronze_tbl = read_delta_arrow("bronze/cdc")
    if bronze_tbl is not None and bronze_tbl.num_rows > 0:
        con = duckdb.connect(":memory:")
        try:
            con.register("bronze_cdc", bronze_tbl)
            rows = con.execute(
                "SELECT topic, partition_id, MAX(offset_id) AS max_off FROM bronze_cdc GROUP BY topic, partition_id"
            ).fetchall()
            for topic, part, max_off in rows:
                t_map = merged.setdefault(str(topic), {})
                p_key = str(int(part))
                t_map[p_key] = max(t_map.get(p_key, -1), int(max_off))
        finally:
            con.close()
    return merged


def _save_max_offsets(offsets: dict[str, dict[str, int]]) -> None:
    put_json(OFFSETS_CHECKPOINT_KEY, offsets)


def _extract_key_id(msg_key: bytes | None, payload: dict[str, Any] | None) -> str | None:
    if msg_key:
        try:
            key_obj = json.loads(msg_key.decode("utf-8"))
            if isinstance(key_obj, dict):
                if "payload" in key_obj and isinstance(key_obj["payload"], dict):
                    key_obj = key_obj["payload"]
                if "id" in key_obj and key_obj["id"] is not None:
                    return str(key_obj["id"])
            elif isinstance(key_obj, str):
                return key_obj
        except Exception:  # noqa: BLE001
            pass
    if isinstance(payload, dict):
        for side in ("after", "before"):
            obj = payload.get(side)
            if isinstance(obj, dict) and obj.get("id") is not None:
                return str(obj["id"])
    return None


def _unwrap_debezium_payload(raw_value: bytes) -> dict[str, Any]:
    obj = json.loads(raw_value.decode("utf-8"))
    if isinstance(obj, dict) and "payload" in obj and isinstance(obj["payload"], dict) and "op" in obj["payload"]:
        return obj["payload"]
    if not isinstance(obj, dict):
        raise ValueError("Kafka value is not a JSON object")
    return obj


def step_bronze(airflow_run_id: str) -> dict[str, Any]:
    t0 = time.monotonic()
    run_uuid = make_run_uuid(airflow_run_id, "bronze")
    emit_lineage(
        event_type="START",
        step="bronze",
        run_uuid=run_uuid,
        airflow_run_id=airflow_run_id,
        inputs=list(TOPIC_SPECS.keys()),
    )

    with _cdc_lock:
        try:
            offsets = _load_max_offsets()
            consumer = Consumer(
                {
                    "bootstrap.servers": settings.kafka_bootstrap_servers,
                    "group.id": "vin-day28-bronze-reader",
                    "enable.auto.commit": False,
                    "auto.offset.reset": "earliest",
                    "session.timeout.ms": 15000,
                }
            )

            valid_rows: list[dict[str, Any]] = []
            quarantine_rows: list[dict[str, Any]] = []
            tombstone_count = 0
            offsets_advanced = False

            try:
                md = consumer.list_topics(timeout=10.0)
                assignments: list[TopicPartition] = []
                high_targets: dict[tuple[str, int], int] = {}

                for topic in TOPIC_SPECS:
                    t_meta = md.topics.get(topic)
                    if t_meta is None or t_meta.error is not None:
                        continue
                    for part_id in t_meta.partitions:
                        tp = TopicPartition(topic, part_id)
                        low, high = consumer.get_watermark_offsets(tp, timeout=10.0)
                        last_off = offsets.get(topic, {}).get(str(part_id), -1)
                        start_off = max(low, last_off + 1)
                        if start_off < high:
                            assignments.append(TopicPartition(topic, part_id, start_off))
                            high_targets[(topic, part_id)] = high

                if assignments:
                    consumer.assign(assignments)
                    reached: set[tuple[str, int]] = set()
                    deadline = time.monotonic() + max(settings.kafka_poll_timeout_sec, 5.0)
                    consumed_total = 0

                    while (
                        len(reached) < len(high_targets)
                        and consumed_total < settings.kafka_max_batch_size
                        and time.monotonic() < deadline
                    ):
                        msg = consumer.poll(timeout=0.5)
                        if msg is None:
                            continue
                        if msg.error():
                            continue

                        topic = msg.topic()
                        part_id = int(msg.partition())
                        off_id = int(msg.offset())
                        consumed_total += 1
                        deadline = time.monotonic() + 2.0  # extend slightly while data flows

                        t_map = offsets.setdefault(topic, {})
                        p_key = str(part_id)
                        if off_id > t_map.get(p_key, -1):
                            t_map[p_key] = off_id
                            offsets_advanced = True

                        if off_id >= high_targets.get((topic, part_id), 0) - 1:
                            reached.add((topic, part_id))

                        raw_val = msg.value()
                        if raw_val is None or len(raw_val) == 0:
                            # Debezium tombstone after delete
                            tombstone_count += 1
                            continue

                        try:
                            payload = _unwrap_debezium_payload(raw_val)
                            op = payload.get("op")
                            key_id = _extract_key_id(msg.key(), payload)
                            spec = TOPIC_SPECS[topic]
                            if op not in VALID_OPS:
                                raise ValueError(f"Invalid op: {op!r}")
                            if not key_id or not spec["id_re"].match(key_id):
                                raise ValueError(f"Invalid key_id for {topic}: {key_id!r}")
                            after = payload.get("after")
                            if op != "d" and not isinstance(after, dict):
                                raise ValueError(f"Missing 'after' object for op={op}")

                            source = payload.get("source") if isinstance(payload.get("source"), dict) else {}
                            source_ms = int(source.get("ts_ms") or payload.get("ts_ms") or int(time.time() * 1000))

                            valid_rows.append(
                                {
                                    "topic": topic,
                                    "partition_id": part_id,
                                    "offset_id": off_id,
                                    "key_id": key_id,
                                    "op": str(op),
                                    "after_json": json.dumps(after, ensure_ascii=False) if after is not None else "",
                                    "source_ms": source_ms,
                                    "ingested_at": _now_iso(),
                                }
                            )
                        except Exception as parse_err:  # noqa: BLE001
                            PIPELINE_CONTRACT_FAILURES_TOTAL.labels(dataset="bronze_cdc", check_id="envelope").inc()
                            quarantine_rows.append(
                                {
                                    "topic": topic,
                                    "partition_id": part_id,
                                    "offset_id": off_id,
                                    "error": str(parse_err),
                                    "raw_key": msg.key().decode("utf-8", errors="replace") if msg.key() else None,
                                    "raw_value": raw_val.decode("utf-8", errors="replace")[:2000],
                                    "airflow_run_id": airflow_run_id,
                                    "quarantined_at": _now_iso(),
                                }
                            )
            finally:
                consumer.close()

            if quarantine_rows:
                q_ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                put_json(f"quarantine/bronze/{q_ts}_{run_uuid[:8]}.json", quarantine_rows)

            if valid_rows:
                arrow_tbl = pa.Table.from_pylist(valid_rows, schema=BRONZE_SCHEMA)
                version = write_delta_arrow("bronze/cdc", arrow_tbl, mode="append")
                _save_max_offsets(offsets)
                PIPELINE_STEPS_TOTAL.labels(step="bronze", outcome="ok").inc()
                PIPELINE_STEP_DURATION_SECONDS.labels(step="bronze").observe(time.monotonic() - t0)
                emit_lineage(
                    event_type="COMPLETE",
                    step="bronze",
                    run_uuid=run_uuid,
                    airflow_run_id=airflow_run_id,
                    inputs=list(TOPIC_SPECS.keys()),
                    outputs=[{"name": "bronze/cdc", "rowCount": len(valid_rows), "version": version}],
                )
                return {
                    "changed": True,
                    "rows": len(valid_rows),
                    "quarantined": len(quarantine_rows),
                    "tombstones": tombstone_count,
                    "bronze_version": version,
                }

            if offsets_advanced:
                _save_max_offsets(offsets)

            # Heartbeat metric: bronze always records outcome="ok" when poll succeeds cleanly
            PIPELINE_STEPS_TOTAL.labels(step="bronze", outcome="ok").inc()
            PIPELINE_STEP_DURATION_SECONDS.labels(step="bronze").observe(time.monotonic() - t0)
            emit_lineage(
                event_type="COMPLETE",
                step="bronze",
                run_uuid=run_uuid,
                airflow_run_id=airflow_run_id,
                inputs=list(TOPIC_SPECS.keys()),
                outputs=[{"name": "bronze/cdc", "rowCount": 0}],
            )
            return {
                "changed": False,
                "rows": 0,
                "quarantined": len(quarantine_rows),
                "tombstones": tombstone_count,
            }
        except Exception as exc:
            PIPELINE_STEPS_TOTAL.labels(step="bronze", outcome="error").inc()
            PIPELINE_STEP_DURATION_SECONDS.labels(step="bronze").observe(time.monotonic() - t0)
            emit_lineage(
                event_type="FAIL",
                step="bronze",
                run_uuid=run_uuid,
                airflow_run_id=airflow_run_id,
                inputs=list(TOPIC_SPECS.keys()),
                error_message=str(exc),
            )
            raise


def _to_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    return int(val)


def _to_str(val: Any) -> str | None:
    if val is None:
        return None
    return str(val)


def _build_silver_rows(table_name: str, raw_afters: list[str]) -> tuple[list[dict[str, Any]], pa.Schema]:
    rows: list[dict[str, Any]] = []
    if table_name == "accounts":
        for js in raw_afters:
            obj = json.loads(js)
            rows.append(
                {
                    "id": _to_str(obj.get("id")),
                    "display_name": _to_str(obj.get("display_name")),
                    "region": _to_str(obj.get("region")),
                    "segment": _to_str(obj.get("segment")),
                    "status": _to_str(obj.get("status")),
                    "credit_vnd": _to_int(obj.get("credit_vnd")),
                    "updated_at": _to_str(obj.get("updated_at")),
                }
            )
        return rows, ACCOUNTS_SCHEMA

    if table_name == "orders":
        for js in raw_afters:
            obj = json.loads(js)
            rows.append(
                {
                    "id": _to_str(obj.get("id")),
                    "account_id": _to_str(obj.get("account_id")),
                    "amount_vnd": _to_int(obj.get("amount_vnd")),
                    "status": _to_str(obj.get("status")),
                    "updated_at": _to_str(obj.get("updated_at")),
                }
            )
        return rows, ORDERS_SCHEMA

    if table_name == "credit_requests":
        for js in raw_afters:
            obj = json.loads(js)
            rows.append(
                {
                    "id": _to_str(obj.get("id")),
                    "account_id": _to_str(obj.get("account_id")),
                    "requested_vnd": _to_int(obj.get("requested_vnd")),
                    "reason": _to_str(obj.get("reason")),
                    "status": _to_str(obj.get("status")),
                    "idempotency_key": _to_str(obj.get("idempotency_key")),
                    "updated_at": _to_str(obj.get("updated_at")),
                }
            )
        return rows, CREDIT_REQUESTS_SCHEMA

    raise ValueError(f"Unknown silver table: {table_name}")


def step_silver(airflow_run_id: str) -> dict[str, Any]:
    t0 = time.monotonic()
    run_uuid = make_run_uuid(airflow_run_id, "silver")
    emit_lineage(
        event_type="START",
        step="silver",
        run_uuid=run_uuid,
        airflow_run_id=airflow_run_id,
        inputs=["bronze/cdc"],
    )

    with _cdc_lock:
        try:
            bronze_tbl = read_delta_arrow("bronze/cdc")
            if bronze_tbl is None:
                raise RuntimeError("bronze/cdc does not exist yet; run bronze step first.")

            con = duckdb.connect(":memory:")
            outputs_meta: list[dict[str, Any]] = []
            counts: dict[str, int] = {}
            versions: dict[str, int] = {}
            try:
                con.register("bronze_cdc", bronze_tbl)
                for topic, spec in TOPIC_SPECS.items():
                    t_name = spec["table"]
                    res = con.execute(
                        """
                        WITH ranked AS (
                            SELECT
                                key_id,
                                op,
                                after_json,
                                ROW_NUMBER() OVER (
                                    PARTITION BY key_id
                                    ORDER BY offset_id DESC, source_ms DESC
                                ) AS rn
                            FROM bronze_cdc
                            WHERE topic = ?
                        )
                        SELECT after_json
                        FROM ranked
                        WHERE rn = 1 AND op <> 'd' AND after_json IS NOT NULL AND after_json <> ''
                        ORDER BY key_id
                        """,
                        [topic],
                    ).fetchall()
                    raw_afters = [r[0] for r in res]
                    parsed_rows, schema = _build_silver_rows(t_name, raw_afters)
                    arrow_tbl = pa.Table.from_pylist(parsed_rows, schema=schema)
                    ver = write_delta_arrow(f"silver/{t_name}", arrow_tbl, mode="overwrite")
                    counts[t_name] = len(parsed_rows)
                    versions[t_name] = ver
                    outputs_meta.append({"name": f"silver/{t_name}", "rowCount": len(parsed_rows), "version": ver})
            finally:
                con.close()

            PIPELINE_STEPS_TOTAL.labels(step="silver", outcome="ok").inc()
            PIPELINE_STEP_DURATION_SECONDS.labels(step="silver").observe(time.monotonic() - t0)
            emit_lineage(
                event_type="COMPLETE",
                step="silver",
                run_uuid=run_uuid,
                airflow_run_id=airflow_run_id,
                inputs=["bronze/cdc"],
                outputs=outputs_meta,
            )
            return {"changed": True, "tables": counts, "versions": versions}
        except Exception as exc:
            PIPELINE_STEPS_TOTAL.labels(step="silver", outcome="error").inc()
            PIPELINE_STEP_DURATION_SECONDS.labels(step="silver").observe(time.monotonic() - t0)
            emit_lineage(
                event_type="FAIL",
                step="silver",
                run_uuid=run_uuid,
                airflow_run_id=airflow_run_id,
                inputs=["bronze/cdc"],
                error_message=str(exc),
            )
            raise


def run_contract_checks(
    *,
    dataset_key: str,
    step_name: str,
    tables: dict[str, pa.Table],
    airflow_run_id: str,
) -> dict[str, Any]:
    t0 = time.monotonic()
    run_uuid = make_run_uuid(airflow_run_id, step_name)
    input_names = [f"silver/{k}" for k in tables]
    emit_lineage(
        event_type="START",
        step=step_name,
        run_uuid=run_uuid,
        airflow_run_id=airflow_run_id,
        inputs=input_names,
    )

    try:
        contract_path = Path(settings.contract_yaml_path)
        contract_doc = yaml.safe_load(contract_path.read_text(encoding="utf-8"))
        checks = contract_doc["datasets"][dataset_key]["checks"]

        con = duckdb.connect(":memory:")
        results: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        try:
            for t_name, arrow_tbl in tables.items():
                con.register(t_name, arrow_tbl)

            for chk in checks:
                chk_id = chk["id"]
                violations = int(con.execute(chk["sql"]).fetchone()[0])
                entry: dict[str, Any] = {
                    "id": chk_id,
                    "table": chk.get("table", ""),
                    "description": chk.get("description", ""),
                    "violations": violations,
                    "passed": violations == 0,
                }
                if violations > 0:
                    PIPELINE_CONTRACT_FAILURES_TOTAL.labels(dataset=dataset_key, check_id=chk_id).inc()
                    samples: list[dict[str, Any]] = []
                    if chk.get("sample_sql"):
                        cur = con.execute(chk["sample_sql"])
                        cols = [d[0] for d in cur.description]
                        for row in cur.fetchall():
                            samples.append(dict(zip(cols, row)))
                    entry["samples"] = samples
                    failed.append(entry)
                results.append(entry)
        finally:
            con.close()

        ts_slug = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
        report_key = f"contracts/{dataset_key}/{ts_slug}_{run_uuid[:8]}.json"
        report_payload = {
            "contract_id": contract_doc.get("id", "vin-day28-contract"),
            "dataset": dataset_key,
            "airflow_run_id": airflow_run_id,
            "evaluated_at": _now_iso(),
            "ok": len(failed) == 0,
            "total_checks": len(checks),
            "failed_count": len(failed),
            "results": results,
        }
        put_json(report_key, report_payload)

        if failed:
            quarantine_key = f"quarantine/contracts/{dataset_key}/{ts_slug}_{run_uuid[:8]}.json"
            put_json(
                quarantine_key,
                {
                    "dataset": dataset_key,
                    "airflow_run_id": airflow_run_id,
                    "quarantined_at": _now_iso(),
                    "report_key": report_key,
                    "failed": failed,
                },
            )
            PIPELINE_STEPS_TOTAL.labels(step=step_name, outcome="failed").inc()
            PIPELINE_STEP_DURATION_SECONDS.labels(step=step_name).observe(time.monotonic() - t0)
            err_msg = f"Data contract failed ({len(failed)}/{len(checks)} checks): {[f['id'] for f in failed]}"
            emit_lineage(
                event_type="FAIL",
                step=step_name,
                run_uuid=run_uuid,
                airflow_run_id=airflow_run_id,
                inputs=input_names,
                outputs=[{"name": f"quarantine/{dataset_key}", "rowCount": sum(f["violations"] for f in failed)}],
                error_message=err_msg,
            )
            raise ContractViolationError(
                {
                    "message": err_msg,
                    "failed": failed,
                    "report_key": report_key,
                    "quarantine_key": quarantine_key,
                }
            )

        PIPELINE_STEPS_TOTAL.labels(step=step_name, outcome="ok").inc()
        PIPELINE_STEP_DURATION_SECONDS.labels(step=step_name).observe(time.monotonic() - t0)
        emit_lineage(
            event_type="COMPLETE",
            step=step_name,
            run_uuid=run_uuid,
            airflow_run_id=airflow_run_id,
            inputs=input_names,
            outputs=[{"name": f"contracts/{dataset_key}", "rowCount": len(checks)}],
        )
        return {
            "ok": True,
            "changed": True,
            "checks": len(checks),
            "report_key": report_key,
        }
    except ContractViolationError:
        raise
    except Exception as exc:
        PIPELINE_STEPS_TOTAL.labels(step=step_name, outcome="error").inc()
        PIPELINE_STEP_DURATION_SECONDS.labels(step=step_name).observe(time.monotonic() - t0)
        emit_lineage(
            event_type="FAIL",
            step=step_name,
            run_uuid=run_uuid,
            airflow_run_id=airflow_run_id,
            inputs=input_names,
            error_message=str(exc),
        )
        raise


def step_contract(airflow_run_id: str) -> dict[str, Any]:
    with _cdc_lock:
        accounts = read_delta_arrow("silver/accounts")
        orders = read_delta_arrow("silver/orders")
        credit_requests = read_delta_arrow("silver/credit_requests")
        if accounts is None or orders is None or credit_requests is None:
            raise RuntimeError("Silver tables missing; run silver step first.")
        return run_contract_checks(
            dataset_key="cdc_silver",
            step_name="contract",
            tables={
                "accounts": accounts,
                "orders": orders,
                "credit_requests": credit_requests,
            },
            airflow_run_id=airflow_run_id,
        )


def step_gold(airflow_run_id: str) -> dict[str, Any]:
    t0 = time.monotonic()
    run_uuid = make_run_uuid(airflow_run_id, "gold")
    inputs = ["silver/accounts", "silver/orders", "silver/credit_requests"]
    emit_lineage(
        event_type="START",
        step="gold",
        run_uuid=run_uuid,
        airflow_run_id=airflow_run_id,
        inputs=inputs,
    )

    with _cdc_lock:
        try:
            accounts = read_delta_arrow("silver/accounts")
            orders = read_delta_arrow("silver/orders")
            credit_requests = read_delta_arrow("silver/credit_requests")
            if accounts is None or orders is None or credit_requests is None:
                raise RuntimeError("Silver tables missing; run silver step first.")

            con = duckdb.connect(":memory:")
            try:
                con.register("accounts", accounts)
                con.register("orders", orders)
                con.register("credit_requests", credit_requests)

                # Consistent definition: confirmed_total_vnd & confirmed_order_count include status IN ('confirmed', 'paid')
                account_facts_tbl = con.execute(
                    """
                    WITH order_agg AS (
                        SELECT
                            account_id,
                            COUNT(*) FILTER (WHERE status IN ('confirmed', 'paid')) AS confirmed_order_count,
                            COALESCE(SUM(amount_vnd) FILTER (WHERE status IN ('confirmed', 'paid')), 0) AS confirmed_total_vnd
                        FROM orders
                        GROUP BY account_id
                    ),
                    req_agg AS (
                        SELECT
                            account_id,
                            COUNT(*) FILTER (WHERE status = 'submitted') AS open_credit_requests
                        FROM credit_requests
                        GROUP BY account_id
                    )
                    SELECT
                        a.id AS account_id,
                        a.display_name,
                        a.region,
                        a.segment,
                        a.status,
                        CAST(a.credit_vnd AS BIGINT) AS credit_vnd,
                        CAST(COALESCE(o.confirmed_order_count, 0) AS INTEGER) AS confirmed_order_count,
                        CAST(COALESCE(o.confirmed_total_vnd, 0) AS BIGINT) AS confirmed_total_vnd,
                        CAST(COALESCE(r.open_credit_requests, 0) AS INTEGER) AS open_credit_requests
                    FROM accounts a
                    LEFT JOIN order_agg o ON a.id = o.account_id
                    LEFT JOIN req_agg r ON a.id = r.account_id
                    ORDER BY a.id
                    """
                ).arrow()
                if isinstance(account_facts_tbl, pa.RecordBatchReader):
                    account_facts_tbl = account_facts_tbl.read_all()

                con.register("account_facts", account_facts_tbl)
                region_summary_tbl = con.execute(
                    """
                    SELECT
                        region,
                        CAST(COUNT(*) AS INTEGER) AS account_count,
                        CAST(COALESCE(SUM(credit_vnd), 0) AS BIGINT) AS total_credit_vnd,
                        CAST(COALESCE(SUM(confirmed_order_count), 0) AS INTEGER) AS confirmed_order_count,
                        CAST(COALESCE(SUM(confirmed_total_vnd), 0) AS BIGINT) AS confirmed_total_vnd,
                        CAST(COALESCE(SUM(open_credit_requests), 0) AS INTEGER) AS open_credit_requests
                    FROM account_facts
                    GROUP BY region
                    ORDER BY region
                    """
                ).arrow()
                if isinstance(region_summary_tbl, pa.RecordBatchReader):
                    region_summary_tbl = region_summary_tbl.read_all()
            finally:
                con.close()

            facts_ver = write_delta_arrow("gold/account_facts", account_facts_tbl, mode="overwrite")
            region_ver = write_delta_arrow("gold/region_summary", region_summary_tbl, mode="overwrite")

            PIPELINE_STEPS_TOTAL.labels(step="gold", outcome="ok").inc()
            PIPELINE_STEP_DURATION_SECONDS.labels(step="gold").observe(time.monotonic() - t0)
            emit_lineage(
                event_type="COMPLETE",
                step="gold",
                run_uuid=run_uuid,
                airflow_run_id=airflow_run_id,
                inputs=inputs,
                outputs=[
                    {"name": "gold/account_facts", "rowCount": account_facts_tbl.num_rows, "version": facts_ver},
                    {"name": "gold/region_summary", "rowCount": region_summary_tbl.num_rows, "version": region_ver},
                ],
            )
            return {
                "changed": True,
                "gold_version": facts_ver,
                "region_summary_version": region_ver,
                "account_facts_rows": account_facts_tbl.num_rows,
                "region_summary_rows": region_summary_tbl.num_rows,
            }
        except Exception as exc:
            PIPELINE_STEPS_TOTAL.labels(step="gold", outcome="error").inc()
            PIPELINE_STEP_DURATION_SECONDS.labels(step="gold").observe(time.monotonic() - t0)
            emit_lineage(
                event_type="FAIL",
                step="gold",
                run_uuid=run_uuid,
                airflow_run_id=airflow_run_id,
                inputs=inputs,
                error_message=str(exc),
            )
            raise


def _compute_cdc_delay_seconds() -> float:
    bronze_tbl = read_delta_arrow("bronze/cdc")
    if bronze_tbl is None or bronze_tbl.num_rows == 0:
        return 0.0
    con = duckdb.connect(":memory:")
    try:
        con.register("bronze_cdc", bronze_tbl)
        max_source_ms = con.execute("SELECT MAX(source_ms) FROM bronze_cdc").fetchone()[0]
        if max_source_ms is None:
            return 0.0
        now_ms = int(time.time() * 1000)
        return round(max(0.0, (now_ms - int(max_source_ms)) / 1000.0), 3)
    finally:
        con.close()


def step_publish(airflow_run_id: str) -> dict[str, Any]:
    t0 = time.monotonic()
    run_uuid = make_run_uuid(airflow_run_id, "publish")
    inputs = ["gold/account_facts", "gold/region_summary"]
    emit_lineage(
        event_type="START",
        step="publish",
        run_uuid=run_uuid,
        airflow_run_id=airflow_run_id,
        inputs=inputs,
    )

    with _cdc_lock:
        try:
            facts_dt = open_delta("gold/account_facts")
            region_dt = open_delta("gold/region_summary")
            if facts_dt is None or region_dt is None:
                raise RuntimeError("Gold tables missing; run gold step first.")

            gold_version = int(facts_dt.version())
            region_version = int(region_dt.version())
            facts_rows = facts_dt.to_pyarrow_table().to_pylist()
            now_dt = datetime.now(timezone.utc)
            now_ts = now_dt.timestamp()
            now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            cdc_delay = _compute_cdc_delay_seconds()

            conn = psycopg2.connect(
                host=settings.pg_host,
                port=settings.pg_port,
                dbname=settings.pg_db,
                user=settings.pg_ingest_user,
                password=settings.ingest_db_password,
            )
            try:
                with conn:
                    with conn.cursor() as cur:
                        active_ids = [r["account_id"] for r in facts_rows]
                        if active_ids:
                            cur.execute(
                                "DELETE FROM serving.account_features WHERE NOT (account_id = ANY(%s));",
                                (active_ids,),
                            )
                            execute_values(
                                cur,
                                """
                                INSERT INTO serving.account_features (
                                    account_id, display_name, region, segment, status,
                                    credit_vnd, confirmed_order_count, confirmed_total_vnd,
                                    open_credit_requests, gold_version, published_at
                                ) VALUES %s
                                ON CONFLICT (account_id) DO UPDATE SET
                                    display_name = EXCLUDED.display_name,
                                    region = EXCLUDED.region,
                                    segment = EXCLUDED.segment,
                                    status = EXCLUDED.status,
                                    credit_vnd = EXCLUDED.credit_vnd,
                                    confirmed_order_count = EXCLUDED.confirmed_order_count,
                                    confirmed_total_vnd = EXCLUDED.confirmed_total_vnd,
                                    open_credit_requests = EXCLUDED.open_credit_requests,
                                    gold_version = EXCLUDED.gold_version,
                                    published_at = EXCLUDED.published_at
                                """,
                                [
                                    (
                                        r["account_id"],
                                        r["display_name"],
                                        r["region"],
                                        r["segment"],
                                        r["status"],
                                        int(r["credit_vnd"]),
                                        int(r["confirmed_order_count"]),
                                        int(r["confirmed_total_vnd"]),
                                        int(r["open_credit_requests"]),
                                        gold_version,
                                        now_dt,
                                    )
                                    for r in facts_rows
                                ],
                            )
                        else:
                            cur.execute("DELETE FROM serving.account_features;")
            finally:
                conn.close()

            manifest = {
                "gold_version": gold_version,
                "region_summary_version": region_version,
                "published_at": now_iso,
                "published_ts": now_ts,
                "cdc_delay_seconds": cdc_delay,
                "row_count": len(facts_rows),
                "airflow_run_id": airflow_run_id,
                "confirmed_total_definition": "SUM(amount_vnd) WHERE status IN ('confirmed', 'paid')",
            }
            put_json(MANIFEST_KEY, manifest)

            PIPELINE_GOLD_VERSION.set(gold_version)
            PIPELINE_PUBLISHED_SECONDS.set(now_ts)
            PIPELINE_CDC_DELAY_SECONDS.set(cdc_delay)
            PIPELINE_STEPS_TOTAL.labels(step="publish", outcome="ok").inc()
            PIPELINE_STEP_DURATION_SECONDS.labels(step="publish").observe(time.monotonic() - t0)

            emit_lineage(
                event_type="COMPLETE",
                step="publish",
                run_uuid=run_uuid,
                airflow_run_id=airflow_run_id,
                inputs=inputs,
                outputs=[
                    {"name": "serving.account_features", "rowCount": len(facts_rows), "version": gold_version},
                    {"name": MANIFEST_KEY, "rowCount": 1, "version": gold_version},
                ],
            )
            return {"changed": True, "published": True, **manifest}
        except Exception as exc:
            PIPELINE_STEPS_TOTAL.labels(step="publish", outcome="error").inc()
            PIPELINE_STEP_DURATION_SECONDS.labels(step="publish").observe(time.monotonic() - t0)
            emit_lineage(
                event_type="FAIL",
                step="publish",
                run_uuid=run_uuid,
                airflow_run_id=airflow_run_id,
                inputs=inputs,
                error_message=str(exc),
            )
            raise


def get_publication_manifest() -> dict[str, Any] | None:
    return get_json(MANIFEST_KEY)


def hydrate_metrics_from_manifest() -> None:
    manifest = get_publication_manifest()
    if not isinstance(manifest, dict):
        return
    if manifest.get("gold_version") is not None:
        PIPELINE_GOLD_VERSION.set(float(manifest["gold_version"]))
    if manifest.get("published_ts") is not None:
        PIPELINE_PUBLISHED_SECONDS.set(float(manifest["published_ts"]))
    if manifest.get("cdc_delay_seconds") is not None:
        PIPELINE_CDC_DELAY_SECONDS.set(float(manifest["cdc_delay_seconds"]))


def get_published_account_fact(account_id: str) -> dict[str, Any] | None:
    manifest = get_publication_manifest()
    if manifest is None:
        return None
    gold_ver = int(manifest["gold_version"])
    tbl = read_delta_arrow("gold/account_facts", version=gold_ver)
    if tbl is None:
        return None
    con = duckdb.connect(":memory:")
    try:
        con.register("account_facts", tbl)
        cur = con.execute("SELECT * FROM account_facts WHERE account_id = ?", [account_id])
        row = cur.fetchone()
        if row is None:
            return None
        cols = [d[0] for d in cur.description]
        rec = dict(zip(cols, row))
        rec["gold_version"] = gold_ver
        rec["published_at"] = manifest.get("published_at")
        return rec
    finally:
        con.close()


def get_published_region_summary() -> dict[str, Any] | None:
    manifest = get_publication_manifest()
    if manifest is None:
        return None
    gold_ver = int(manifest["gold_version"])
    reg_ver = int(manifest.get("region_summary_version", gold_ver))
    tbl = read_delta_arrow("gold/region_summary", version=reg_ver)
    if tbl is None:
        return None
    return {
        "gold_version": gold_ver,
        "published_at": manifest.get("published_at"),
        "regions": tbl.to_pylist(),
    }


def get_delta_tables_status() -> dict[str, Any]:
    names = [
        "bronze/cdc",
        "silver/accounts",
        "silver/orders",
        "silver/credit_requests",
        "gold/account_facts",
        "gold/region_summary",
        "bronze/documents",
        "silver/documents",
    ]
    out: dict[str, Any] = {}
    for name in names:
        dt = open_delta(name)
        if dt is None:
            out[name] = {"exists": False, "version": None, "rows": 0}
        else:
            out[name] = {
                "exists": True,
                "version": int(dt.version()),
                "rows": int(dt.to_pyarrow_table().num_rows),
            }
    return out
