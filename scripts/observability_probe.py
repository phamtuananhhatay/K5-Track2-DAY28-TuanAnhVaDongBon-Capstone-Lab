"""Read real service state and test Langfuse ingestion without fabricating Agent evidence."""
import base64
import hashlib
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


def request(url, env=None, body=None, headers=None):
    headers = dict(headers or {})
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
              'grafana_dashboard_verified': False,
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
        report['targets'] = [{'job': t['labels']['job'], 'health': t['health'],
                              'endpoint': t['scrapeUrl'], 'last_scrape': t['lastScrape']}
                             for t in targets]
        groups = request(base + '/api/v1/rules')['data']['groups']
        report['alert_rule_count'] = sum(rule['type'] == 'alerting' for group in groups for rule in group['rules'])
        auth = base64.b64encode((env.get('GRAFANA_ADMIN_USER', 'admin') + ':' +
                                 env['GRAFANA_ADMIN_PASSWORD']).encode()).decode()
        headers = {'Authorization': 'Basic ' + auth}
        dashboard = request('http://localhost:28105/api/dashboards/uid/day28-observability',
                            headers=headers)['dashboard']
        report['grafana_dashboard_verified'] = True
        for panel in dashboard['panels']:
            populated = False
            for target in panel.get('targets', []):
                result = request('http://localhost:28105/api/datasources/proxy/uid/day28-prometheus/api/v1/query?' +
                                 urlencode({'query': target['expr']}), headers=headers)['data']['result']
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
            observations = detail.get('observations', [])
            if (detail.get('sessionId') and any(item.get('name') == 'CHAT' for item in observations)
                    and any(item.get('name', '').startswith('TOOL:') for item in observations)):
                report['agent_trace_with_tool_span'] = True
                report['agent_trace_id'] = trace['id']
                report['agent_session_id'] = detail['sessionId']
        report['litellm_trace'] = bool(request(
            'http://localhost:28109/api/public/traces?name=litellm-acompletion&limit=1', env).get('data'))
    except (OSError, ValueError, KeyError) as error:
        report['langfuse_error'] = type(error).__name__
    up = sum(target['health'] == 'up' for target in report['targets'])
    recovery_file = root / 'evidence/cp6-pipeline-recovery.json'
    if recovery_file.exists():
        recovery = json.loads(recovery_file.read_text(encoding='utf-8'))
        report['pipeline_stop_restart_verified'] = all(recovery.get(key) is True for key in (
            'scrape_down_fired', 'pipeline_stalled_fired', 'target_recovered',
            'heartbeat_recovered', 'alerts_cleared')) and recovery.get('rules_sha256') == hashlib.sha256(
                (root / 'observability/prometheus/rules/slo.yaml').read_bytes()).hexdigest()
        report['pipeline_recovery_checked_at'] = recovery.get('completed_at')
    required = {'agent-api', 'litellm', 'mcp-data', 'mcp-knowledge', 'mcp-actions',
                'pipeline', 'research-agent', 'sandbox-runner', 'qdrant', 'prometheus'}
    report['cp6_complete'] = (
        len(report['targets']) == 10 and {target['job'] for target in report['targets']} == required
        and up == 10 and report['alert_rule_count'] == 5 and report['grafana_dashboard_verified']
        and len(report['panels_with_data']) >= 12 and report['langfuse_health']
        and report['agent_trace_with_tool_span'] and report['litellm_trace']
        and report['pipeline_stop_restart_verified'])
    print(f'Targets UP: {up}/{len(report["targets"])}; alert rules: {report["alert_rule_count"]}')
    print(f'Panels with current numeric data: {len(report["panels_with_data"])}/20')
    print('Langfuse healthy:', report['langfuse_health'])
    print('Real agent trace with tool span:', report['agent_trace_with_tool_span'])
    print('Real LiteLLM trace:', report['litellm_trace'])
    print('CP6 complete:', report['cp6_complete'])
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


def application_probes(root, env):
    """Exercise real sandbox and RBAC paths to populate their observability panels."""
    base = 'http://localhost:28101'
    report = {'checked_at': now(), 'scope': 'Real direct tool/RBAC signals; no LLM chat or A2A acceptance',
              'sandbox_success': False, 'viewer_erp_denied': False, 'probes': []}
    for role in ('analyst', 'viewer'):
        login = request(base + '/auth/login', body={
            'username': role, 'password': env[role.upper() + '_PASSWORD']})
        headers = {'Authorization': 'Bearer ' + login['access_token']}
        if role == 'analyst':
            try:
                result = request(base + '/tools/call', body={
                    'tool': 'run_python', 'args': {'code': 'print(sum(range(1, 101)))'}}, headers=headers)['result']
                report['sandbox_success'] = result.get('exit_code') == 0 and result.get('stdout', '').strip() == '5050'
                report['probes'].append({'tool': 'run_python', 'exit_code': result.get('exit_code'),
                                          'stdout': result.get('stdout', '')[:80], 'runtime': result.get('runtime')})
            except (OSError, ValueError, KeyError) as error:
                report['probes'].append({'tool': 'run_python', 'error_type': type(error).__name__})
        else:
            try:
                request(base + '/tools/call', body={
                    'tool': 'read_erp', 'args': {'kind': 'orders', 'limit': 1}}, headers=headers)
                status = 200
            except HTTPError as error:
                status = error.code
            report['viewer_erp_denied'] = status == 403
            report['probes'].append({'tool': 'read_erp', 'role': role, 'http_status': status})
    save(root, 'cp6-application-probes.json', report)
    return report


