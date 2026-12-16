"""Local observability commands. Requires only Python's standard library."""
import argparse
import base64
import hashlib
import hmac
import importlib.util
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import time
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
ENV = ROOT / '.observability.env'
SECRET_DIR = ROOT / '.work/observability/secrets'
COMPOSE = ROOT / 'compose.observability.yaml'
CORE_COMPOSE = ROOT / 'compose.observability-core.yaml'


def read_env(path):
    result = {}
    if path.exists():
        for line in path.read_text(encoding='utf-8-sig').splitlines():
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            key, sep, value = line.partition('=')
            if not sep:
                raise ValueError(f'Invalid env line in {path.name}')
            result[key.strip()] = value.strip().strip('\"\'')
    return result


def settings():
    return {**read_env(ROOT / '.env'), **read_env(ENV), **os.environ}


def private_write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Avoid a permissive creation window on Unix; Windows uses inherited ACLs.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
        stream.write(content)
    if os.name != 'nt':
        path.chmod(0o600)


def init():
    if ENV.exists():
        print('.observability.env already exists; preserved.')
    else:
        shared = read_env(ROOT / '.env')
        values = {
            'COMPOSE_PROJECT_NAME': 'vin-day28',
            'GRAFANA_ADMIN_USER': 'admin',
            'GRAFANA_ADMIN_PASSWORD': secrets.token_hex(24),
            'CLICKHOUSE_PASSWORD': secrets.token_hex(24),
            'REDIS_PASSWORD': secrets.token_hex(24),
            'LANGFUSE_SALT': secrets.token_hex(32),
            'LANGFUSE_ENCRYPTION_KEY': secrets.token_hex(32),
            'LANGFUSE_NEXTAUTH_SECRET': secrets.token_hex(32),
            'LANGFUSE_PUBLIC_KEY': 'pk-lf-' + secrets.token_hex(16),
            'LANGFUSE_SECRET_KEY': 'sk-lf-' + secrets.token_hex(24),
            'LANGFUSE_INIT_USER_EMAIL': 'admin@day28.local',
            'LANGFUSE_INIT_USER_PASSWORD': secrets.token_hex(24),
            'LANGFUSE_DATABASE_URL': '',
            'LANGFUSE_S3_ACCESS_KEY_ID': shared.get('MINIO_ROOT_USER', ''),
            'LANGFUSE_S3_SECRET_ACCESS_KEY': shared.get('MINIO_ROOT_PASSWORD', ''),
        }
        if shared.get('LANGFUSE_DB_PASSWORD'):
            password = quote(shared['LANGFUSE_DB_PASSWORD'], safe='')
            values['LANGFUSE_DATABASE_URL'] = f'postgresql://langfuse:{password}@postgres:5432/langfuse'
        private_write(ENV, '# Generated locally; never commit or paste into evidence.\n' +
                      ''.join(f'{key}={value}\n' for key, value in values.items()))
        print('Created .observability.env with random local secrets; no shared services modified.')
    credentials()


def update_env(path, additions):
    """Add missing values while preserving comments and all nonempty settings."""
    existing = read_env(path)
    lines = path.read_text(encoding='utf-8-sig').splitlines() if path.exists() else []
    changed = False
    for key, value in additions.items():
        if value and not existing.get(key):
            lines = [line for line in lines if line.partition('=')[0].strip() != key]
            lines.append(f'{key}={value}')
            existing[key] = value
            changed = True
    if changed:
        private_write(path, '\n'.join(lines) + '\n')
    return existing


