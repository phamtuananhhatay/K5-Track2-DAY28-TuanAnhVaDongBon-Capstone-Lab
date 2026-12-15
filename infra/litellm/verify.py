"""Live probes through the public gateway only. Never print responses or keys."""
import json
import os
from urllib.error import HTTPError

from gateway import SERVERS, read_env, request

EXPECTED = {"data": ["describe_dataset", "read_crm", "read_erp", "query_gold", "get_lineage"],
            "knowledge": ["search_documents", "get_document"],
            "actions": ["create_credit_request"]}


def check(condition, label):
    if not condition:
        raise ValueError("FAILED " + label)
    print("OK " + label)


def mcp(key, jwt, servers):
    headers = {"Accept": "application/json, text/event-stream", "x-litellm-api-key": "Bearer " + key}
    for server in servers:
        token = jwt or "lab-mcp-" + server
        headers[f"x-mcp-{server}-authorization"] = "Bearer " + token

    def rpc(number, method, params):
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        if number:
            payload["id"] = number
        raw, meta = request("/mcp", None, payload, headers, raw=True)
        if meta.get("mcp-session-id"):
            headers["mcp-session-id"] = meta["mcp-session-id"]
        if not number:
            return
        if "text/event-stream" in meta.get("content-type", ""):
            events = (json.loads(line[5:]) for line in raw.splitlines() if line.startswith("data:"))
            response = next((e for e in events if e.get("id") == number), {})
        else:
            response = json.loads(raw)
        if "result" not in response:
            raise ValueError("MCP failed: " + method)
        return response["result"]

    init = rpc(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                 "clientInfo": {"name": "day28-check", "version": "1"}})
    headers["mcp-protocol-version"] = init["protocolVersion"]
    rpc(None, "notifications/initialized", {})
    tools = {t["name"] for t in rpc(2, "tools/list", {})["tools"]}
    expected = {s + "-" + t for s in servers for t in EXPECTED[s]}
    check(expected <= tools, "MCP tools/list " + str(len(expected)))
    if "data" in servers:
        result = rpc(3, "tools/call", {"name": "data-describe_dataset", "arguments": {}})
        check(result.get("content") and not result.get("isError"), "MCP describe_dataset")
    else:
        check(tools == expected, "research-agent MCP scope")


def verify(folder, lab, local_only=False):
    def key(service):
        return read_env(folder / (service + ".env"))["LITELLM_API_KEY"]

    print("LAB: simulated upstreams" if lab else "LIVE: real upstreams")
    request("/health/liveliness", None, raw=True)
    try:
        request("/v1/models", "invalid-test-value")
    except HTTPError as exc:
        check(exc.code == 401, "invalid key rejected")
    else:
        raise ValueError("Invalid key accepted")
    if local_only:
        print("SKIP paid chat and tool calling (local-only)")
    else:
        chat = {"model": "llm", "max_tokens": 128, "messages": [{"role": "user", "content": "Chào tôi bằng tiếng Việt."}]}
        response = request("/v1/chat/completions", key("agent-api"), chat)
        check(response["choices"][0]["message"]["content"].strip(), "chat llm")
        chat["messages"][0]["content"] = "Gọi công cụ get_time để xem giờ hiện tại."
        chat["tools"] = [{"type": "function", "function": {"name": "get_time",
                          "description": "Get current time", "parameters": {"type": "object", "properties": {}}}}]
        chat["tool_choice"] = "required"
        response = request("/v1/chat/completions", key("research-agent"), chat)
        calls = response["choices"][0]["message"].get("tool_calls") or []
        check(calls and calls[0]["function"]["name"] == "get_time", "tool calling")
    for service in ("pipeline", "mcp-knowledge"):
        batch = {"model": "embed", "input": ["Hạn mức", "Đơn hàng"]}
        rows = request("/v1/embeddings", key(service), batch)["data"]
        check(len(rows) == 2 and all(len(row["embedding"]) == 384 for row in rows),
              service + " batch embeddings 2 x 384")
    metrics, _ = request("/metrics/", key("prometheus"), raw=True)
    check("litellm_" in metrics, "Prometheus /metrics/")
    jwt = os.environ.get("GATEWAY_ANALYST_JWT") if not lab else None
    if lab or jwt:
        mcp(key("agent-api"), jwt, SERVERS)
    else:
        print("SKIP MCP: supply GATEWAY_ANALYST_JWT from agent-api")
    if lab and not local_only:
        mcp(key("research-agent"), None, ("knowledge",))
        try:
            request("/v1/chat/completions", key("pipeline"), chat)
        except HTTPError as exc:
            check(exc.code in (401, 403), "pipeline cannot use chat model")
        else:
            raise ValueError("pipeline was allowed to use chat model")
