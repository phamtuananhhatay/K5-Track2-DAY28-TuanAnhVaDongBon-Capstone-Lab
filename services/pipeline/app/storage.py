"""S3 / MinIO and Delta Lake helpers."""

from __future__ import annotations

import json
from typing import Any

import boto3
import pyarrow as pa
from botocore.exceptions import ClientError
from deltalake import DeltaTable, write_deltalake
from deltalake.exceptions import TableNotFoundError

from app.config import settings


def delta_storage_options() -> dict[str, str]:
    return {
        "AWS_ENDPOINT_URL": settings.minio_endpoint,
        "AWS_ACCESS_KEY_ID": settings.minio_access_key,
        "AWS_SECRET_ACCESS_KEY": settings.minio_secret_key,
        "AWS_REGION": "us-east-1",
        "AWS_ALLOW_HTTP": "true",
        "AWS_S3_ALLOW_UNSAFE_RENAME": "true",
    }


def table_uri(rel_path: str) -> str:
    clean = rel_path.lstrip("/")
    return f"s3://{settings.lake_bucket}/{clean}"


def get_s3_client():
    return boto3.client(
        "s3",
        endpoint_url=settings.minio_endpoint,
        aws_access_key_id=settings.minio_access_key,
        aws_secret_access_key=settings.minio_secret_key,
        region_name="us-east-1",
    )


def put_json(key: str, payload: Any) -> str:
    clean_key = key.lstrip("/")
    body = (json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n").encode("utf-8")
    get_s3_client().put_object(
        Bucket=settings.lake_bucket,
        Key=clean_key,
        Body=body,
        ContentType="application/json; charset=utf-8",
    )
    return f"s3://{settings.lake_bucket}/{clean_key}"


def get_json(key: str) -> Any | None:
    clean_key = key.lstrip("/")
    try:
        resp = get_s3_client().get_object(Bucket=settings.lake_bucket, Key=clean_key)
        return json.loads(resp["Body"].read().decode("utf-8"))
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code in ("NoSuchKey", "404", "NotFound"):
            return None
        raise


def list_keys(prefix: str) -> list[str]:
    client = get_s3_client()
    keys: list[str] = []
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=settings.lake_bucket, Prefix=prefix.lstrip("/")):
        for obj in page.get("Contents", []):
            keys.append(obj["Key"])
    return keys


def open_delta(rel_path: str, version: int | None = None) -> DeltaTable | None:
    uri = table_uri(rel_path)
    try:
        return DeltaTable(uri, version=version, storage_options=delta_storage_options())
    except TableNotFoundError:
        return None
    except Exception as exc:  # noqa: BLE001
        msg = str(exc).lower()
        if "not a delta table" in msg or "no files in log" in msg or "not found" in msg:
            return None
        raise


def read_delta_arrow(rel_path: str, version: int | None = None) -> pa.Table | None:
    dt = open_delta(rel_path, version=version)
    if dt is None:
        return None
    return dt.to_pyarrow_table()


def write_delta_arrow(
    rel_path: str,
    table: pa.Table,
    mode: str = "overwrite",
) -> int:
    uri = table_uri(rel_path)
    opts = delta_storage_options()
    kwargs: dict[str, Any] = {
        "mode": mode,
        "storage_options": opts,
    }
    if mode == "overwrite":
        kwargs["schema_mode"] = "overwrite"
    write_deltalake(uri, table, **kwargs)
    dt = DeltaTable(uri, storage_options=opts)
    return int(dt.version())
