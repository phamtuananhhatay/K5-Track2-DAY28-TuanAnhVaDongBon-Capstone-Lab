"""Smoke evidence is only written after the backend returns the persisted span."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('obs_probe', ROOT / 'scripts/observability_probe.py')
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


class ProbeTests(unittest.TestCase):
    def test_pipeline_timeout_restarts_real_container_and_records_only_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            rules = root / 'observability/prometheus/rules/slo.yaml'
            rules.parent.mkdir(parents=True)
            rules.write_text('original-rules')

            def request(url, **kwargs):
                if '/rules' in url:
                    return {'data': {'groups': [{'rules': [{'name': 'PipelineStalled', 'duration': 900}]}]}}
                if '/alerts' in url:
                    return {'data': {'alerts': []}}
                return {'data': {'result': [{'value': [0, '1']}]}}

            with patch.object(probe, 'request', side_effect=request), \
                    patch.object(probe.subprocess, 'check_output', return_value='real-pipeline-id\n'), \
                    patch.object(probe.subprocess, 'run') as docker, \
                    patch.object(probe.time, 'monotonic', side_effect=[0, 2000]), \
                    patch('builtins.print'):
                with self.assertRaises(ValueError):
                    probe.pipeline_alert_test(root, {})
            self.assertEqual(docker.call_args_list[0].args[0],
                             ['docker', 'stop', '--time', '20', 'real-pipeline-id'])
            self.assertEqual(docker.call_args_list[1].args[0], ['docker', 'start', 'real-pipeline-id'])
            self.assertEqual(rules.read_text(), 'original-rules')
            self.assertFalse((root / 'evidence/cp6-pipeline-recovery.json').exists())
            failure = json.loads((root / 'evidence/cp6-pipeline-recovery-failed.json').read_text())
            self.assertFalse(failure['pipeline_stalled_fired'])
            self.assertFalse(failure['alerts_cleared'])

    def test_alert_timeout_restores_config_without_passing_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / 'observability/prometheus/prometheus.yml'
            path.parent.mkdir(parents=True)
            original = b'targets: [localhost:9090]\n'
            path.write_bytes(original)
            samples = iter([1, 0])

            def request(url, env=None, body=None):
                if '/query?' in url:
                    return {'data': {'result': [{'value': [0, str(next(samples))]}]}}
                return {'data': {'alerts': []}}

            with patch.object(probe, 'request', side_effect=request), \
                    patch.object(probe.subprocess, 'run') as reload, \
                    patch.object(probe.time, 'monotonic', side_effect=[0, 1, 1000]), \
                    patch.object(probe.time, 'sleep'), patch('builtins.print'):
                with self.assertRaises(ValueError):
                    probe.alert_test(root, {})
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(reload.call_count, 2)
            self.assertFalse((root / 'evidence/cp6-scrape-recovery.json').exists())

    def test_ingestion_acceptance_alone_is_not_success(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with patch.object(probe, 'request', side_effect=[{'errors': []}, {'observations': []}]), \
                    patch.object(probe.time, 'monotonic', side_effect=[0, 1, 100]), \
                    patch.object(probe.time, 'sleep'), patch('builtins.print'):
                with self.assertRaises(ValueError):
                    probe.smoke(root, {})
            self.assertFalse((root / 'evidence/cp6-langfuse-smoke.json').exists())

    def test_persisted_probe_is_explicitly_not_agent_evidence(self):
        captured = {}

        def request(url, env=None, body=None):
            if body:
                captured.update(body)
                return {'errors': []}
            return {'observations': [{'id': captured['batch'][1]['body']['id']}]}

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with patch.object(probe, 'request', side_effect=request), patch('builtins.print'):
                probe.smoke(root, {})
            result = json.loads((root / 'evidence/cp6-langfuse-smoke.json').read_text())
            self.assertTrue(result['trace_and_span_persisted'])
            self.assertFalse(result['is_agent_acceptance_evidence'])
            self.assertEqual(result['trace_name'], 'observability-smoke')