def prepare():
    """Prepare shared local prerequisites without changing an existing DB/volume."""
    init()
    spec = importlib.util.spec_from_file_location('gateway_bootstrap', ROOT / 'infra/litellm/gateway.py')
    gateway = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gateway)
    gateway.init_env(ROOT / '.env')
    shared = update_env(ROOT / '.env', {
        **{key: secrets.token_hex(24) for key in [
            'LANGFUSE_DB_PASSWORD', 'AGENT_DB_PASSWORD', 'JWT_SECRET', 'SANDBOX_TOKEN',
            'A2A_TOKEN', 'ANALYST_PASSWORD', 'VIEWER_PASSWORD', 'MINIO_ROOT_PASSWORD']},
        'MINIO_ROOT_USER': 'day28-minio',
    })
    # Keep one source of truth for service credentials across Compose modules.
    shared = {**shared, **{key: os.environ[key] for key in shared if os.environ.get(key)}}
    env = settings()
    user = quote(shared['MINIO_ROOT_USER'], safe='')
    password = quote(shared['MINIO_ROOT_PASSWORD'], safe='')
    update_env(ENV, {
        'LANGFUSE_DATABASE_URL': 'postgresql://langfuse:' + quote(shared['LANGFUSE_DB_PASSWORD'], safe='') + '@postgres:5432/langfuse',
        'LANGFUSE_S3_ACCESS_KEY_ID': shared['MINIO_ROOT_USER'],
        'LANGFUSE_S3_SECRET_ACCESS_KEY': shared['MINIO_ROOT_PASSWORD'],
        'MINIO_BOOTSTRAP_URL': f'http://{user}:{password}@127.0.0.1:9000',
    })
    # Gateway's bootstrap reads .env; both modules must use the same project keys.
    update_env(ROOT / '.env', {key: env.get(key, '') for key in [
        'LANGFUSE_PUBLIC_KEY', 'LANGFUSE_SECRET_KEY', 'LANGFUSE_HOST']})
    update_env(ROOT / '.env', {'LANGFUSE_HOST': 'http://langfuse-web:3000'})
    provider = ROOT / '.llm.env'
    if not provider.exists():
        private_write(provider, (ROOT / '.llm.env.example').read_text(encoding='utf-8'))
    credentials()
    print('Prepared local Postgres/MinIO settings; existing nonempty values preserved.')


def jwt_token(secret, ttl):
    def encode(value):
        return base64.urlsafe_b64encode(value).rstrip(b'=')
    now = int(time.time())
    header = encode(b'{"alg":"HS256","typ":"JWT"}')
    payload = encode(json.dumps({'iss': 'vin-day28', 'sub': 'prometheus', 'role': 'admin',
                                 'iat': now, 'exp': now + ttl}, separators=(',', ':')).encode())
    unsigned = header + b'.' + payload
    return (unsigned + b'.' + encode(hmac.new(secret.encode(), unsigned, hashlib.sha256).digest())).decode()


def credentials(ttl=86400):
    env = settings()
    token = env.get('OBS_METRICS_JWT', '')
    if not token and env.get('JWT_SECRET'):
        token = jwt_token(env['JWT_SECRET'], ttl)
    gateway_metrics = ROOT / '.work/gateway/prometheus.token'
    gateway_token = gateway_metrics.read_text(encoding='utf-8').strip() if gateway_metrics.is_file() else ''
    tokens = {
        'metrics-jwt': token,
        'litellm-token': env.get('LITELLM_METRICS_KEY') or gateway_token,
        'pipeline-token': env.get('PIPELINE_TOKEN', ''),
        'a2a-token': env.get('A2A_TOKEN', ''),
        'sandbox-token': env.get('SANDBOX_TOKEN', ''),
        'qdrant-api-key': env.get('QDRANT_API_KEY', ''),
    }
    for name, value in tokens.items():
        # Explicitly invalid until team credentials exist; never fake successful scrapes.
        private_write(SECRET_DIR / name, (value or 'unconfigured') + '\n')
        # Prometheus runs as nobody; readable only inside this dedicated bind mount.
        # On Unix, the private host parent is outside the bind mount.
        if os.name != 'nt':
            SECRET_DIR.parent.chmod(0o700)
            SECRET_DIR.chmod(0o755)
            (SECRET_DIR / name).chmod(0o644)
    missing = [name for name, value in tokens.items() if not value]
    print('Scrape credential files updated; secret values hidden.')
    if missing:
        print('Waiting for team credentials: ' + ', '.join(missing))
    if token and not env.get('OBS_METRICS_JWT'):
        print(f'Generated metrics JWT expires in {ttl // 3600}h; rerun credentials to renew.')


