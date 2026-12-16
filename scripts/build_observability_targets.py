"""Build real CP6 service images using small USTAR contexts (including on WSL/NTFS)."""
import argparse
import io
from pathlib import Path
import subprocess
import tarfile

ROOT = Path(__file__).resolve().parents[1]
SERVICES = ['pipeline', 'mcp', 'agent-api', 'sandbox-runner']


def build(service):
    context = io.BytesIO()
    directory = ROOT / 'services' / service
    base = directory if service == 'mcp' else ROOT
    directories = [directory] if service == 'mcp' else [directory, ROOT / 'services/shared']
    with tarfile.open(fileobj=context, mode='w', format=tarfile.USTAR_FORMAT) as archive:
        for source in directories:
            for path in sorted(source.rglob('*')):
                relative = path.relative_to(source)
                if (not path.is_file() or any(part in {'__pycache__', '.venv', 'tests', '.git'} for part in relative.parts)
                        or (path.name != 'Dockerfile' and path.suffix not in {'.py', '.toml', '.txt'})):
                    continue
                archive.add(path, arcname=path.relative_to(base), recursive=False)
    dockerfile = 'Dockerfile' if service == 'mcp' else f'services/{service}/Dockerfile'
    print('Building real source:', service, flush=True)
    subprocess.run(['docker', 'build', '-t', 'vin-day28-' + service,
                    '-f', dockerfile, '-'], input=context.getvalue(), check=True, cwd=ROOT)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('services', nargs='*', metavar='SERVICE', help=', '.join(SERVICES))
    args = parser.parse_args()
    if set(args.services) - set(SERVICES):
        parser.error('Supported services: ' + ', '.join(SERVICES))
    for service in args.services or SERVICES:
        build(service)
