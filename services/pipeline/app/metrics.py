"""Prometheus metrics for the pipeline service (exact names required by API-SPEC.md)."""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

PIPELINE_STEPS_TOTAL = Counter(
    "day28_pipeline_steps_total",
    "Total pipeline step executions by step and outcome",
    ["step", "outcome"],
)

PIPELINE_GOLD_VERSION = Gauge(
    "day28_pipeline_gold_version",
    "Latest published Gold account_facts Delta version",
)

PIPELINE_PUBLISHED_SECONDS = Gauge(
    "day28_pipeline_published_seconds",
    "Unix timestamp of the latest Gold publication",
)

PIPELINE_CDC_DELAY_SECONDS = Gauge(
    "day28_pipeline_cdc_delay_seconds",
    "End-to-end CDC delay in seconds from source event timestamp to publication",
)

PIPELINE_CONTRACT_FAILURES_TOTAL = Counter(
    "day28_pipeline_contract_failures_total",
    "Total data contract or envelope validation failures",
    ["dataset", "check_id"],
)

PIPELINE_STEP_DURATION_SECONDS = Histogram(
    "day28_pipeline_step_duration_seconds",
    "Duration of pipeline step execution in seconds",
    ["step"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0),
)
