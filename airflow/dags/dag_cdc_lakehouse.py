"""Airflow DAG 1: CDC -> Bronze -> Silver -> Contract -> Gold -> Publish (every 1 minute)."""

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


def _call_pipeline_step(step: str, run_id: str, timeout: int = 120) -> dict[str, Any]:
    url = f"{PIPELINE_URL}/steps/{step}"
    headers = {
        "Authorization": f"Bearer {PIPELINE_TOKEN}",
        "Content-Type": "application/json",
    }
    resp = requests.post(url, json={"airflow_run_id": run_id}, headers=headers, timeout=timeout)
    log.info("Pipeline step %s -> HTTP %s: %s", step, resp.status_code, resp.text[:1000])
    if resp.status_code == 422:
        # Never retry on data contract violation (HTTP 422)
        raise AirflowFailException(f"Data contract failed at step '{step}' (HTTP 422): {resp.text}")
    resp.raise_for_status()
    return resp.json()


def task_cdc_to_bronze(**context) -> bool:
    result = _call_pipeline_step("bronze", context["run_id"])
    changed = bool(result.get("changed", False))
    log.info("cdc_to_bronze changed=%s rows=%s", changed, result.get("rows"))
    return changed


def task_bronze_to_silver(**context) -> dict[str, Any]:
    return _call_pipeline_step("silver", context["run_id"])


def task_contract_check(**context) -> dict[str, Any]:
    return _call_pipeline_step("contract", context["run_id"])


def task_silver_to_gold(**context) -> dict[str, Any]:
    return _call_pipeline_step("gold", context["run_id"])


def task_publish(**context) -> dict[str, Any]:
    return _call_pipeline_step("publish", context["run_id"])


default_args = {
    "owner": "data-team",
    "depends_on_past": False,
    "retries": 2,
    "retry_delay": timedelta(seconds=15),
}

with DAG(
    dag_id="cdc_lakehouse_pipeline",
    description="CDC Kafka -> Bronze -> Silver -> Contract -> Gold -> Publish (1m)",
    default_args=default_args,
    start_date=datetime(2026, 1, 1),
    schedule="* * * * *",
    catchup=False,
    max_active_runs=1,
    is_paused_upon_creation=False,
    tags=["vin-day28", "cdc", "lakehouse"],
) as dag:
    cdc_to_bronze = ShortCircuitOperator(
        task_id="cdc_to_bronze",
        python_callable=task_cdc_to_bronze,
        ignore_downstream_trigger_rules=False,
    )

    bronze_to_silver = PythonOperator(
        task_id="bronze_to_silver",
        python_callable=task_bronze_to_silver,
    )

    contract_check = PythonOperator(
        task_id="contract_check",
        python_callable=task_contract_check,
        retries=0,  # Explicit: never retry 422 contract failures
    )

    silver_to_gold = PythonOperator(
        task_id="silver_to_gold",
        python_callable=task_silver_to_gold,
    )

    publish = PythonOperator(
        task_id="publish",
        python_callable=task_publish,
    )

    cdc_to_bronze >> bronze_to_silver >> contract_check >> silver_to_gold >> publish
