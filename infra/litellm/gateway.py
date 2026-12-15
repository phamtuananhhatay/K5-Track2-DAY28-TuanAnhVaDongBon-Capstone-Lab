"""Bootstrap the Day 28 LiteLLM gateway. Python 3.11+, standard library only."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BASE = "http://127.0.0.1:28108"
SERVERS = ("data", "knowledge", "actions")
# Model, USD budget and MCP access per service.
POLICIES = {
    "agent-api": ("llm", 1.0, SERVERS),
    "research-agent": ("llm", 0.5, ("knowledge",)),
    "pipeline": ("embed", 0.1, ()),
    "mcp-knowledge": ("embed", 0.1, ()),
}


def write_private(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + secrets.token_hex(6) + ".tmp")
    with open(tmp, "x", encoding="utf-8", newline="\n",
              opener=lambda p, flags: os.open(p, flags, 0o600)) as out:
        out.write(data)
    tmp.replace(path)


def read_env(path):
    if not path.exists():
        return {}
    pairs = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if line.strip() and not line.lstrip().startswith("#") and "=" in line:
            name, value = line.split("=", 1)
            pairs[name.strip()] = value.strip()
    return pairs


def init_env(path):
    values = read_env(path)
    lines = path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []
    for name in ("PG_ADMIN_PASSWORD", "LITELLM_DB_PASSWORD", "LITELLM_MASTER_KEY", "LITELLM_SALT_KEY"):
        if not values.get(name):
            lines = [line for line in lines if line.split("=", 1)[0].strip() != name]
            values[name] = ("sk-" if name.endswith("_KEY") else "") + secrets.token_hex(24)
            lines.append(name + "=" + values[name])
    if not re.fullmatch(r"[A-Za-z0-9._~-]+", values["LITELLM_DB_PASSWORD"]):
        raise ValueError("LITELLM_DB_PASSWORD must use URL-safe characters")
    if not values["LITELLM_MASTER_KEY"].startswith("sk-"):
        raise ValueError("LITELLM_MASTER_KEY must start with sk-")
    if values != read_env(path):
        write_private(path, "\n".join(lines) + "\n")
    return values


def render_config(env, lab=False):
    config = (HERE / "config.yaml").read_text(encoding="utf8")
    public, private = env.get("LANGFUSE_PUBLIC_KEY"), env.get("LANGFUSE_SECRET_KEY")
    if bool(public) != bool(private):
        raise ValueError("Set both Langfuse project keys or leave both empty")
    if not public:
        config = config.replace("    - langfuse_otel\n", "")
    if lab:
        config = config.replace("      api_key: os.environ/LLM_API_KEY",
                                "      api_key: os.environ/LLM_API_KEY\n      api_base: http://fixtures:8000/v1")
    return config


def request(path, key, body=None, headers=None, raw=False):
    hdr = {"Authorization": "Bearer " + key} if key else {}
    hdr.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        hdr["Content-Type"] = "application/json"
    with urlopen(Request(BASE + path, data=data, headers=hdr), timeout=90) as response:
        content = response.read().decode()
        if raw:
            return content, response.headers
        return json.loads(content)


def service_key(folder, name):
    path = folder / (name + ".env")
    if not path.exists():
        write_private(path, "LITELLM_API_KEY=sk-" + secrets.token_hex(24) + "\n")
    return read_env(path)["LITELLM_API_KEY"]


def key_info(master, key):
    rows = request("/v2/key/info", master, {"keys": [key]})["info"]
    # v1.111.0 returns only object_permission_id on the bulk endpoint.
    return request("/key/info", key)["info"] if rows else None


def provision_metrics(folder, master):
    key = service_key(folder, "prometheus")
    routes = ["/metrics", "/metrics/", "/key/info"]
    policy = {"key_alias": "prometheus", "models": ["no-inference"], "allowed_routes": routes}
    info = key_info(master, key)
    if not info:
        request("/key/generate", master, {"key": key, **policy})
    elif any(info.get(k) != v for k, v in policy.items()):
        request("/key/update", master, {"key": key, **policy})
    info = key_info(master, key)
    if not info or set(info.get("allowed_routes") or []) != set(routes):
        raise ValueError("Unexpected Prometheus routes")
    # Prometheus authorization.credentials_file reads just the bearer value.
    write_private(folder / "prometheus.token", key + "\n")


def provision(folder, master):
    servers = request("/v1/mcp/server", master)
    ids = {s.get("alias") or s.get("server_name"): s["server_id"] for s in servers}
    if not set(SERVERS).issubset(ids):
        raise ValueError("Expected data, knowledge and actions in LiteLLM")
    for name, (model, budget, permitted) in POLICIES.items():
        key = service_key(folder, name)
        policy = {"key_alias": name, "models": [model], "max_budget": budget,
                  "object_permission": {"mcp_servers": [ids[s] for s in permitted]}}
        info = key_info(master, key)
        if not info:
            request("/key/generate", master, {"key": key, **policy})
        elif not matches(info, policy):
            request("/key/update", master, {"key": key, **policy})
        if not matches(key_info(master, key), policy):
            raise ValueError("Policy mismatch for " + name)
        print(f"OK {name} -> {model}, budget USD {budget:.2f}")


def matches(info, policy):
    if not info:
        return False
    permissions = info.get("object_permission") or {}
    return (all(info.get(k) == policy[k] for k in ("key_alias", "models", "max_budget"))
            and set(permissions.get("mcp_servers") or []) == set(policy["object_permission"]["mcp_servers"]))


def main(action):
    lab = action.startswith("lab")
    folder = ROOT / ".work" / ("gateway-lab" if lab else "gateway")
    env_path = folder / "lab.env" if lab else ROOT / ".env"
    provider = folder / "provider.env" if lab else ROOT / ".llm.env"
    compose = ["docker", "compose", "--project-directory", str(ROOT), "--env-file", str(env_path)]
    if lab:
        compose += ["-p", "vin-day28-gateway-lab",
                    "-f", "infra/litellm/compose.gateway.yaml", "-f", "tests/gateway/compose.lab.yaml"]
    else:
        compose += ["-f", "docker-compose.models.yml", "-f", "infra/litellm/compose.gateway.yaml"]
    runtime = os.environ.copy()
    runtime.update(GATEWAY_CONFIG=str(folder / "config.yaml"), GATEWAY_PROVIDER_FILE=str(provider))

    def run(*args):
        subprocess.run(compose + list(args), env=runtime, check=True, cwd=ROOT)

    if action in ("stop", "lab-stop", "status"):
        if action == "status":
            return run("ps")
        if lab:
            return run("stop")
        return run("stop", "litellm")

    env = init_env(env_path)
    if not lab:
        obs = read_env(ROOT / ".observability.env")
        for name in ("LANGFUSE_HOST", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
            if not env.get(name) and obs.get(name):
                env[name] = obs[name]
    if lab:
        env.update(LANGFUSE_HOST="http://fixtures:8000", LANGFUSE_PUBLIC_KEY="lab-public",
                   LANGFUSE_SECRET_KEY="lab-private")
        write_private(provider, "LLM_MODEL=openai/gpt-4o-mini\nLLM_API_KEY=offline-fixture\n")
    elif not provider.exists():
        write_private(provider, (ROOT / ".llm.env.example").read_text(encoding="utf8"))
    for name in ("LITELLM_DB_PASSWORD", "PG_ADMIN_PASSWORD", "LITELLM_MASTER_KEY", "LITELLM_SALT_KEY",
                 "LANGFUSE_HOST", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
        runtime[name] = env.get(name, "")
    config = render_config(env, lab)
    runtime["GATEWAY_CONFIG_VERSION"] = hashlib.sha256(config.encode()).hexdigest()
    config_path = folder / "config.yaml"
    if not config_path.exists() or config_path.read_text(encoding="utf8") != config:
        write_private(config_path, config)
    if action == "init":
        print("Environment initialized. Configure LLM_MODEL and LLM_API_KEY in .llm.env")
        return
    if not lab and not all(read_env(provider).get(k) for k in ("LLM_MODEL", "LLM_API_KEY")):
        raise ValueError("Set LLM_MODEL and LLM_API_KEY in .llm.env or run make gateway-lab")
    if action not in ("verify", "verify-local"):
        run("up", "-d", "--wait", "--wait-timeout", "240", "litellm")
        provision(folder, env["LITELLM_MASTER_KEY"])
        provision_metrics(folder, env["LITELLM_MASTER_KEY"])
    if action in ("lab", "verify", "verify-local"):
        from verify import verify
        print(datetime.now(timezone.utc).isoformat())
        if lab:
            run("exec", "-T", "fixtures", "python", "/fixtures.py", "reset")
        verify(folder, lab, local_only=action == "verify-local")
        if lab:
            run("exec", "-T", "fixtures", "python", "/fixtures.py", "check")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["init", "up", "lab", "lab-stop", "status", "stop", "verify", "verify-local"])
    try:
        main(parser.parse_args().action)
    except HTTPError as error:
        print(f"Gateway: HTTP {error.code} on {error.url.split('?')[0]}", file=sys.stderr)
        sys.exit(1)
    except (URLError, TimeoutError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Gateway: {error}", file=sys.stderr)
        sys.exit(1)
