"""Verify the selected Forge executable in a new PostgreSQL cluster and capture its UI."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile

from fixture import empty_profile, prepare, seed


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', required=True, type=Path)
    parser.add_argument('--revision', required=True)
    parser.add_argument('--fixture', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--suite', choices=['core', 'project-tools', 'standalone', 'stock-repository', 'frontend-contracts', 'account-settings'], default='core')
    parser.add_argument('--pages', nargs='+')
    parser.add_argument('--with-journeys', action='store_true')
    parser.add_argument('--controls-only', action='store_true')
    parser.add_argument('--local-origin-only', action='store_true')
    parser.add_argument('--stock-project', action='store_true')
    parser.add_argument('--stock-shell', action='store_true')
    parser.add_argument('--locale', default='en-US')
    args = parser.parse_args()
    here = Path(__file__).resolve().parent
    binary = args.binary.resolve(strict=True)
    os.environ['FORGE_BIN'] = str(binary)
    sys.path.insert(0, str(here.parent))
    import smoke

    env = dict(os.environ)
    manifest = json.loads(args.fixture.read_text())
    is_empty = 'empty_profile' in manifest['ce']
    username = manifest['ce']['empty_profile'] if is_empty else manifest['ce']['path'].split('/')[0]
    if args.with_journeys and is_empty:
        parser.error('the link journeys require a seeded project')
    with tempfile.TemporaryDirectory(prefix='visual-parity-') as tmp:
        root = Path(tmp)
        with smoke.cluster(root, env) as dsn:
            env['DATABASE_URL'] = dsn
            token = smoke.run(binary, 'create-user', username, env=env).stdout.decode().strip()
            password = secrets.token_urlsafe(32)
            subprocess.run([binary, 'set-password', username], input=password + '\n', env=env,
                           text=True, stdout=subprocess.DEVNULL, check=True)
            with smoke.application(root, env, with_process=True) as (base, app):
                config = {'base': base, 'username': username, 'password': password, 'token': token,
                          'no_redirects': args.local_origin_only}
                if is_empty:
                    metadata = empty_profile(config)
                else:
                    repo = root / 'source'
                    repo.mkdir()
                    prepare(repo)
                    metadata = seed(repo, config)
                if metadata != manifest['ce']:
                    raise RuntimeError('candidate fixture differs from CE')
                fixture_file = root / 'fixture.json'
                fixture_file.write_text(json.dumps({'forge': metadata}))
                # Pass credentials over a fresh pipe to each child, outside its
                # arguments, environment and on-disk fixture artifacts.
                credentials = json.dumps(config).encode('utf-8')
                with open(f'/proc/{app.pid}/exe', 'rb') as image:
                    sha = hashlib.file_digest(image, 'sha256').hexdigest()
                with binary.open('rb') as image:
                    if hashlib.file_digest(image, 'sha256').hexdigest() != sha:
                        raise RuntimeError('server is running a different executable')
                capture = subprocess.run([sys.executable, here / 'capture.py', '--side', 'forge', '--revision', args.revision,
                                '--config', '/dev/stdin', '--fixture', fixture_file, '--output', args.output, '--suite', args.suite,
                                '--locale', args.locale,
                                *(['--controls-only'] if args.controls_only else []),
                                *(['--local-origin-only', '--require-pass'] if args.local_origin_only else []),
                                *(['--stock-project'] if args.stock_project else []),
                                *(['--stock-shell'] if args.stock_shell else []),
                                *(['--pages', *args.pages] if args.pages else [])], input=credentials, env=env)
                # Record the running binary and measure requested journeys even when a page
                # comparison fails. A missing manifest or blocked origin stops further browsing.
                manifest_file = args.output / ('controls.json' if args.controls_only else 'capture.json')
                report = json.loads(manifest_file.read_text())
                report['executable_sha256'] = sha
                manifest_file.write_text(json.dumps(report, indent=2, ensure_ascii=False) + '\n')
                if report.get('blocked_origins'):
                    raise RuntimeError('Chromium requested another origin')
                if args.with_journeys:
                    subprocess.run([sys.executable, here / 'journeys.py', '--side', 'forge', '--config', '/dev/stdin',
                                    '--fixture', fixture_file, '--output', args.output / 'journeys.json',
                                    *(['--stock-shell'] if args.stock_shell else []),
                                    *(['--local-origin-only', '--require-pass'] if args.local_origin_only else [])], input=credentials, env=env, check=True)
                capture.check_returncode()
