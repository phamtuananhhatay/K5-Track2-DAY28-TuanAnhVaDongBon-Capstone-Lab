"""Airflow DAG 2: Documents JSON -> Bronze -> Silver -> Contract -> Embed -> Qdrant (every 10 minutes)."""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta
from typing import Any

import requests
from airflow import DAG
from airflow.exceptions import AirflowFailException
from airflow.operators.python import PythonOperator, ShortCircuitOperator

log = logging.getLogger(__name__)

PIPELINE_URL = os.environ.get("PIPELINE_URL", "http://pipeline:28116").rstrip("/")
PIPELINE_TOKEN = os.environ.get("PIPELINE_TOKEN", "")


def _call_pipeline_step(step: str, run_id: str, timeout: int = 180) -> dict[str, Any]:
    url = f"{PIPELINE_URL}/steps/{step}"
    headers = {
        "Authorization": f"Bearer {PIPELINE_TOKEN}",
        "Content-Type": "application/json",
    }
    resp = requests.post(url, json={"airflow_run_id": run_id}, headers=headers, timeout=timeout)
    log.info("Pipeline step %s -> HTTP %s: %s", step, resp.status_code, resp.text[:1000])
    if resp.status_code == 422:
        raise AirflowFailException(f"Document contract failed at step '{step}' (HTTP 422): {resp.text}")
    resp.raise_for_status()
    return resp.json()


def task_docs_bronze(**context) -> bool:
    result = _call_pipeline_step("docs_bronze", context["run_id"])
    changed = bool(result.get("changed", False))
    log.info("docs_bronze changed=%s rows=%s", changed, result.get("rows"))
    return changed


def task_docs_silver(**context) -> dict[str, Any]:
    return _call_pipeline_step("docs_silver", context["run_id"])


def task_docs_contract(**context) -> dict[str, Any]:
    return _call_pipeline_step("docs_contract", context["run_id"])


def task_docs_embed(**context) -> dict[str, Any]:
    return _call_pipeline_step("docs_embed", context["run_id"], timeout=300)


default_args = {
    "owner": "data-team",
    "depends_on_past": False,
    "retries": 2,
    "retry_delay": timedelta(seconds=15),
}

with DAG(
    dag_id="documents_qdrant_pipeline",
    description="Policy Documents JSON -> Bronze -> Silver -> Contract -> Embed -> Qdrant (10m)",
    default_args=default_args,
    start_date=datetime(2026, 1, 1),
    schedule="*/10 * * * *",
    catchup=False,
    max_active_runs=1,
    is_paused_upon_creation=False,
    tags=["vin-day28", "documents", "qdrant"],
) as dag:
    docs_bronze = ShortCircuitOperator(
        task_id="docs_bronze",
        python_callable=task_docs_bronze,
        ignore_downstream_trigger_rules=False,
    )

    docs_silver = PythonOperator(
        task_id="docs_silver",
        python_callable=task_docs_silver,
    )

    docs_contract = PythonOperator(
        task_id="docs_contract",
        python_callable=task_docs_contract,
        retries=0,
    )

    docs_embed = PythonOperator(
        task_id="docs_embed",
        python_callable=task_docs_embed,
    )

    docs_bronze >> docs_silver >> docs_contract >> docs_embed
