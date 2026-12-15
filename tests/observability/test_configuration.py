"""Structural checks; behavior of PromQL is tested separately with promtool."""
import importlib.util
import json
from pathlib import Path
from pathlib import PurePosixPath
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
if (ROOT / '.work/python-tools').exists():
    sys.path.insert(0, str(ROOT / '.work/python-tools'))
import yaml


def read_yaml(path):
    return yaml.safe_load((ROOT / path).read_text(encoding='utf-8'))


class ConfigurationTests(unittest.TestCase):
    def test_agent_and_observability_share_network_names(self):
        agent = read_yaml('docker-compose.agent.yml')
        obs = read_yaml('compose.observability.yaml')
        for network in ['core-net', 'obs-net']:
            self.assertEqual(agent['networks'][network]['name'], obs['networks'][network]['name'])

    def test_prometheus_secret_mount_is_outside_read_only_config(self):
        service = read_yaml('compose.observability.yaml')['services']['prometheus']
        mounts = [mount.rsplit(':', 2) for mount in service['volumes'] if mount.endswith(':ro')]
        destinations = [PurePosixPath(mount[1]) for mount in mounts]
        for destination in destinations:
            for other in destinations:
                if destination != other:
                    self.assertNotIn(other, destination.parents,
                                     'Nested mounts may require creating a directory inside a read-only mount')
        credentials_root = PurePosixPath('/run/prometheus-secrets')
        self.assertIn(credentials_root, destinations)
        config = read_yaml('observability/prometheus/prometheus.yml')
        for job in config['scrape_configs']:
            paths = []
            if 'authorization' in job:
                paths.append(job['authorization']['credentials_file'])
            for header in job.get('http_headers', {}).values():
                paths.extend(header['files'])
            for path in paths:
                self.assertEqual(PurePosixPath(path).parent, credentials_root)

    def test_six_services_have_limits_and_healthchecks(self):
        compose = read_yaml('compose.observability.yaml')
        self.assertEqual(set(compose['services']), {
            'prometheus', 'grafana', 'langfuse-web', 'langfuse-worker', 'clickhouse', 'redis'})
        for name, service in compose['services'].items():
            with self.subTest(service=name):
                self.assertIn('mem_limit', service)
                self.assertIn('healthcheck', service)
                self.assertNotIn(':latest', service['image'])
                for port in service.get('ports', []):
                    self.assertTrue(port.startswith('127.0.0.1:'))
                    self.assertIn(int(port.split(':')[1]), range(28101, 28117))

    def test_ten_targets_paths_and_credentials(self):
        config = read_yaml('observability/prometheus/prometheus.yml')
        jobs = {job['job_name']: job for job in config['scrape_configs']}
        self.assertEqual(len(jobs), 10)
        self.assertEqual(sum(len(group['targets']) for job in jobs.values() for group in job['static_configs']), 10)
        self.assertEqual(jobs['litellm']['metrics_path'], '/metrics/')
        self.assertEqual(jobs['qdrant']['http_headers']['api-key']['files'], ['/run/prometheus-secrets/qdrant-api-key'])
        for name, job in jobs.items():
            if name not in {'qdrant', 'prometheus'}:
                self.assertIn('credentials_file', job['authorization'])
        self.assertEqual(config['global']['scrape_interval'], '10s')

    def test_dashboard_is_provisioned_and_reproducible(self):
        dashboard = json.loads((ROOT / 'observability/grafana/dashboards/day28.json').read_text(encoding='utf-8'))
        self.assertGreaterEqual(len(dashboard['panels']), 12)
        self.assertEqual(len({panel['id'] for panel in dashboard['panels']}), len(dashboard['panels']))
        datasource = read_yaml('observability/grafana/provisioning/datasources/prometheus.yaml')['datasources'][0]
        for panel in dashboard['panels']:
            self.assertEqual(panel['datasource']['uid'], datasource['uid'])
        spec = importlib.util.spec_from_file_location('dashboard_builder', ROOT / 'scripts/build_observability_dashboard.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertEqual(dashboard, module.build())

    def test_publication_age_never_triggers_an_alert(self):
        rules = read_yaml('observability/prometheus/rules/slo.yaml')['groups'][0]['rules']
        alerts = {rule['alert']: rule for rule in rules if 'alert' in rule}
        self.assertEqual(set(alerts), {'AgentAvailabilityLow', 'AgentLatencyHigh', 'PipelineStalled', 'PipelineErrors', 'ScrapeDown'})
        for rule in alerts.values():
            self.assertNotIn('day28_pipeline_published_seconds', rule['expr'])
