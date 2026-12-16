#!/usr/bin/env python3
"""Idempotently ensure S3 buckets (lake, artifacts, langfuse) exist on MinIO/RustFS."""

from __future__ import annotations

import os
import sys
import time

import boto3
from botocore.exceptions import ClientError

BUCKETS = ["lake", "artifacts", "langfuse"]


def main() -> None:
    endpoint = os.environ.get("MINIO_ENDPOINT", "http://minio:9000")
    access_key = os.environ.get("MINIO_ROOT_USER", "minioadmin")
    secret_key = os.environ.get("MINIO_ROOT_PASSWORD", "")

    client = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name="us-east-1",
    )

    deadline = time.time() + 90
    while time.time() < deadline:
        try:
            client.list_buckets()
            break
        except Exception as exc:  # noqa: BLE001
            print(f"[minio-init] Waiting for S3 at {endpoint}: {exc}")
            time.sleep(2)
    else:
        print("[minio-init] ERROR: S3 endpoint not ready in time.", file=sys.stderr)
        sys.exit(1)

    existing = {b["Name"] for b in client.list_buckets().get("Buckets", [])}
    for bucket in BUCKETS:
        if bucket in existing:
            print(f"[minio-init] Bucket already exists: {bucket}")
            continue
        try:
            client.create_bucket(Bucket=bucket)
            print(f"[minio-init] Created bucket: {bucket}")
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in ("BucketAlreadyOwnedByYou", "BucketAlreadyExists"):
                print(f"[minio-init] Bucket already exists: {bucket}")
            else:
                raise

    print("[minio-init] Done.")


if __name__ == "__main__":
    main()
