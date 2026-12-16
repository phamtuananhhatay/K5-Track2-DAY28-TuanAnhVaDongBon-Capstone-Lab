"""FastAPI entrypoint for the Capstone Day 28 Data Pipeline service (:28116)."""

from __future__ import annotations

import hmac
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel

from app.cdc_steps import (
    ContractViolationError,
    get_delta_tables_status,
    get_publication_manifest,
    get_published_account_fact,
    get_published_region_summary,
    hydrate_metrics_from_manifest,
    step_bronze,
    step_contract,
    step_gold,
    step_publish,
    step_silver,
)
from app.config import settings
from app.docs_steps import (
    step_docs_bronze,
    step_docs_contract,
    step_docs_embed,
    step_docs_silver,
)
from app.lineage import fetch_recent_lineage


class StepRequest(BaseModel):
    airflow_run_id: str = "manual"


def verify_pipeline_token(authorization: str | None = Header(default=None)) -> None:
    if not settings.pipeline_token:
        raise HTTPException(status_code=500, detail="PIPELINE_TOKEN not configured")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing Bearer token")
    token = authorization[len("Bearer ") :].strip()
    if not hmac.compare_digest(token, settings.pipeline_token):
        raise HTTPException(status_code=403, detail="Invalid pipeline token")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        hydrate_metrics_from_manifest()
    except Exception:  # noqa: BLE001
        pass
    yield


app = FastAPI(title="vin-day28-pipeline", version="1.0.0", lifespan=lifespan)

STEP_HANDLERS = {
    "bronze": step_bronze,
    "silver": step_silver,
    "contract": step_contract,
    "gold": step_gold,
    "publish": step_publish,
    "docs_bronze": step_docs_bronze,
    "docs_silver": step_docs_silver,
    "docs_contract": step_docs_contract,
    "docs_embed": step_docs_embed,
}


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/metrics")
def metrics() -> Response:
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/steps/{step_name}", dependencies=[Depends(verify_pipeline_token)])
def run_step(step_name: str, body: StepRequest) -> Any:
    handler = STEP_HANDLERS.get(step_name)
    if handler is None:
        raise HTTPException(status_code=404, detail=f"Unknown pipeline step: {step_name}")
    try:
        return handler(body.airflow_run_id)
    except ContractViolationError as exc:
        return JSONResponse(status_code=422, content=exc.payload)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/publication", dependencies=[Depends(verify_pipeline_token)])
def publication() -> dict[str, Any]:
    manifest = get_publication_manifest()
    if manifest is None:
        raise HTTPException(status_code=404, detail="No Gold publication yet")
    return manifest


@app.get("/facts/{account_id}", dependencies=[Depends(verify_pipeline_token)])
def account_fact(account_id: str) -> dict[str, Any]:
    fact = get_published_account_fact(account_id)
    if fact is None:
        raise HTTPException(status_code=404, detail=f"Account fact not found: {account_id}")
    return fact


@app.get("/gold/region_summary", dependencies=[Depends(verify_pipeline_token)])
def region_summary() -> dict[str, Any]:
    summary = get_published_region_summary()
    if summary is None:
        raise HTTPException(status_code=404, detail="Region summary not published yet")
    return summary


@app.get("/tables", dependencies=[Depends(verify_pipeline_token)])
def tables() -> dict[str, Any]:
    return get_delta_tables_status()


@app.get("/lineage/events", dependencies=[Depends(verify_pipeline_token)])
def lineage_events(limit: int = Query(default=20, ge=1, le=200)) -> dict[str, Any]:
    events = fetch_recent_lineage(limit=limit)
    return {"count": len(events), "events": events}
