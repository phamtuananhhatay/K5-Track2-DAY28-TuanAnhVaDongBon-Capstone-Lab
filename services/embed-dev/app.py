"""Lightweight OpenAI-compatible 384-dim multilingual embedding server for standalone Data Plane dev/testing.

Speaks the exact OpenAI POST /v1/embeddings protocol (alias `embed`, 384 dims) using ONNX FastEmbed
(`sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`, ~400 MiB RAM on CPU).
In full team integration, pipeline simply points EMBED_API_URL to http://litellm:4000/v1/embeddings.
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Any

from fastembed import TextEmbedding
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

MODEL_NAME = os.environ.get(
    "EMBED_DEV_MODEL",
    "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
)
CACHE_DIR = os.environ.get("FASTEMBED_CACHE_PATH", "/models/fastembed")

_model: TextEmbedding | None = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _model
    _model = TextEmbedding(model_name=MODEL_NAME, cache_dir=CACHE_DIR)
    # Warm up once
    list(_model.embed(["warmup"]))
    yield


app = FastAPI(title="vin-day28-embed-dev", lifespan=lifespan)


class EmbedRequest(BaseModel):
    model: str = "embed"
    input: str | list[str]


@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "model": MODEL_NAME, "ready": _model is not None}


@app.post("/v1/embeddings")
def embeddings(req: EmbedRequest) -> dict[str, Any]:
    if _model is None:
        raise HTTPException(status_code=503, detail="Embedding model not initialized")
    texts = [req.input] if isinstance(req.input, str) else list(req.input)
    if not texts:
        return {"object": "list", "model": req.model, "data": [], "usage": {"prompt_tokens": 0, "total_tokens": 0}}
    vectors = [vec.tolist() for vec in _model.embed(texts)]
    return {
        "object": "list",
        "model": req.model,
        "data": [
            {"object": "embedding", "index": idx, "embedding": vec}
            for idx, vec in enumerate(vectors)
        ],
        "usage": {"prompt_tokens": sum(len(t.split()) for t in texts), "total_tokens": sum(len(t.split()) for t in texts)},
    }
