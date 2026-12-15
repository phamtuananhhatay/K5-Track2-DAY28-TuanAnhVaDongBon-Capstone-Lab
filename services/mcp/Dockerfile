FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY pyproject.toml ./
COPY shared ./shared
COPY mcp_data ./mcp_data
COPY mcp_knowledge ./mcp_knowledge
COPY mcp_actions ./mcp_actions

RUN pip install --no-cache-dir . && \
    useradd --uid 10001 --create-home --shell /usr/sbin/nologin mcpuser && \
    chown -R mcpuser:mcpuser /app

USER mcpuser

ENV MCP_MODULE=mcp_data.app \
    MCP_PORT=8000

EXPOSE 8000

CMD ["sh", "-c", "exec uvicorn ${MCP_MODULE}:app --host 0.0.0.0 --port ${MCP_PORT}"]
