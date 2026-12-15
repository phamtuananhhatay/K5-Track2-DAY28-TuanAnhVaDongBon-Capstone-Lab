"""Read real service state and test Langfuse ingestion without fabricating Agent evidence."""
import base64
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import signal
import shutil
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import uuid


def request(url, env=None, body=None):
    headers = {}
    if env is not None:
        encoded = base64.b64encode((env['LANGFUSE_PUBLIC_KEY'] + ':' + env['LANGFUSE_SECRET_KEY']).encode()).decode()
        headers['Authorization'] = 'Basic ' + encoded
    data = None
    if body is not None:
        headers['Content-Type'] = 'application/json'
        data = json.dumps(body).encode()
    with urlopen(Request(url, data=data, headers=headers), timeout=5) as response:
        content = response.read()
        return json.loads(content) if content else {}


def now():
    return datetime.now(timezone(timedelta(hours=7))).isoformat()


def save(root, name, report):
    path = root / 'evidence' / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print('Evidence:', path.relative_to(root))


def verify(root, env):
    report = {'checked_at': now(), 'targets': [], 'panels_with_data': [], 'panels_without_data': [],
              'alert_rule_count': 0, 'langfuse_health': False,
              'agent_trace_with_tool_span': False, 'litellm_trace': False,
              'pipeline_stop_restart_verified': False, 'cp6_complete': False}
    report['containers'] = []
    if shutil.which('docker'):
        listing = subprocess.run([
            'docker', 'ps', '-a', '--filter', 'label=com.docker.compose.project=' + env.get('COMPOSE_PROJECT_NAME', 'vin-day28'),
            '--format', '{{.Names}}\t{{.Image}}\t{{.Status}}'], capture_output=True, text=True)
        if listing.returncode == 0:
            for line in listing.stdout.splitlines():
                name, image, status = line.split('\t', 2)
                report['containers'].append({'name': name, 'image': image, 'status': status})
    base = 'http://localhost:28106'
    try:
        targets = request(base + '/api/v1/targets')['data']['activeTargets']
        report['targets'] = [{'job': t['labels']['job'], 'health': t['health']} for t in targets]
        groups = request(base + '/api/v1/rules')['data']['groups']
        report['alert_rule_count'] = sum(rule['type'] == 'alerting' for group in groups for rule in group['rules'])
        dashboard = json.loads((root / 'observability/grafana/dashboards/day28.json').read_text(encoding='utf-8'))
        for panel in dashboard['panels']:
            populated = False
            for target in panel.get('targets', []):
                result = request(base + '/api/v1/query?' + urlencode({'query': target['expr']}))['data']['result']
                populated |= any('value' in item and math.isfinite(float(item['value'][1])) for item in result)
            report['panels_with_data' if populated else 'panels_without_data'].append(panel['title'])
    except (OSError, ValueError, KeyError) as error:
        report['prometheus_error'] = type(error).__name__
    try:
        request('http://localhost:28109/api/public/health')
        report['langfuse_health'] = True
        agents = request('http://localhost:28109/api/public/traces?name=agent-chat&limit=5', env).get('data', [])
        for trace in agents:
            detail = request('http://localhost:28109/api/public/traces/' + trace['id'], env)
            if any(item.get('name', '').startswith('TOOL:') for item in detail.get('observations', [])):
                report['agent_trace_with_tool_span'] = True
        report['litellm_trace'] = bool(request(
            'http://localhost:28109/api/public/traces?name=litellm-acompletion&limit=1', env).get('data'))
    except (OSError, ValueError, KeyError) as error:
        report['langfuse_error'] = type(error).__name__
    up = sum(target['health'] == 'up' for target in report['targets'])
    print(f'Targets UP: {up}/{len(report["targets"])}; alert rules: {report["alert_rule_count"]}')
    print(f'Panels with current numeric data: {len(report["panels_with_data"])}/20')
    print('Langfuse healthy:', report['langfuse_health'])
    print('Real agent trace with tool span:', report['agent_trace_with_tool_span'])
    print('Real LiteLLM trace:', report['litellm_trace'])
    print('CP6 remains incomplete until pipeline stop/restart and all required integrations are verified.')
    save(root, 'cp6-status.json', report)
    return report


