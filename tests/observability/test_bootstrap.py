"""Regression checks for env preservation and scrape-key integration."""
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('obs_commands', ROOT / 'scripts/observability.py')
obs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(obs)


class BootstrapTests(unittest.TestCase):
    def test_env_updates_preserve_existing_credentials_and_comments(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / '.env'
            path.write_text('# team-owned settings\nPASSWORD=keep-this\nEMPTY=\n')
            obs.update_env(path, {'PASSWORD': 'do-not-replace', 'EMPTY': 'filled', 'NEW': 'value'})
            first = path.read_bytes()
            obs.update_env(path, {'PASSWORD': 'another-value', 'EMPTY': 'other', 'NEW': 'other'})
            self.assertEqual(path.read_bytes(), first)
            self.assertIn(b'# team-owned settings', first)
            self.assertEqual(obs.read_env(path), {'PASSWORD': 'keep-this', 'EMPTY': 'filled', 'NEW': 'value'})

    def test_scraper_uses_generated_gateway_key_without_exposing_master(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            token = root / '.work/gateway/prometheus.token'
            token.parent.mkdir(parents=True)
            token.write_text('dedicated-metrics-key\n')
            credentials = root / 'secrets'
            with patch.object(obs, 'ROOT', root), patch.object(obs, 'SECRET_DIR', credentials), \
                    patch.object(obs, 'settings', return_value={'LITELLM_MASTER_KEY': 'master-key'}):
                obs.credentials()
                self.assertEqual((credentials / 'litellm-token').read_text().strip(), 'dedicated-metrics-key')
            with patch.object(obs, 'ROOT', root), patch.object(obs, 'SECRET_DIR', credentials), \
                    patch.object(obs, 'settings', return_value={'LITELLM_METRICS_KEY': 'explicit-key'}):
                obs.credentials()
                self.assertEqual((credentials / 'litellm-token').read_text().strip(), 'explicit-key')

    def test_dependency_stack_includes_shared_env_before_observability_env(self):
        with patch.object(obs.shutil, 'which', return_value='docker'):
            command = obs.compose_args(with_dependencies=True)
        env_paths = [command[index + 1] for index, argument in enumerate(command) if argument == '--env-file']
        self.assertEqual(env_paths, [str(ROOT / '.env'), str(ROOT / '.observability.env')])
        self.assertIn(str(ROOT / 'compose.observability-core.yaml'), command)
        self.assertIn(str(ROOT / 'docker-compose.models.yml'), command)
        self.assertNotIn(str(ROOT / 'compose.yaml'), command)
