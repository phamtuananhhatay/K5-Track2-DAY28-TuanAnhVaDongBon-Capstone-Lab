import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "infra" / "litellm"))
import gateway


class GatewayTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_init_is_repeatable_and_preserves_team_env(self):
        env = self.root / ".env"
        env.write_text("# team\nTEAM=abc\nPG_ADMIN_PASSWORD=\n", encoding="utf8")
        first = gateway.init_env(env)
        data = env.read_bytes()
        self.assertEqual(first, gateway.init_env(env))
        self.assertEqual(data, env.read_bytes())
        self.assertIn(b"# team\nTEAM=abc", data)
        self.assertEqual(data.count(b"PG_ADMIN_PASSWORD="), 1)
        self.assertTrue(first["LITELLM_MASTER_KEY"].startswith("sk-"))
        if os.name == "posix":
            self.assertEqual(env.stat().st_mode & 0o777, 0o600)

    def test_distinct_persistent_service_credentials(self):
        first = {gateway.service_key(self.root, s) for s in gateway.POLICIES}
        self.assertEqual(len(first), 4)
        self.assertEqual(first, {gateway.service_key(self.root, s) for s in gateway.POLICIES})

    def test_conditional_trace_export(self):
        self.assertNotIn("langfuse_otel", gateway.render_config({}))
        with self.assertRaises(ValueError):
            gateway.render_config({"LANGFUSE_PUBLIC_KEY": "public"})
        config = gateway.render_config({"LANGFUSE_PUBLIC_KEY": "public", "LANGFUSE_SECRET_KEY": "private"})
        self.assertIn("langfuse_otel", config)
        self.assertNotIn("private", config)

    def test_production_has_no_fixture_route(self):
        self.assertNotIn("fixtures", gateway.render_config({}))
        self.assertIn("os.environ/LLM_MODEL", gateway.render_config({}))
        self.assertIn("http://fixtures:8000/v1", gateway.render_config({}, lab=True))

    def test_mcp_aliases_match_agent_headers(self):
        self.assertEqual(set(gateway.SERVERS), {"data", "knowledge", "actions"})
        config = gateway.render_config({})
        for alias in gateway.SERVERS:
            self.assertIn(f"  {alias}:\n    url: http://mcp-{alias}:8000/mcp", config)

    def test_agent_compose_uses_service_key(self):
        compose = (gateway.ROOT / "docker-compose.agent.yml").read_text(encoding="utf8")
        self.assertIn("./.work/gateway/agent-api.env", compose)
        self.assertNotIn("LITELLM_MASTER_KEY", compose)

    def test_prometheus_token_has_only_metrics_and_self_info(self):
        info = {"key_alias": "prometheus", "models": ["no-inference"],
                "allowed_routes": ["/metrics", "/metrics/", "/key/info"]}
        with patch.object(gateway, "key_info", side_effect=[None, info, info, info]), \
                patch.object(gateway, "request") as api:
            gateway.provision_metrics(self.root, "admin")
            gateway.provision_metrics(self.root, "admin")
            token = (self.root / "prometheus.token").read_text().strip()
            api.assert_called_once_with("/key/generate", "admin", {"key": token, **info})
            self.assertEqual(token, gateway.service_key(self.root, "prometheus"))

    def test_permissions_and_reconciliation(self):
        registry = {}
        writes = []

        def api(path, key, body=None):
            if path == "/v1/mcp/server":
                return [{"server_name": s, "server_id": s + "_id"} for s in gateway.SERVERS]
            if path == "/v2/key/info":
                return {"info": [{}] if body["keys"][0] in registry else []}
            if path == "/key/info":
                return {"info": registry[key]}
            if path in ("/key/generate", "/key/update"):
                writes.append((path, body["key_alias"]))
                registry[body["key"]] = body
                return {}
            self.fail("Unexpected request")

        with patch.object(gateway, "request", api), patch("builtins.print"):
            gateway.provision(self.root, "test")
            gateway.provision(self.root, "test")
            self.assertEqual(len(writes), 4)
            research = registry[gateway.service_key(self.root, "research-agent")]
            self.assertEqual(research["object_permission"]["mcp_servers"], ["knowledge_id"])
            self.assertEqual(research["max_budget"], 0.5)
            research["max_budget"] = 2
            gateway.provision(self.root, "test")
            self.assertEqual(writes[4:], [("/key/update", "research-agent")])
            pipeline = registry[gateway.service_key(self.root, "pipeline")]
            self.assertEqual(pipeline["models"], ["embed"])
            self.assertEqual(pipeline["object_permission"]["mcp_servers"], [])