def pipeline_alert_test(root, env):
    """Stop the actual pipeline; preserve the production 15-minute alert threshold."""
    base = 'http://localhost:28106'
    project = env.get('COMPOSE_PROJECT_NAME', 'vin-day28')
    container = subprocess.check_output([
        'docker', 'ps', '--filter', 'label=com.docker.compose.project=' + project,
        '--filter', 'label=com.docker.compose.service=pipeline', '--format', '{{.ID}}'], text=True).strip()
    if not container or '\n' in container:
        raise ValueError('Exactly one running pipeline container is required.')

    def query(expression):
        return request(base + '/api/v1/query?' + urlencode({'query': expression}))['data']['result']

    def up():
        rows = query('up{job="pipeline"}')
        return len(rows) == 1 and float(rows[0]['value'][1]) == 1

    def heartbeat():
        rows = query('sum(rate(day28_pipeline_steps_total{job="pipeline",step="bronze",outcome="ok"}[1m]))')
        return bool(rows) and float(rows[0]['value'][1]) > 0

    def alerts():
        return {alert['labels']['alertname'] for alert in request(base + '/api/v1/alerts')['data']['alerts']
                if alert.get('state') == 'firing' and (
                    alert['labels'].get('alertname') == 'PipelineStalled' or
                    (alert['labels'].get('alertname') == 'ScrapeDown' and
                     alert['labels'].get('job') == 'pipeline'))}

    groups = request(base + '/api/v1/rules')['data']['groups']
    rules = [rule for group in groups for rule in group['rules'] if rule.get('name') == 'PipelineStalled']
    if len(rules) != 1 or rules[0].get('duration') != 900:
        raise ValueError('PipelineStalled must use the real 900-second threshold.')
    if not up() or not heartbeat() or alerts():
        raise ValueError('Pipeline must be UP with a real bronze heartbeat and no pipeline outage alerts.')
    report = {'started_at': now(), 'scope': 'Real pipeline stop/restart; unchanged 15-minute alert rule',
              'container_id': container, 'pipeline_stalled_for_seconds': 900,
              'scrape_down_fired': False, 'pipeline_stalled_fired': False,
              'target_recovered': False, 'heartbeat_recovered': False,
              'alerts_cleared': False, 'observations': []}
    rules_before = (root / 'observability/prometheus/rules/slo.yaml').read_bytes()
    report['rules_sha256'] = hashlib.sha256(rules_before).hexdigest()

    def observe():
        firing = alerts()
        report['observations'].append({'at': now(), 'pipeline_up': up(), 'firing': sorted(firing)})
        return firing

    def interrupted(signum, frame):
        raise KeyboardInterrupt('Pipeline test interrupted; restarting the pipeline.')

    handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    for sig in handlers:
        signal.signal(sig, interrupted)
    try:
        try:
            subprocess.run(['docker', 'stop', '--time', '20', container], check=True, capture_output=True)
            report['stopped_at'] = now()
            deadline = time.monotonic() + 1100
            print('Pipeline stopped; waiting for real ScrapeDown and PipelineStalled (15–17 minutes).', flush=True)
            while time.monotonic() < deadline:
                firing = observe()
                report['scrape_down_fired'] |= 'ScrapeDown' in firing
                report['pipeline_stalled_fired'] |= 'PipelineStalled' in firing
                if report['scrape_down_fired'] and report['pipeline_stalled_fired']:
                    break
                time.sleep(10)
            else:
                raise ValueError('Pipeline outage alerts did not both fire before timeout.')
        finally:
            subprocess.run(['docker', 'start', container], check=True, capture_output=True)
            report['restarted_at'] = now()
            print('Pipeline restarted; checking target, scheduled heartbeat and alert recovery.', flush=True)
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            firing = observe()
            report['target_recovered'] = up()
            report['heartbeat_recovered'] = heartbeat()
            report['alerts_cleared'] = not firing
            if all(report[key] for key in ('target_recovered', 'heartbeat_recovered', 'alerts_cleared')):
                break
            time.sleep(10)
        else:
            raise ValueError('Pipeline restarted, but its heartbeat or alerts did not recover.')
        if (root / 'observability/prometheus/rules/slo.yaml').read_bytes() != rules_before:
            raise ValueError('SLO rules changed during the live pipeline test.')
        report['completed_at'] = now()
        save(root, 'cp6-pipeline-recovery.json', report)
        return report
    except BaseException as error:
        report['failed_at'] = now()
        report['error_type'] = type(error).__name__
        save(root, 'cp6-pipeline-recovery-failed.json', report)
        raise
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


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
