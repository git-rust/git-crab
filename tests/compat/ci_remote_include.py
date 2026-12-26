"""Compare remote YAML includes on a disposable GitLab CE or Forge project."""
import argparse
from base64 import b64encode
from contextlib import ExitStack, contextmanager, suppress
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import ssl
import subprocess
import tempfile
from threading import Thread
from urllib.parse import quote, urlsplit
from uuid import uuid4

from ci_deployments import wait_for
from ci_rules import run_job
from run import PIN, api, git, server, smoke

MARKER = b'remote-include-runner-verified'


@contextmanager
def http_fixture(bind, host, tls=None):
    routes, requests = {}, []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, 'Authorization' in self.headers, 'Cookie' in self.headers))
            status, headers, body = routes.get(self.path, (404, {}, b''))
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            with suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(body)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer((bind, 0), Handler) as http:
        if tls:
            http.socket = tls.wrap_socket(http.socket, server_side=True)
        thread = Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            scheme = 'https' if tls else 'http'
            yield f'{scheme}://{host}:{http.server_port}', routes, requests
        finally:
            http.shutdown()
            thread.join()


def certificate(root, name):
    crt = root / f'{name}.crt'
    key = root / f'{name}.key'
    subprocess.run(['openssl', 'req', '-batch', '-x509', '-nodes', '-days', '1',
                    '-newkey', 'rsa:2048', '-keyout', key, '-out', crt,
                    '-subj', '/CN=localhost', '-addext', 'subjectAltName=DNS:localhost,IP:127.0.0.1'],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(crt, key)
    return crt, tls


@contextmanager
def ce_allowlist(container, origin):
    if not container:
        yield
        return
    address = urlsplit(origin).netloc
    command = ['docker', 'exec', container, '/opt/gitlab/bin/gitlab-rails', 'runner']

    def run(action):
        script = (
            f'entry = {json.dumps(address)}; '
            'settings = ApplicationSetting.current; '
            'changes = settings.with_lock do; list = settings.outbound_local_requests_whitelist; '
            f'{action}; end; puts changes ? "added" : "unchanged";'
        )
        return subprocess.check_output([*command, script], text=True, timeout=90).strip()

    added = run('next false if list.include?(entry); settings.update!(outbound_local_requests_whitelist: list + [entry]); true')
    assert added in ('added', 'unchanged'), added
    try:
        yield
    finally:
        if added == 'added':
            run('settings.update!(outbound_local_requests_whitelist: list - [entry]); true')


def exercise(root, env, base, username, token, args, fixture, blocked_fixture, tls=()):
    origin, routes, requests = fixture
    blocked, blocked_routes, blocked_requests = blocked_fixture
    label = 'remote-yaml-' + uuid4().hex[:8]
    yaml = 'leaf:\n  script: echo ' + MARKER.decode() + '\n'
    nested = f"include: '{origin}/leaf.yml'\nparent:\n  script: echo {MARKER.decode()}\n"

    def response(text):
        return 200, {'Content-Type': 'text/plain; charset=utf-8'}, text.encode()

    routes['/entry.yml'] = response(nested)
    routes['/leaf.yml'] = response(yaml)
    routes['/redirect.yml'] = (302, {'Location': '/leaf.yml'}, b'')
    routes['/blocked.yml'] = (302, {'Location': blocked + '/leaf.yml'}, b'')
    routes['/large.yml'] = response('#' * (300 * 1024) + '\n' + yaml)
    blocked_routes['/leaf.yml'] = response(yaml)
    integrity = 'sha256-' + b64encode(sha256(nested.encode()).digest()).decode()

    def call(path, method='GET', data=None, expected=200):
        status, body = api(base, token, path, method, data)
        assert status == expected, (method, path, status, expected)
        return body

    project = call('/projects', 'POST', {
        'name': label, 'visibility': 'private', 'initialize_with_readme': True,
        'ci_pipeline_variables_minimum_override_role': 'maintainer',
    }, 201)
    library = None
    try:
        library = call('/projects', 'POST', {'name': label + '-private', 'visibility': 'private',
                                            'initialize_with_readme': True}, 201)
        project_id = project['id']
        scope = f'/projects/{project_id}'
        location, checksum = origin + '/entry.yml', integrity
        trigger = {'ref': label}
        expected_jobs = {'root', 'parent', 'leaf'}
        if args.location_variables:
            location = '$QA_REMOTE_YAML'
            checksum = '$QA_REMOTE_INTEGRITY'
            for key, value in {
                'QA_REMOTE_YAML': origin + '/entry.yml',
                'QA_REMOTE_INTEGRITY': integrity,
                'QA_REMOTE_NESTED': origin + '/nested-variable-leaf.yml',
            }.items():
                call(scope + '/variables', 'POST', {'key': key, 'value': value}, 201)
            changed = nested.replace('\nparent:', '\napi_parent:')
            routes['/api.yml'] = response(changed)
            routes['/nested-variable.yml'] = response("include: '$QA_REMOTE_NESTED'\n" + yaml)
            routes['/nested-variable-leaf.yml'] = response(yaml)
            trigger['variables'] = [
                {'key': 'QA_REMOTE_YAML', 'value': origin + '/api.yml'},
                {'key': 'QA_REMOTE_INTEGRITY', 'value': 'sha256-' + b64encode(sha256(changed.encode()).digest()).decode()},
            ]
            expected_jobs = {'root', 'api_parent', 'leaf'}
        work = root / 'repo'
        smoke.git(env, 'init', '-b', label, work)
        config = f'''
default:
  tags: [{label}]
workflow:
  rules:
    - if: '$CI_PIPELINE_SOURCE == "api"'
include:
  - remote: '{location}'
    integrity: '{checksum}'
root:
  script: echo {MARKER.decode()}
'''

        def lint(text):
            return call(scope + '/ci/lint', 'POST', {'content': text, 'include_jobs': True})

        result = lint(config)
        assert result['valid'], result['errors']
        assert set(job['name'] for job in result['jobs']) == {'root', 'parent', 'leaf'}
        includes = {entry['location']: entry for entry in result['includes']}
        assert set(includes) == {origin + '/entry.yml', origin + '/leaf.yml'}
        assert all(entry['type'] == 'remote' and entry['raw'] == location and entry['blob'] is None
                   for location, entry in includes.items()), includes
        assert includes[origin + '/entry.yml']['context_project'] == project['path_with_namespace']
        assert includes[origin + '/leaf.yml']['context_project'] is None
        assert includes[origin + '/leaf.yml']['context_sha'] is None

        assert lint(f"include: '{origin}/redirect.yml'\n")['valid']
        wrong = lint(config.replace(checksum, 'sha256-' + b64encode(bytes(32)).decode()))
        assert not wrong['valid'] and 'failed integrity check' in wrong['errors'][0]
        missing = lint(f"include: '{origin}/missing.yml'\n")
        assert not missing['valid'] and '404' in missing['errors'][0]
        assert not lint(f"include: '{blocked}/leaf.yml'\n")['valid']
        assert not lint(f"include: '{origin}/blocked.yml'\n")['valid']
        assert not blocked_requests, blocked_requests

        entry = f"include:\n  project: '{library['path_with_namespace']}'\n  file: '/private.yml'\n"
        lib_scope = f"/projects/{library['id']}"
        call(lib_scope + '/repository/files/' + quote('private.yml', safe=''), 'POST',
             {'branch': library['default_branch'], 'content': yaml, 'commit_message': 'Private YAML fixture'}, 201)
        routes['/private-context.yml'] = response(entry)
        identity = "include:\n" + f"  - project: '{library['path_with_namespace']}'\n    file: '/private.yml'\n"
        assert lint(identity)['valid']
        private = lint(identity + f"  - remote: '{origin}/private-context.yml'\n")
        assert not private['valid'] and private['errors'], private
        if args.location_variables:
            shorthand = lint("include: '$QA_REMOTE_YAML'\n")
            assert shorthand['valid'] and len(shorthand['includes']) == 2, shorthand['errors']
            assert {entry['location'] for entry in shorthand['includes']} == {
                origin + '/entry.yml', origin + '/leaf.yml',
            }
            nested_variables = lint(f"include: '{origin}/nested-variable.yml'\n")
            assert not nested_variables['valid'] and nested_variables['errors']
            assert not any(path == '/nested-variable-leaf.yml' for path, _, _ in requests)

        (work / '.gitlab-ci.yml').write_text(config)
        smoke.git(env, 'add', '.gitlab-ci.yml', cwd=work)
        smoke.git(env, '-c', 'user.name=Remote Include QA', '-c', 'user.email=ci@example.invalid',
                  'commit', '-m', 'Exercise remote YAML with integrity', cwd=work)
        remote = base + '/' + project['path_with_namespace'] + '.git'
        smoke.git(env, 'push', remote, 'HEAD:refs/heads/' + label, cwd=work,
                  credentials=smoke.auth(username, token))
        sha = git(work, 'rev-parse', 'HEAD')

        def branch_ready():
            status, branch = api(base, token, scope + '/repository/branches/' + label)
            return status == 200 and branch['commit']['id'] == sha

        wait_for(branch_ready, 'remote include fixture branch not visible after Git push')
        status, received = smoke.api(base, '/api/v4' + scope + '/pipeline', 'Bearer ' + token, 'POST', trigger)
        assert status == 201, (status, received.decode(errors='replace').replace(token, '[redacted]'))
        pipeline = json.loads(received)
        assert pipeline['source'] == 'api'
        run_job(root, env, base, token, project_id, label, label, args.runner,
                expected_jobs, trace_marker=MARKER, pipeline_source='api')
        assert not any(auth or cookie for _, auth, cookie in requests), requests
        evidence = {}
        if not args.base:
            too_large = lint(f"include: '{origin}/large.yml'\n")
            assert not too_large['valid'] and 'size limit' in too_large['errors'][0]
            evidence['per_file_limit'] = True
            for fixture, expected in zip(tls, (True, False), strict=True):
                target, routes, _ = fixture
                routes['/leaf.yml'] = response(yaml)
                received = lint(f"include: '{target}/leaf.yml'\n")
                assert received['valid'] == expected, received['errors']
            evidence['tls_checks_certificate_chain_and_accepts_explicit_ca'] = True
        report = {
            'remote_and_nested_include_metadata_and_jobs_match': True,
            'sha256_integrity_validates_exact_remote_bytes': True,
            'redirect_and_404_behave_like_ce': True,
            'redirect_to_disallowed_private_origin_is_blocked': True,
            'nested_remote_cannot_inherit_private_project_access': True,
            'no_git_credentials_sent_to_remote_yaml_host': True,
            'official_runner_executes_jobs_from_remote_root_and_nested_yaml': True,
        }
        if args.location_variables:
            report.update(project_variables_expand_the_remote_location_integrity_and_shorthand=True,
                          api_overrides_change_the_address_digest_and_executed_jobs=True,
                          nested_remote_does_not_inherit_project_variables=True)
        if evidence:
            report['forge_only'] = evidence
        return report
    finally:
        if args.base:
            call(f"/projects/{project['id']}", 'DELETE', expected=202)
            if library:
                call(f"/projects/{library['id']}", 'DELETE', expected=202)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base')
    parser.add_argument('--ce-container')
    parser.add_argument('--fixture-host', default='127.0.0.1', help='private IPv4 reachable from this CE container')
    parser.add_argument('--location-variables', action='store_true', help='Exercise variables in remote URLs and integrity')
    parser.add_argument('--runner', type=Path, required=True)
    parser.add_argument('--upstream', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.base and (not args.ce_container or urlsplit(args.base).hostname != '127.0.0.1'):
        parser.error('stock CE must be a local instance with --ce-container')
    if not ipaddress.IPv4Address(args.fixture_host).is_private:
        parser.error('use a private IPv4 address for the disposable HTTP fixture')
    if git(args.upstream, 'rev-parse', 'HEAD') != PIN:
        raise SystemExit('Expected GitLab CE at the pinned revision')
    hostname = 'localhost' if not args.base and args.fixture_host == '127.0.0.1' else args.fixture_host
    with ExitStack() as stack:
        fixture = stack.enter_context(http_fixture(args.fixture_host, hostname))
        blocked = stack.enter_context(http_fixture(args.fixture_host, hostname))
        stack.enter_context(ce_allowlist(args.ce_container, fixture[0]))
        root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='ci-remote-include-')))
        env = os.environ.copy()
        origins = [fixture[0]]
        secure = []
        if not args.base:
            for name in ('trusted', 'untrusted'):
                crt, tls = certificate(root, name)
                endpoint = stack.enter_context(http_fixture('127.0.0.1', 'localhost', tls))
                secure.append(endpoint)
                origins.append(endpoint[0])
                if name == 'trusted':
                    env['FORGE_CI_REMOTE_INCLUDE_CA_FILE'] = str(crt)
        env['FORGE_CI_REMOTE_INCLUDE_LOCAL_ORIGINS'] = ','.join(origins)
        base, username, token = stack.enter_context(server(root, env, args.base))
        report = exercise(root, env, base, username, token, args, fixture, blocked, secure)
    args.output.write_text(json.dumps(report, indent=2) + '\n')
    print('PASS: Git, remote include metadata, integrity and official Runner')
