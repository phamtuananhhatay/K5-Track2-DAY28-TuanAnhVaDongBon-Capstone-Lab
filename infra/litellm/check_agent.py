"""Read-only live checks for the Agent -> LiteLLM -> MCP path, no paid chat."""
from datetime import datetime, timezone
import json
import os
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from gateway import ROOT, SERVERS, read_env
from verify import check, mcp


def agent(path, body, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = Request("http://127.0.0.1:28101" + path, json.dumps(body).encode(), headers)
    with urlopen(req, timeout=60) as response:
        return json.load(response)


def run():
    print(datetime.now(timezone.utc).isoformat(), "LIVE Agent + LiteLLM + MCP")
    env = read_env(ROOT / ".env")
    key = read_env(ROOT / ".work/gateway/agent-api.env").get("LITELLM_API_KEY")
    if not key:
        raise ValueError("Run make gateway-up first")
    for role in ("analyst", "viewer"):
        name = role.upper() + "_PASSWORD"
        password = os.getenv(name) or env.get(name)
        if not password:
            raise ValueError("Missing " + name)
        login = agent("/auth/login", {"username": role, "password": password})
        check(login["role"] == role, role + " login")
        token = login["access_token"]
        if role == "analyst":
            mcp(key, token, SERVERS)
        crm = agent("/tools/call", {"tool": "read_crm", "args": {"limit": 1}}, token)
        accounts = crm["result"]["accounts"]
        check(len(accounts) == 1 and "credit_vnd" in accounts[0], role + " read_crm")
        erp = {"tool": "read_erp", "args": {"kind": "orders", "limit": 1}}
        if role == "analyst":
            result = agent("/tools/call", erp, token)["result"]
            check("records" in result, "analyst read_erp")
        else:
            try:
                agent("/tools/call", erp, token)
            except HTTPError as exc:
                check(exc.code == 403, "viewer read_erp denied (403)")
            else:
                raise ValueError("Viewer unexpectedly read ERP")


if __name__ == "__main__":
    try:
        run()
    except (OSError, URLError, ValueError, KeyError) as exc:
        raise SystemExit(f"Agent integration check failed: {exc}") from None