def smoke(root, env):
    """An explicitly named infrastructure probe, never an agent-chat/LLM trace."""
    trace_id = uuid.uuid4().hex
    span_id = uuid.uuid4().hex[:16]
    timestamp = datetime.now(timezone.utc).isoformat()
    body = {'batch': [
        {'id': uuid.uuid4().hex, 'timestamp': timestamp, 'type': 'trace-create', 'body': {
            'id': trace_id, 'name': 'observability-smoke', 'sessionId': 'observability-smoke',
            'metadata': {'purpose': 'Infrastructure ingestion test; not Agent/LLM acceptance evidence'}}},
        {'id': uuid.uuid4().hex, 'timestamp': timestamp, 'type': 'span-create', 'body': {
            'id': span_id, 'traceId': trace_id, 'name': 'INFRA:ingestion-probe',
            'startTime': timestamp, 'endTime': timestamp}},
    ]}
    try:
        response = request('http://localhost:28109/api/public/ingestion', env, body)
        if response.get('errors'):
            raise ValueError('Langfuse rejected the smoke events.')
        print('Smoke events accepted; checking durable ingestion...', flush=True)
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            try:
                trace = request('http://localhost:28109/api/public/traces/' + trace_id, env)
                if any(item.get('id') == span_id for item in trace.get('observations', [])):
                    report = {'checked_at': now(), 'trace_id': trace_id, 'trace_name': 'observability-smoke',
                              'trace_and_span_persisted': True, 'is_agent_acceptance_evidence': False}
                    save(root, 'cp6-langfuse-smoke.json', report)
                    print('Langfuse stored the infrastructure trace and span. This does not complete CP6.')
                    return report
            except HTTPError as error:
                if error.code != 404:
                    raise
            time.sleep(2)
    except (OSError, KeyError) as error:
        raise ValueError('Langfuse smoke failed: ' + type(error).__name__ + '. Check health, project keys and worker.') from None
    raise ValueError('Smoke events were accepted but the trace/span was not queryable within 45 seconds.')


def alert_test(root, env):
    """Test ScrapeDown using Prometheus's own scrape, leaving application services alone."""
    path = root / 'observability/prometheus/prometheus.yml'
    original = path.read_bytes()
    healthy = b'targets: [localhost:9090]'
    if original.count(healthy) != 1:
        raise ValueError('Expected exactly one Prometheus self-scrape target; configuration left unchanged.')
    backup = root / '.work/observability/prometheus-before-alert-test.yml'
    backup.parent.mkdir(parents=True, exist_ok=True)
    backup.write_bytes(original)
    container = env.get('COMPOSE_PROJECT_NAME', 'vin-day28') + '-prometheus-1'
    base = 'http://localhost:28106'

    def reload():
        subprocess.run(['docker', 'kill', '--signal', 'SIGHUP', container],
                       check=True, capture_output=True, text=True)

    def sample_up():
        rows = request(base + '/api/v1/query?' + urlencode({'query': 'up{job="prometheus"}'}))['data']['result']
        return float(rows[0]['value'][1]) if rows else None

    def firing():
        return any(alert.get('state') == 'firing' and alert.get('labels', {}).get('alertname') == 'ScrapeDown'
                   and alert.get('labels', {}).get('job') == 'prometheus'
                   for alert in request(base + '/api/v1/alerts')['data']['alerts'])

    def wait_for(condition, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(2)
        raise ValueError('Timed out waiting for the expected live alert state.')

    # A terminal interrupt must restore the tracked config before exiting.
    def interrupted(signum, frame):
        raise KeyboardInterrupt('Alert test interrupted; restoring configuration.')

    handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    for sig in handlers:
        signal.signal(sig, interrupted)
    report = {'checked_at': now(), 'scope': 'Prometheus self-scrape only; not pipeline end-to-end',
              'scrape_down_fired': False, 'self_scrape_recovered': False, 'alert_cleared': False}
    try:
        if sample_up() != 1:
            raise ValueError('Prometheus self-scrape must be UP before testing.')
        path.write_bytes(original.replace(healthy, b'targets: [localhost:1]'))
        reload()
        print('Testing only the self-scrape endpoint; waiting for ScrapeDown to fire (about 1 minute)...', flush=True)
        wait_for(lambda: sample_up() == 0 and firing(), 120)
        report['scrape_down_fired'] = True
    finally:
        try:
            path.write_bytes(original)
            reload()
        finally:
            for sig, handler in handlers.items():
                signal.signal(sig, handler)
    print('Configuration restored; checking target and alert recovery...', flush=True)
    wait_for(lambda: sample_up() == 1 and not firing(), 60)
    report['self_scrape_recovered'] = True
    report['alert_cleared'] = True
    save(root, 'cp6-scrape-recovery.json', report)
    print('ScrapeDown fired and cleared using the real Prometheus. Application services were not stopped.')
    return report
