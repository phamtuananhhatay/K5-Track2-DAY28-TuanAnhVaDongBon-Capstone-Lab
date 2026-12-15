#!/usr/bin/env python3
"""End-to-end automated verifier for Data Plane (CP1, CP2, CP3 / Rubric B - 22 pts).

Uses only Python stdlib + `docker compose exec` so it runs cleanly on Windows/macOS/Linux
without extra host packages. Exits non-zero if any assertion fails.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

COMPOSE_ARGS = [
    "docker",
    "compose",
    "-f",
    "docker-compose.data.yml",
    "--profile",
    "core",
    "--profile",
    "data",
    "--profile",
    "dev-embed",
]


def load_env() -> dict[str, str]:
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


def http_json(
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    body: Any | None = None,
    timeout: int = 30,
) -> tuple[int, Any]:
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(raw)
            except json.JSONDecodeError:
                return resp.status, raw
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            return err.code, json.loads(raw)
        except json.JSONDecodeError:
            return err.code, raw


def run_cmd(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=check, encoding="utf-8", errors="replace")


def pg_sql(sql: str, db: str = "capstone", user: str = "postgres") -> str:
    res = run_cmd(
        [*COMPOSE_ARGS, "exec", "-T", "postgres", "psql", "-U", user, "-d", db, "-tAc", sql]
    )
    return res.stdout.strip()


def trigger_and_wait_dag(
    dag_id: str,
    airflow_auth: dict[str, str],
    timeout_sec: int = 180,
) -> dict[str, Any]:
    run_id = f"verify_{dag_id}_{int(time.time() * 1000)}"
    code, resp = http_json(
        "POST",
        f"http://127.0.0.1:28102/api/v1/dags/{dag_id}/dagRuns",
        headers=airflow_auth,
        body={"dag_run_id": run_id},
    )
    assert code in (200, 201), f"Failed to trigger {dag_id}: HTTP {code} {resp}"

    deadline = time.time() + timeout_sec
    state = "queued"
    while time.time() < deadline:
        c, data = http_json(
            "GET",
            f"http://127.0.0.1:28102/api/v1/dags/{dag_id}/dagRuns/{run_id}",
            headers=airflow_auth,
        )
        assert c == 200, f"Failed polling dagRun {run_id}: HTTP {c}"
        state = data.get("state", "unknown")
        if state in ("success", "failed"):
            _, ti_data = http_json(
                "GET",
                f"http://127.0.0.1:28102/api/v1/dags/{dag_id}/dagRuns/{run_id}/taskInstances",
                headers=airflow_auth,
            )
            return {
                "dag_run_id": run_id,
                "state": state,
                "tasks": {
                    ti["task_id"]: {
                        "state": ti.get("state"),
                        "try_number": ti.get("try_number"),
                    }
                    for ti in ti_data.get("task_instances", [])
                },
            }
        time.sleep(2)
    raise TimeoutError(f"DAG {dag_id} run {run_id} did not finish within {timeout_sec}s (last state={state})")


def main() -> None:
    env = load_env()
    pipe_hdrs = {"Authorization": f"Bearer {env['PIPELINE_TOKEN']}"}
    qdrant_hdrs = {"api-key": env["QDRANT_API_KEY"]}
    basic = base64.b64encode(f"admin:{env['AIRFLOW_ADMIN_PASSWORD']}".encode()).decode()
    airflow_hdrs = {"Authorization": f"Basic {basic}"}

    log_lines: list[str] = []

    def record(msg: str) -> None:
        line = f"[{datetime.now(timezone.utc).strftime('%H:%M:%SZ')}] {msg}"
        print(line)
        log_lines.append(line)

    record("=== STARTING DATA PLANE VERIFICATION (CP1, CP2, CP3) ===")

    # ------------------------------------------------------------------
    # CP1: Postgres + pgvector + roles + MinIO + Qdrant auth
    # ------------------------------------------------------------------
    record("--- CP1: Core Data Services ---")
    wal = pg_sql("SHOW wal_level;")
    assert wal == "logical", f"Expected wal_level=logical, got {wal}"
    ext = pg_sql("SELECT extname FROM pg_extension WHERE extname='vector';")
    assert ext == "vector", "pgvector extension missing in capstone DB"
    dbs = set(pg_sql("SELECT datname FROM pg_database WHERE datistemplate = false;").splitlines())
    for req_db in ("capstone", "airflow", "litellm", "langfuse", "agent"):
        assert req_db in dbs, f"Missing DB: {req_db}"

    # Verify least privilege for agent_app: SELECT allowed, UPDATE denied
    cnt_as_app = pg_sql("SELECT COUNT(*) FROM crm.accounts;", user="agent_app")
    assert int(cnt_as_app) >= 200, f"agent_app read failed: {cnt_as_app}"
    upd_res = run_cmd(
        [*COMPOSE_ARGS, "exec", "-T", "postgres", "psql", "-U", "agent_app", "-d", "capstone", "-c",
         "UPDATE crm.accounts SET credit_vnd = credit_vnd WHERE id = 'C-1001';"],
        check=False,
    )
    assert upd_res.returncode != 0, "SECURITY ERROR: agent_app should NOT be allowed to UPDATE crm.accounts!"

    # Verify Qdrant rejects unauthenticated and accepts authenticated
    q_unauth_code, _ = http_json("GET", "http://127.0.0.1:28107/collections")
    assert q_unauth_code in (401, 403), f"Expected Qdrant 401/403 without api-key, got {q_unauth_code}"
    q_auth_code, _ = http_json("GET", "http://127.0.0.1:28107/collections", headers=qdrant_hdrs)
    assert q_auth_code == 200, f"Expected Qdrant 200 with api-key, got {q_auth_code}"
    record(f"CP1 PASS: wal_level={wal}, pgvector=OK, 5 DBs=OK, agent_app least-privilege=OK, Qdrant auth={q_unauth_code}->200")

    # ------------------------------------------------------------------
    # CP2: Deterministic generator + Debezium CDC + Kafka topics
    # ------------------------------------------------------------------
    record("--- CP2: Deterministic Data & Debezium CDC ---")
    with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2:
        r1 = run_cmd([sys.executable, "data/generator.py", "--seed", "20260428", "--out-dir", d1])
        r2 = run_cmd([sys.executable, "data/generator.py", "--seed", "20260428", "--out-dir", d2])
        s1 = json.loads(r1.stdout)
        s2 = json.loads(r2.stdout)
        assert s1["combined_sha256"] == s2["combined_sha256"], "Generator is NOT deterministic!"
        assert s1["counts"]["accounts"] >= 200
        assert s1["counts"]["orders"] >= 2000
        assert s1["counts"]["credit_requests"] >= 300
        assert s1["counts"]["documents"] >= 40
        docs_list = json.loads((Path(d1) / "documents.json").read_text(encoding="utf-8"))
        assert any(d["id"] == "DOC-VENDOR-07" for d in docs_list), "Missing DOC-VENDOR-07"
        assert any(d["min_role"] == "analyst" for d in docs_list), "Missing min_role=analyst doc"
    record(f"CP2.1 PASS: Deterministic generator sha256={s1['combined_sha256'][:16]}... counts={s1['counts']}")

    c_code, c_status = http_json("GET", "http://127.0.0.1:28115/connectors/vin-day28-pg/status")
    assert c_code == 200 and c_status["connector"]["state"] == "RUNNING"
    assert c_status["tasks"][0]["state"] == "RUNNING"
    topics_out = run_cmd(
        [*COMPOSE_ARGS, "exec", "-T", "kafka", "/opt/kafka/bin/kafka-topics.sh",
         "--bootstrap-server", "localhost:9092", "--list"]
    ).stdout.splitlines()
    for t in ("vin.crm.accounts", "vin.erp.orders", "vin.erp.credit_requests"):
        assert t in topics_out, f"Missing Kafka topic {t} (found: {topics_out})"
    record("CP2.2 PASS: Debezium vin-day28-pg RUNNING and 3 vin.* topics present")

    # ------------------------------------------------------------------
    # CP3: Lakehouse, Airflow, Contract 422 + Quarantine, Delete, Replay, Qdrant
    # ------------------------------------------------------------------
    record("--- CP3: Lakehouse + Airflow + Contract + Lineage + Qdrant ---")

    # Ensure initial CDC & Docs DAGs run cleanly
    # Wait a moment for any scheduled run to finish, then trigger if no publication yet
    pub_code, pub = http_json("GET", "http://127.0.0.1:28116/publication", headers=pipe_hdrs)
    if pub_code != 200:
        res_init = trigger_and_wait_dag("cdc_lakehouse_pipeline", airflow_hdrs)
        assert res_init["state"] == "success", f"Initial CDC DAG failed: {res_init}"
        pub_code, pub = http_json("GET", "http://127.0.0.1:28116/publication", headers=pipe_hdrs)
    assert pub_code == 200, f"No publication manifest: {pub_code} {pub}"
    v_init = int(pub["gold_version"])
    record(f"CP3.0 PASS: Initial Gold published version={v_init}, rows={pub['row_count']}")

    # Run documents pipeline DAG
    docs_res = trigger_and_wait_dag("documents_qdrant_pipeline", airflow_hdrs)
    assert docs_res["state"] == "success", f"Documents DAG failed: {docs_res}"
    record(f"CP3.0b PASS: documents_qdrant_pipeline state=success tasks={docs_res['tasks']}")

    # Verify Pipeline /metrics contains all 4 mandatory metrics
    m_code, m_text = http_json("GET", "http://127.0.0.1:28116/metrics")
    assert m_code == 200
    for metric_name in (
        "day28_pipeline_steps_total",
        "day28_pipeline_gold_version",
        "day28_pipeline_published_seconds",
        "day28_pipeline_cdc_delay_seconds",
    ):
        assert metric_name in m_text, f"Missing required Prometheus metric: {metric_name}"
    record("CP3.0c PASS: All 4 mandatory Prometheus metrics exposed at /metrics")

    # Test 3.1: Source UPDATE -> Gold version increases & /facts + serving updated
    orig_row = pg_sql("SELECT id || '|' || segment || '|' || credit_vnd FROM crm.accounts WHERE segment='enterprise' ORDER BY id LIMIT 1;")
    test_acc_id, _, orig_credit_str = orig_row.split("|")
    orig_credit = int(orig_credit_str)
    new_credit = orig_credit - 10_000_000 if orig_credit >= 200_000_000 else orig_credit + 10_000_000

    pg_sql(f"UPDATE crm.accounts SET credit_vnd = {new_credit}, updated_at = NOW() WHERE id = '{test_acc_id}';")
    time.sleep(3)
    upd_run = trigger_and_wait_dag("cdc_lakehouse_pipeline", airflow_hdrs)
    assert upd_run["state"] == "success", f"Update CDC DAG failed: {upd_run}"
    _, pub_after_upd = http_json("GET", "http://127.0.0.1:28116/publication", headers=pipe_hdrs)
    v_after_upd = int(pub_after_upd["gold_version"])
    assert v_after_upd > v_init, f"Expected gold_version > {v_init}, got {v_after_upd}"
    f_code, fact = http_json("GET", f"http://127.0.0.1:28116/facts/{test_acc_id}", headers=pipe_hdrs)
    assert f_code == 200 and int(fact["credit_vnd"]) == new_credit and int(fact["gold_version"]) == v_after_upd
    serving_credit = int(pg_sql(f"SELECT credit_vnd FROM serving.account_features WHERE account_id='{test_acc_id}';"))
    assert serving_credit == new_credit, f"serving.account_features mismatch: {serving_credit} != {new_credit}"
    record(f"CP3.1 PASS: Live CDC update on {test_acc_id} ({orig_credit} -> {new_credit}) bumped gold_version {v_init} -> {v_after_upd}")

    # Restore test_acc_id
    pg_sql(f"UPDATE crm.accounts SET credit_vnd = {orig_credit}, updated_at = NOW() WHERE id = '{test_acc_id}';")
    time.sleep(2)
    restore_run = trigger_and_wait_dag("cdc_lakehouse_pipeline", airflow_hdrs)
    assert restore_run["state"] == "success"

    # Test 3.2: Contract violation (credit > segment cap) -> 422 NO retry, Gold unchanged, quarantine written, then recovery
    sme_row = pg_sql("SELECT id || '|' || credit_vnd FROM crm.accounts WHERE segment='sme' ORDER BY id LIMIT 1;")
    sme_id, sme_orig_str = sme_row.split("|")
    sme_orig = int(sme_orig_str)
    _, pub_before_bad = http_json("GET", "http://127.0.0.1:28116/publication", headers=pipe_hdrs)
    v_before_bad = int(pub_before_bad["gold_version"])

    pg_sql(f"UPDATE crm.accounts SET credit_vnd = 999000000, updated_at = NOW() WHERE id = '{sme_id}';")
    time.sleep(3)
    bad_run = trigger_and_wait_dag("cdc_lakehouse_pipeline", airflow_hdrs)
    assert bad_run["state"] == "failed", f"Expected DAG failed on contract violation, got {bad_run}"
    assert bad_run["tasks"]["contract_check"]["state"] == "failed", f"contract_check not failed: {bad_run['tasks']}"
    assert bad_run["tasks"]["contract_check"]["try_number"] == 1, f"contract_check MUST NOT retry on 422: {bad_run['tasks']}"
    assert bad_run["tasks"]["silver_to_gold"]["state"] == "upstream_failed", f"silver_to_gold not upstream_failed: {bad_run['tasks']}"
    assert bad_run["tasks"]["publish"]["state"] == "upstream_failed", f"publish not upstream_failed: {bad_run['tasks']}"

    _, pub_during_bad = http_json("GET", "http://127.0.0.1:28116/publication", headers=pipe_hdrs)
    assert int(pub_during_bad["gold_version"]) == v_before_bad, "Gold version MUST NOT change on contract fail!"
    _, fact_during_bad = http_json("GET", f"http://127.0.0.1:28116/facts/{sme_id}", headers=pipe_hdrs)
    assert int(fact_during_bad["credit_vnd"]) == sme_orig, "Published fact MUST stay at original credit_vnd!"

    # Verify quarantine object exists in MinIO
    q_list = run_cmd(
        [*COMPOSE_ARGS, "exec", "-T", "pipeline", "python", "-c",
         "from app.storage import list_keys; print(len(list_keys('quarantine/contracts/')), len(list_keys('contracts/')))"]
    ).stdout.strip().split()
    assert int(q_list[0]) >= 1 and int(q_list[1]) >= 1, f"Missing quarantine/contracts files: {q_list}"

    # Fix source -> DAG recovers and publishes new version
    pg_sql(f"UPDATE crm.accounts SET credit_vnd = {sme_orig}, updated_at = NOW() WHERE id = '{sme_id}';")
    time.sleep(3)
    rec_run = trigger_and_wait_dag("cdc_lakehouse_pipeline", airflow_hdrs)
    assert rec_run["state"] == "success", f"Recovery DAG failed: {rec_run}"
    _, pub_after_rec = http_json("GET", "http://127.0.0.1:28116/publication", headers=pipe_hdrs)
    assert int(pub_after_rec["gold_version"]) > v_before_bad
    record(
        f"CP3.2 PASS: Contract fail on {sme_id} (999M > 400M) -> 422 no-retry (try=1), "
        f"silver_to_gold=upstream_failed, Gold held at v{v_before_bad}, quarantine={q_list[0]}, "
        f"recovered to v{pub_after_rec['gold_version']}"
    )

    # Test 3.3: Delete propagation (insert temp account -> verify in Gold -> delete -> disappears from Gold & serving)
    pg_sql(
        "INSERT INTO crm.accounts (id, display_name, region, segment, status, credit_vnd, updated_at) "
        "VALUES ('C-9999', 'Công ty Test Delete', 'Hà Nội', 'sme', 'active', 100000000, NOW()) "
        "ON CONFLICT (id) DO UPDATE SET credit_vnd = 100000000, updated_at = NOW();"
    )
    time.sleep(3)
    ins_run = trigger_and_wait_dag("cdc_lakehouse_pipeline", airflow_hdrs)
    assert ins_run["state"] == "success"
    c_ins, _ = http_json("GET", "http://127.0.0.1:28116/facts/C-9999", headers=pipe_hdrs)
    assert c_ins == 200, f"Expected C-9999 in Gold after insert, got {c_ins}"

    pg_sql("DELETE FROM crm.accounts WHERE id = 'C-9999';")
    time.sleep(3)
    del_run = trigger_and_wait_dag("cdc_lakehouse_pipeline", airflow_hdrs)
    assert del_run["state"] == "success"
    c_del, _ = http_json("GET", "http://127.0.0.1:28116/facts/C-9999", headers=pipe_hdrs)
    assert c_del == 404, f"Expected C-9999 404 after delete, got {c_del}"
    srv_del = int(pg_sql("SELECT COUNT(*) FROM serving.account_features WHERE account_id='C-9999';"))
    assert srv_del == 0, f"Expected C-9999 gone from serving.account_features, got {srv_del}"
    record("CP3.3 PASS: Delete propagation verified (C-9999 appeared -> deleted -> 404 in Gold & 0 in serving)")

    # Test 3.4: Replay idempotency (calling bronze twice does not duplicate rows or change Gold)
    _, tables_before = http_json("GET", "http://127.0.0.1:28116/tables", headers=pipe_hdrs)
    bronze_rows_before = int(tables_before["bronze/cdc"]["rows"])
    _, pub_before_replay = http_json("GET", "http://127.0.0.1:28116/publication", headers=pipe_hdrs)

    c_b1, b1 = http_json("POST", "http://127.0.0.1:28116/steps/bronze", headers=pipe_hdrs, body={"airflow_run_id": "replay-1"})
    c_b2, b2 = http_json("POST", "http://127.0.0.1:28116/steps/bronze", headers=pipe_hdrs, body={"airflow_run_id": "replay-2"})
    assert c_b1 == 200 and c_b2 == 200
    assert b1["changed"] is False and b2["changed"] is False
    _, tables_after = http_json("GET", "http://127.0.0.1:28116/tables", headers=pipe_hdrs)
    _, pub_after_replay = http_json("GET", "http://127.0.0.1:28116/publication", headers=pipe_hdrs)
    assert int(tables_after["bronze/cdc"]["rows"]) == bronze_rows_before
    assert int(pub_after_replay["gold_version"]) == int(pub_before_replay["gold_version"])
    record(f"CP3.4 PASS: Replay idempotent (bronze rows stayed at {bronze_rows_before}, gold_version stayed at {pub_after_replay['gold_version']})")

    # Test 3.5: OpenLineage events present (START, COMPLETE, FAIL with rowCount)
    l_code, l_data = http_json("GET", "http://127.0.0.1:28116/lineage/events?limit=50", headers=pipe_hdrs)
    assert l_code == 200 and l_data["count"] >= 6
    event_types = {ev["eventType"] for ev in l_data["events"]}
    assert {"START", "COMPLETE", "FAIL"}.issubset(event_types), f"Missing OpenLineage types: {event_types}"
    record(f"CP3.5 PASS: OpenLineage verified ({l_data['count']} recent events, types={sorted(event_types)})")

    # Test 3.6: Qdrant Semantic Search + RBAC min_role filter
    def embed_query(q: str) -> list[float]:
        out = run_cmd(
            [*COMPOSE_ARGS, "exec", "-T", "pipeline", "python", "-c",
             f"import httpx, json, os; r = httpx.post(os.environ['EMBED_API_URL'], json={{'model':'embed','input':[{q!r}]}}, timeout=60); r.raise_for_status(); print(json.dumps(r.json()['data'][0]['embedding']))"]
        ).stdout.strip()
        vec = json.loads(out)
        assert len(vec) == 384, f"Expected 384-dim embedding, got {len(vec)}"
        return vec

    q1_vec = embed_query("Ai được phê duyệt hạn mức tín dụng?")
    s1_code, s1_res = http_json(
        "POST",
        "http://127.0.0.1:28107/collections/docs/points/search",
        headers=qdrant_hdrs,
        body={
            "vector": q1_vec,
            "limit": 5,
            "with_payload": True,
            "filter": {"must": [{"key": "min_role", "match": {"any": ["viewer"]}}]},
        },
    )
    assert s1_code == 200
    hits_viewer = s1_res["result"]
    hit_ids_viewer = [h["payload"]["doc_id"] for h in hits_viewer]
    assert any(d.startswith("DOC-CREDIT-") for d in hit_ids_viewer[:3]), f"Expected credit doc in top-3, got {hit_ids_viewer}"
    assert all(h["payload"]["min_role"] == "viewer" for h in hits_viewer), "RBAC leak in viewer search!"

    # Test RBAC filter specifically against DOC-CREDIT-04 (min_role=analyst)
    q2_vec = embed_query("Hướng dẫn thẩm định rủi ro tín dụng nội bộ trên 1 tỷ đồng tỷ lệ sử dụng 65%")
    _, s2_viewer = http_json(
        "POST",
        "http://127.0.0.1:28107/collections/docs/points/search",
        headers=qdrant_hdrs,
        body={
            "vector": q2_vec,
            "limit": 10,
            "with_payload": True,
            "filter": {"must": [{"key": "min_role", "match": {"any": ["viewer"]}}]},
        },
    )
    _, s2_analyst = http_json(
        "POST",
        "http://127.0.0.1:28107/collections/docs/points/search",
        headers=qdrant_hdrs,
        body={
            "vector": q2_vec,
            "limit": 10,
            "with_payload": True,
            "filter": {"must": [{"key": "min_role", "match": {"any": ["viewer", "analyst"]}}]},
        },
    )
    v_ids = [h["payload"]["doc_id"] for h in s2_viewer["result"]]
    a_ids = [h["payload"]["doc_id"] for h in s2_analyst["result"]]
    assert "DOC-CREDIT-04" not in v_ids, f"RBAC LEAK: viewer saw DOC-CREDIT-04! ({v_ids})"
    assert "DOC-CREDIT-04" in a_ids, f"Analyst did not find DOC-CREDIT-04! ({a_ids})"
    record(f"CP3.6 PASS: Qdrant semantic search top-3={hit_ids_viewer[:3]}, RBAC filter blocked DOC-CREDIT-04 for viewer & allowed for analyst")

    record("=== ALL DATA PLANE VERIFICATIONS PASSED (CP1 + CP2 + CP3) ===")

    # Save evidence log
    ev_dir = Path("evidence")
    ev_dir.mkdir(exist_ok=True)
    ev_path = ev_dir / "cp1-cp3-data-plane.txt"
    ev_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")
    print(f"\nSaved evidence to {ev_path}")


if __name__ == "__main__":
    main()
