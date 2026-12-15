"""Configuration settings for the Capstone Day 28 pipeline service."""

from __future__ import annotations

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Auth
    pipeline_token: str = ""

    # Kafka
    kafka_bootstrap_servers: str = "kafka:9092"
    kafka_poll_timeout_sec: float = 3.0
    kafka_max_batch_size: int = 20000

    # MinIO / S3 Delta Lake
    minio_endpoint: str = "http://minio:9000"
    minio_access_key: str = "minioadmin"
    minio_secret_key: str = ""
    lake_bucket: str = "lake"

    # Postgres (ingest role for serving.account_features)
    pg_host: str = "postgres"
    pg_port: int = 5432
    pg_db: str = "capstone"
    pg_ingest_user: str = "ingest"
    ingest_db_password: str = ""

    # Contracts & Docs
    contract_yaml_path: str = "/app/data/contracts/odcs.yaml"
    docs_json_path: str = "/app/data/generated/documents.json"

    # Embedding (via LiteLLM alias `embed` by default)
    embed_api_url: str = "http://litellm:4000/v1/embeddings"
    embed_api_key: str = ""
    embed_model: str = "embed"
    embed_batch_size: int = 16
    embed_expected_dim: int = 384

    # Qdrant
    qdrant_url: str = "http://qdrant:6333"
    qdrant_api_key: str = ""
    qdrant_collection: str = "docs"

    class Config:
        extra = "ignore"


settings = Settings()
