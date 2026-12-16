"""OpenLineage RunEvent emitter stored in MinIO s3://lake/lineage/YYYYMMDD/."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from app.storage import get_json, list_keys, put_json

PRODUCER = "https://vin-day28.local/pipeline/1.0"
NAMESPACE = "vin-day28"


def make_run_uuid(airflow_run_id: str, step: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{NAMESPACE}:{step}:{airflow_run_id}:{datetime.now(timezone.utc).timestamp()}"))


def emit_lineage(
    *,
    event_type: str,
    step: str,
    run_uuid: str,
    airflow_run_id: str,
    inputs: list[str] | None = None,
    outputs: list[dict[str, Any]] | None = None,
    error_message: str | None = None,
) -> str:
    now = datetime.now(timezone.utc)
    day = now.strftime("%Y%m%d")
    ts_slug = now.strftime("%Y%m%dT%H%M%S_%fZ")

    run_facets: dict[str, Any] = {
        "airflow_run": {
            "_producer": PRODUCER,
            "_schemaURL": "https://openlineage.io/spec/facets/1-0-0/RunFacet.json",
            "airflowRunId": airflow_run_id,
        }
    }
    if error_message:
        run_facets["errorMessage"] = {
            "_producer": PRODUCER,
            "_schemaURL": "https://openlineage.io/spec/facets/1-0-0/ErrorMessageRunFacet.json",
            "message": error_message,
            "programmingLanguage": "python",
        }

    formatted_inputs = [
        {"namespace": NAMESPACE, "name": name, "facets": {}}
        for name in (inputs or [])
    ]

    formatted_outputs = []
    for out in outputs or []:
        facets: dict[str, Any] = {}
        if "rowCount" in out and out["rowCount"] is not None:
            facets["outputStatistics"] = {
                "_producer": PRODUCER,
                "_schemaURL": "https://openlineage.io/spec/facets/1-0-2/OutputStatisticsOutputDatasetFacet.json",
                "rowCount": int(out["rowCount"]),
            }
        if "version" in out and out["version"] is not None:
            facets["version"] = {
                "_producer": PRODUCER,
                "_schemaURL": "https://openlineage.io/spec/facets/1-0-0/DatasetVersionDatasetFacet.json",
                "datasetVersion": str(out["version"]),
            }
        formatted_outputs.append(
            {
                "namespace": NAMESPACE,
                "name": out["name"],
                "facets": facets,
            }
        )

    event = {
        "eventType": event_type,
        "eventTime": now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "producer": PRODUCER,
        "schemaURL": "https://openlineage.io/spec/2-0-2/OpenLineage.json",
        "run": {
            "runId": run_uuid,
            "facets": run_facets,
        },
        "job": {
            "namespace": NAMESPACE,
            "name": f"pipeline.{step}",
            "facets": {},
        },
        "inputs": formatted_inputs,
        "outputs": formatted_outputs,
    }

    key = f"lineage/{day}/{ts_slug}_{step}_{event_type.lower()}_{run_uuid[:8]}.json"
    return put_json(key, event)


def fetch_recent_lineage(limit: int = 20) -> list[dict[str, Any]]:
    keys = sorted(list_keys("lineage/"), reverse=True)
    events: list[dict[str, Any]] = []
    for k in keys[: max(1, min(limit, 200))]:
        data = get_json(k)
        if data is not None:
            events.append(data)
    return events