def compose_args(profile='observability', with_dependencies=False):
    if not shutil.which('docker'):
        raise ValueError('Docker CLI is unavailable. Start Docker Engine in WSL or Docker Desktop.')
    command = ['docker', 'compose', '--progress', 'quiet']
    if with_dependencies:
        command += ['--env-file', str(ROOT / '.env'), '-f', str(ROOT / 'docker-compose.models.yml'), '-f', str(CORE_COMPOSE)]
    return command + ['--env-file', str(ENV), '-f', str(COMPOSE), '--profile', profile]


def run(command, **kwargs):
    subprocess.run(command, cwd=ROOT, check=True, **kwargs)


def validate(promtool=None):
    # Optional PyYAML is solely for validating Compose/provisioning structure.
    local_tools = ROOT / '.work/python-tools'
    if local_tools.exists():
        sys.path.insert(0, str(local_tools))
    try:
        import yaml
    except ImportError as exc:
        raise ValueError('Install validation dependency: python -m pip install -r observability/requirements-dev.txt') from exc
    files = [COMPOSE, CORE_COMPOSE, *sorted((ROOT / 'observability').rglob('*.yaml')),
             *sorted((ROOT / 'observability').rglob('*.yml')),
             ROOT / 'tests/observability/slo.test.yaml']
    for path in files:
        yaml.safe_load(path.read_text(encoding='utf-8'))
    dashboard = json.loads((ROOT / 'observability/grafana/dashboards/day28.json').read_text(encoding='utf-8'))
    print(f'Parsed {len(files)} YAML files and Grafana dashboard ({len(dashboard["panels"])} panels).')
    run([sys.executable, '-m', 'unittest', 'discover', '-s', 'tests/observability', '-p', 'test_*.py'])
    tool = promtool or shutil.which('promtool')
    local = ROOT / '.work/tools' / ('promtool.exe' if os.name == 'nt' else 'promtool')
    if not tool and local.exists():
        tool = str(local)
    if tool:
        run([tool, 'check', 'rules', 'observability/prometheus/rules/slo.yaml'])
        run([tool, 'test', 'rules', 'tests/observability/slo.test.yaml'])
        # Promtool must resolve container paths locally without altering tracked config.
        config = yaml.safe_load((ROOT / 'observability/prometheus/prometheus.yml').read_text())
        config['rule_files'] = [str(ROOT / 'observability/prometheus/rules/slo.yaml')]
        temp_dir = ROOT / '.work/observability/validation'
        temp_dir.mkdir(parents=True, exist_ok=True)
        dummy = temp_dir / 'dummy-token'
        dummy.write_text('validation-only\n')
        for job in config['scrape_configs']:
            if 'authorization' in job:
                job['authorization']['credentials_file'] = str(dummy)
            for header in job.get('http_headers', {}).values():
                header['files'] = [str(dummy)]
        local_config = temp_dir / 'prometheus.yml'
        local_config.write_text(yaml.safe_dump(config), encoding='utf-8')
        run([tool, 'check', 'config', str(local_config)])
        # Parse every dashboard query too; this catches typos in PromQL.
        query_rules = {'groups': [{'name': 'dashboard-check', 'rules': [
            {'record': f'day28:dashboard_check_{panel["id"]}_{index}', 'expr': target['expr']}
            for panel in dashboard['panels'] for index, target in enumerate(panel.get('targets', []))]}]}
        query_file = temp_dir / 'dashboard-queries.yaml'
        query_file.write_text(yaml.safe_dump(query_rules), encoding='utf-8')
        run([tool, 'check', 'rules', str(query_file)])
    else:
        raise ValueError('Static checks passed, but promtool is missing. Run with --promtool PATH or use the documented Docker commands.')
    standalone = ROOT / '.work/tools' / ('docker-compose.exe' if os.name == 'nt' else 'docker-compose')
    if ENV.exists() and (shutil.which('docker') or standalone.exists()):
        for profile in ['metrics', 'observability']:
            command = (compose_args(profile) if shutil.which('docker') else
                       [str(standalone), '--env-file', str(ENV), '-f', str(COMPOSE), '--profile', profile])
            run(command + ['config', '--quiet'])
        print('Docker Compose configuration valid for both profiles.')
    else:
        print('Docker Compose validation skipped: Compose CLI or local env is unavailable.')
    print('Container startup and live CP6 metrics/traces are not verified by these configuration checks.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['init', 'prepare', 'credentials', 'validate', 'up', 'status', 'stop', 'verify', 'smoke', 'alert-test', 'pipeline-alert-test', 'application-probes'])
    parser.add_argument('--full', action='store_true', help='Start all 6 containers; requires shared Postgres/MinIO.')
    parser.add_argument('--promtool', help='Path to a local promtool executable')
    parser.add_argument('--with-dependencies', action='store_true', help='Provision the local shared Postgres/MinIO prerequisites.')
    args = parser.parse_args()
    if args.command == 'init':
        init()
    elif args.command == 'prepare':
        prepare()
    elif args.command == 'credentials':
        credentials()
    elif args.command == 'validate':
        validate(args.promtool)
    elif args.command in {'verify', 'smoke', 'alert-test', 'pipeline-alert-test', 'application-probes'}:
        from observability_probe import verify, smoke, alert_test, pipeline_alert_test, application_probes
        if args.command == 'verify':
            verify(ROOT, settings())
        elif args.command == 'smoke':
            smoke(ROOT, settings())
        elif args.command == 'alert-test':
            alert_test(ROOT, settings())
        elif args.command == 'pipeline-alert-test':
            pipeline_alert_test(ROOT, settings())
        else:
            application_probes(ROOT, settings())
    else:
        if not ENV.exists():
            raise ValueError('Run python scripts/observability.py init first.')
        if args.command == 'up':
            if args.with_dependencies:
                if not args.full:
                    raise ValueError('--with-dependencies requires --full.')
                prepare()
            env = settings()
            required = ['GRAFANA_ADMIN_PASSWORD']
            if args.full:
                required += ['LANGFUSE_DATABASE_URL', 'LANGFUSE_S3_ACCESS_KEY_ID', 'LANGFUSE_S3_SECRET_ACCESS_KEY',
                             'CLICKHOUSE_PASSWORD', 'REDIS_PASSWORD', 'LANGFUSE_SALT', 'LANGFUSE_ENCRYPTION_KEY',
                             'LANGFUSE_NEXTAUTH_SECRET', 'LANGFUSE_PUBLIC_KEY', 'LANGFUSE_SECRET_KEY',
                             'LANGFUSE_INIT_USER_PASSWORD']
            missing = [key for key in required if not env.get(key)]
            if missing:
                raise ValueError('Missing settings: ' + ', '.join(missing) + '. Edit .observability.env; see observability/README.md.')
            credentials()
            command = compose_args('observability' if args.full else 'metrics', args.with_dependencies)
            run(command + ['config', '--quiet'])
            if args.with_dependencies:
                run(command + ['up', '-d', '--wait', '--wait-timeout', '180', 'postgres', 'minio'])
                run(command + ['run', '--rm', '--no-deps', 'observability-db-init'])
                run(command + ['exec', '-T', 'minio', 'mc', 'mb', '--ignore-existing',
                               'bootstrap/lake', 'bootstrap/artifacts', 'bootstrap/langfuse'])
            services = ['prometheus', 'grafana']
            if args.full:
                services += ['clickhouse', 'redis', 'langfuse-web', 'langfuse-worker']
            run(command + ['up', '-d', '--wait', '--wait-timeout', '300', *services])
            # Rules are bind-mounted; an unchanged container still needs a reload.
            run(command + ['kill', '--signal', 'SIGHUP', 'prometheus'])
        elif args.command == 'status':
            run(compose_args() + ['ps', '-a'])
        elif args.command == 'stop':
            # Stop only these 6 services; never stop/delete shared team services or volumes.
            run(compose_args() + ['stop', 'prometheus', 'grafana', 'langfuse-web', 'langfuse-worker', 'clickhouse', 'redis'])


if __name__ == '__main__':
    try:
        main()
    except (ValueError, subprocess.CalledProcessError) as error:
        print(f'ERROR: {error}', file=sys.stderr)
        sys.exit(1)
