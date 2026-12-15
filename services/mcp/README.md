# Dịch vụ MCP (Day 28 Capstone)

Thư mục `services/mcp/` triển khai đầy đủ 3 MCP server theo giao thức **Streamable HTTP** (`/mcp`), xác thực JWT 2 lớp (`HS256`, `iss="vin-day28"`), phân quyền RBAC trên từng tool, Prometheus metrics (`/metrics`) và `/health`.

## Thành phần

- `mcp_data` (host `127.0.0.1:28112`): `describe_dataset`, `read_crm`, `read_erp`, `query_gold`, `get_lineage`
- `mcp_knowledge` (host `127.0.0.1:28113`): `search_documents` (lọc `min_role` ngay trong Qdrant query), `get_document`
- `mcp_actions` (host `127.0.0.1:28114`): `create_credit_request` (idempotent theo `idempotency_key`, sinh mã `R-<số>` xác định)
- `shared/`: `auth.py` (JWT + ma trận RBAC), `config.py`, `db.py`, `metrics.py`, `server.py`

## Chạy test tự động (không cần dịch vụ ngoài)

```bash
cd services/mcp
uv venv --python 3.13 .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest -v tests
```

## Chạy độc lập bằng Docker Compose

```bash
cd services/mcp
JWT_SECRET="$(openssl rand -hex 24)" docker compose -f docker-compose.mcp.yml up --build
```

Kiểm tra nhanh:
- `curl http://127.0.0.1:28112/health`
- `curl http://127.0.0.1:28113/health`
- `curl http://127.0.0.1:28114/health`
- `curl http://127.0.0.1:28112/metrics`

## Ghép vào hệ thống chung của nhóm

1. Trong `docker-compose.yml` tổng:
   - Dùng cùng `Dockerfile` ở `services/mcp` cho 3 service `mcp-data`, `mcp-knowledge`, `mcp-actions` với `MCP_MODULE` tương ứng (`mcp_data.app`, `mcp_knowledge.app`, `mcp_actions.app`).
   - Trỏ `DATABASE_URL` về Postgres dùng role `agent_app`, `PIPELINE_URL` + `PIPELINE_TOKEN` về `pipeline`, `QDRANT_URL` + `QDRANT_API_KEY` về `qdrant`, `LITELLM_URL` + `LITELLM_API_KEY` về `litellm`.
   - Gắn `mem_limit: 384m` và bind cổng `127.0.0.1:28112-28114:8000`.
2. Trong cấu hình LiteLLM: thêm block trong `litellm_mcp_snippet.yaml` để mở endpoint `/mcp` hợp nhất và chuyển tiếp JWT qua header `x-mcp-<server>-authorization`.
3. Trong `prometheus.yml`: thêm scrape target `/metrics` cho `mcp-data:8000`, `mcp-knowledge:8000`, `mcp-actions:8000`.
