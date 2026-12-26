"""Private hosted-runner rehearsal with no external targets or supplied credentials."""
from contextlib import contextmanager
from enum import Enum
from functools import partial
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import sys
import tempfile
from urllib.error import URLError

import registry_checkpoint as checkpoint
from registry_client import Client, SERVICE, check, check_token

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tests/compat'))
from registry_auth import ISSUER, api, credentials, http, registry_config, smoke

ORIGIN = 'https://127.0.0.1:18443'
PROJECT = 'owner/demo'
ROLES = ('owner', 'developer', 'reporter', 'revoked', 'outsider')


class Phase(Enum):
    START = 'preflight'
    CLUSTER = 'project database'
    ACCOUNTS = 'project accounts'
    FIXTURE = 'Git fixture'
    PLAN = 'repository preview'
    IMPORT = 'pinned repository import'
    VERIFY = 'published repository verification'
    ENABLED = 'enabled cleanup rejection'
    POLICY = 'disabled policy and Registry inventory import'
    MEMBERS = 'project membership and revocation'
    PUBLISH = 'publish'
    CAPTURE = 'frozen Registry capture'
    DAMAGE = 'wrong store and missing layer controls'
    MISSING = 'missing-layer'
    REGISTRY = 'registry'
    BACKUP = 'offline native backup'
    RESTORE = 'offline native restore'
    NATIVE = 'native'
    FINAL = 'final integrity'


phase = Phase.START


def checking(step):
    global phase
    check(isinstance(step, Phase))
    phase = step
    print('Checking ' + step.value, flush=True)


def diagnostic(error):
    # Only use the fixed step and the call site in this file. Commands and
    # exception messages may contain credentials, paths or private logs.
    trace = error.__traceback__
    caller, line = 'main', 0
    while trace:
        code = trace.tb_frame.f_code
        if code.co_filename == __file__ and code.co_name.isidentifier():
            caller, line = code.co_name, trace.tb_lineno
        trace = trace.tb_next
    return (f'Registry rehearsal failed during {phase.value} at registry_lab.py '
            f'line {line} ({caller}). Private diagnostics withheld.')


def fingerprint(path):
    with path.open('rb') as data:
        return hashlib.file_digest(data, 'sha256').hexdigest()


def setup(root, env, seed, identity):
    # Keep the actual caller in the traceback instead of a common Python wrapper.
    run = partial(smoke.run, smoke.BINARY, env=env)
    checking(Phase.ACCOUNTS)
    users = {}
    for name in ROLES:
        token = run('create-user', name).stdout.decode().strip()
        users[name] = {'username': name, 'token': token}
    checking(Phase.FIXTURE)
    git = root / 'fixture'
    smoke.git(env, 'init', '-b', 'main', git)
    smoke.git(env, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
              'commit', '--allow-empty', '-m', 'Registry fixture', cwd=git)
    smoke.git(env, 'clone', '--bare', git, root / 'fixture.git')
    project = ['--owner', 'owner', '--name', 'demo']
    repository = ['import-repository', *project, '--repos', root / 'repos',
                  '--preserve-source-instance', identity.source_instance, '--preserve-source-project-id', '42']
    source = ['--source', root / 'fixture.git']
    checking(Phase.PLAN)
    plan = json.loads(run(*repository, *source, '--dry-run').stdout)
    pin = plan['snapshot_sha256']
    check(plan['action'] == 'create' and plan['project'] == PROJECT and plan['project_id'] == 42
          and plan['source_instance'] == identity.source_instance and plan['default_branch'] == 'main'
          and plan['refs'] == 1 and re.fullmatch('[a-f0-9]{64}', pin))
    checking(Phase.IMPORT)
    run(*repository, *source, '--expect-snapshot', pin)
    checking(Phase.VERIFY)
    verified = json.loads(run(*repository, '--verify-target', '--expect-snapshot', pin).stdout)
    check(verified == plan | {'action': 'verified'})

    checking(Phase.ENABLED)
    policy_dir = root / 'policy'
    policy_dir.mkdir()
    policy = policy_dir / 'container_expiration_policy.ndjson'
    row = {'project_id': 42, 'cadence': '14d', 'enabled': False, 'keep_n': None, 'older_than': None,
           'name_regex': None, 'name_regex_keep': None, 'next_run_at': None}
    command = ['import-project-policies', *project, '--source-project', '42', '--source', policy_dir,
               '--retain-disabled-container-expiration-policy', '--registry-repositories',
               seed / 'registry-repositories.ndjson']
    policy.write_bytes(checkpoint.encode(row | {'enabled': True}) + b'\n')
    blocked = run(*command, check=False)
    check(blocked.returncode and b'enabled container expiration policy cannot be retained' in blocked.stderr)
    checking(Phase.POLICY)
    policy.write_bytes(checkpoint.encode(row) + b'\n')
    result = json.loads(run(*command).stdout)
    check(result['registry_repositories']['inserted'] == 1
          and result['container_expiration_policy']['status'] == 'retained_disabled')
    return users


def members(base, users):
    owner = users['owner']['token']
    path = '/projects/42/members'
    member_ids = {}
    for name, level in [('reporter', 20), ('developer', 30), ('revoked', 20)]:
        code, member = api(base, owner, path, 'POST', {'username': name, 'access_level': level})
        check(code == 201 and member['username'] == name and member['access_level'] == level)
        member_ids[name] = member['id']
    check(api(base, users['revoked']['token'], '/projects/42')[0] == 200)
    # This account never held a pre-revocation bearer. Check fresh grants in both rounds.
    check(api(base, owner, path + '/' + str(member_ids['revoked']), 'DELETE')[0] == 204)
    check(api(base, users['revoked']['token'], '/projects/42')[0] == 404)


def proxy_config(root, base, registry):
    check(all(re.fullmatch(r'http://127\.0\.0\.1:[1-9][0-9]{0,4}', url) for url in (base, registry)))
    return f"""
daemon off;
master_process off;
pid nginx.pid;
error_log stderr error;
events {{}}
http {{
  client_body_temp_path body;
  proxy_temp_path proxy;
  fastcgi_temp_path fastcgi;
  uwsgi_temp_path uwsgi;
  scgi_temp_path scgi;
  log_format proof '$request_method $uri $status';
  access_log {root}/access.log proof;
  server {{
    listen {ORIGIN.removeprefix('https://')} ssl;
    ssl_certificate {root}/tls.crt;
    ssl_certificate_key {root}/tls.key;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Proto https;
    location /v2/ {{ proxy_pass {registry}; }}
    location = /jwt/auth {{ proxy_pass {base}; }}
    location /api/v4/ {{ proxy_pass {base}; }}
    location / {{ return 404; }}
  }}
}}
"""


@contextmanager
def serve(tools, root, storage, base, config, *, populate=False):
    """The source alone supports deleting the synthetic manifest."""
    work = root / 'client'
    work.mkdir()
    client = Client(config, work)
    directory = storage / 'registry'
    directory.mkdir(exist_ok=True)
    file, registry = registry_config(directory, ORIGIN, config['issuer_certificate'])
    settings = file.read_text().replace('http:\n', 'http:\n  relativeurls: true\n')
    if populate:
        settings = settings.replace('storage:\n', 'storage:\n  delete:\n    enabled: true\n')
    file.write_text(settings)
    proxy = root / 'nginx.conf'
    proxy.write_text(proxy_config(root, base, registry))
    log = root / 'registry.log'
    with smoke.process([tools / 'registry', 'serve', file], os.environ, log) as service:
        def challenge():
            try:
                status, headers, _ = http(registry + '/v2/')
                return status == 401 and f'realm="{ORIGIN}/jwt/auth"' in headers['WWW-Authenticate']
            except URLError:
                return False
        smoke.wait_for(challenge, service, log)
        log = root / 'proxy.log'
        with smoke.process([tools / 'usr/sbin/nginx', '-e', 'stderr', '-p', root, '-c', proxy],
                           os.environ, log) as proxy_service:
            def ready():
                try:
                    client.request('/v2/', None, (401,))
                    return True
                except URLError:
                    return False
            smoke.wait_for(ready, proxy_service, log)
            yield client


def populate(client, seed, metadata):
    """Publish to an empty real Registry, move latest and delete a real revision."""
    spec = metadata['distribution']
    path = spec['path']
    ref = spec['tags']['latest']
    layer = checkpoint.load(checkpoint.blob(seed, ref))['layers'][0]['digest']
    data = checkpoint.content(seed, layer)
    manifest_path = '/v2/' + path + '/manifests/'
    auth = client.grant('reporter', path, ['pull'])
    for tag, revision in [('stable', 'stable'), ('latest', 'stable'), ('latest', 'latest'), ('deleted', 'deleted')]:
        config, manifest = checkpoint.image(revision, data, checkpoint.digest(gzip.decompress(data)))
        expected = spec['deleted'] if revision == 'deleted' else spec['tags'][revision]
        check(checkpoint.digest(manifest) == expected)
        directory = client.work / revision
        if not directory.exists():
            directory.mkdir()
            (directory / 'version').write_bytes(b'Directory Transport Version: 1.1\n')
            (directory / 'manifest.json').write_bytes(manifest)
            for blob in (data, config):
                (directory / checkpoint.sha(blob)).write_bytes(blob)
        client.copy(path + ':' + tag, directory, push=True)
        _, raw = client.request(manifest_path + tag, auth, (200,))
        check(checkpoint.digest(raw) == expected)
    _, body = client.request('/jwt/auth?service=' + SERVICE + '&scope=repository:' + path + ':pull,push,delete',
                             'Basic ' + client.auth['owner'], (200,))
    token = json.loads(body)['token']
    check_token(token, client.signer, ISSUER, 'owner', path, ['delete', 'pull', 'push'])
    client.request(manifest_path + spec['deleted'], 'Bearer ' + token, (202,), 'DELETE')
    client.request(manifest_path + spec['deleted'], auth, (404,))
    return layer


def capture(source, seed, identity):
    # Only the expected Rails inventory and fixture metadata come from the offline seed.
    # Take the entire object tree, historical tag links and live revisions from Distribution.
    for name in ('metadata.json', 'registry-repositories.ndjson', 'blob-store.json'):
        checkpoint.write(source / name, checkpoint.read(seed / name))
    receipt = checkpoint.encode({'format_version': 1, 'identity': vars(identity),
                                 'metadata_sha256': checkpoint.sha(checkpoint.read(source / 'metadata.json')),
                                 'tree_sha256': checkpoint.inventory(source)})
    checkpoint.write(source / 'capture.json', receipt)
    approved = checkpoint.sha(receipt)
    checkpoint.check(source, identity, approved)
    return approved


def missing_layer(client, metadata, layer, log):
    spec = metadata['distribution']
    path = spec['path']
    auth = client.grant('reporter', path, ['pull'])
    _, data = client.request('/v2/' + path + '/tags/list', auth, (200,))
    check(set(json.loads(data)['tags']) == set(spec['tags']))
    for tag in spec['tags']:
        with log.open() as stream:
            stream.seek(0, os.SEEK_END)
            try:
                client.copy(path + ':' + tag, client.work / tag)
            except ValueError:
                # A failed command alone could mean a client setup, TLS or JWT problem.
                proof = stream.read().splitlines()
                check(any(f'{verb} /v2/{path}/blobs/{layer} 404' in proof for verb in ('HEAD', 'GET')))
            else:
                raise ValueError('incomplete pull succeeded')


def damaged_copy(source, identity, approved, damaged, layer):
    checkpoint.restore(source, identity, approved, damaged)
    marker = damaged / 'blob-store.json'
    original = marker.read_bytes()
    marker.write_bytes(checkpoint.encode(vars(identity) | {'blob_store': 'foreign'}))
    try:
        checkpoint.check(damaged, identity, approved)
    except checkpoint.Blocked as error:
        check(str(error) == 'wrong_blob_store')
    else:
        raise ValueError('wrong store accepted')
    marker.write_bytes(original)
    checkpoint.blob(damaged, layer).unlink()
    try:
        checkpoint.check(damaged, identity, approved)
    except checkpoint.Blocked as error:
        check(str(error) == 'missing_blob')
    else:
        raise ValueError('missing layer accepted')


def exercise(root, tools, identity):
    seed, source = root / 'seed', root / 'source'
    checkpoint.fixture(seed, identity, PROJECT)
    metadata = checkpoint.load(seed / 'metadata.json')
    source.mkdir()
    key, cert = credentials(root, 'issuer')
    env = dict(os.environ, HOME=str(root), FORGE_REGISTRY_KEY_FILE=key, FORGE_REGISTRY_CERT_FILE=cert,
               FORGE_REGISTRY_ISSUER=ISSUER, FORGE_REGISTRY_PUBLIC_URL=ORIGIN, FORGE_GRAVATAR_ENABLED='false',
               FORGE_SENDMAIL='/bin/false')
    live, backup, restored = root / 'live', root / 'backup', root / 'restored'
    damaged, target = root / 'damaged', root / 'target'
    live.mkdir()
    restored.mkdir()

    def stage(step, storage, base):
        checking(step)
        name = step.value
        work = root / name
        work.mkdir()
        smoke.run('openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-sha256', '-noenc', '-days', '1',
                  '-subj', '/CN=Registry', '-addext', 'subjectAltName=IP:127.0.0.1',
                  '-keyout', work / 'tls.key', '-out', work / 'tls.crt')
        config = {'base': ORIGIN, 'issuer': ISSUER, 'users': users, 'isolated_fixture': True,
                  'ca_certificate': work / 'tls.crt', 'issuer_certificate': cert}
        code, project = api(base, users['owner']['token'], '/projects/42')
        check(code == 200 and project['container_expiration_policy']['enabled'] is False)
        return serve(tools, work, storage, base, config, populate=name == 'publish')

    checking(Phase.CLUSTER)
    with smoke.cluster(live, env) as dsn:
        current = env | {'DATABASE_URL': dsn}
        users = setup(live, current, seed, identity)
        checking(Phase.MEMBERS)
        with smoke.application(live, current) as base:
            members(base, users)
            with stage(Phase.PUBLISH, source, base) as client:
                layer = populate(client, seed, metadata)
                code, rows = api(base, users['owner']['token'], '/projects/42/registry/repositories')
                check(code == 200 and len(rows) == 1 and all(rows[0][key] == metadata['rails'][key]
                                                           for key in ('id', 'project_id', 'name')))
        checking(Phase.CAPTURE)
        approved = capture(source, seed, identity)
        print(json.dumps({'freeze_id': identity.freeze_id, 'capture_sha256': approved}), flush=True)
        checking(Phase.DAMAGE)
        damaged_copy(source, identity, approved, damaged, layer)
        checkpoint.restore(source, identity, approved, target)
        with smoke.application(live, current) as base:
            with stage(Phase.MISSING, damaged, base) as client:
                missing_layer(client, metadata, layer, root / 'missing-layer/access.log')
            with stage(Phase.REGISTRY, target, base) as client:
                client.exercise(metadata, 'registry')
        checking(Phase.BACKUP)
        smoke.run(smoke.BINARY, 'backup', '--repos', live / 'repos', '--destination', backup, env=current)
    # Original PostgreSQL, native service and Registry are all stopped.
    checking(Phase.RESTORE)
    with smoke.cluster(restored, env) as dsn:
        fresh = env | {'DATABASE_URL': dsn}
        smoke.run(smoke.BINARY, 'restore', '--source', backup, '--repos', restored / 'repos', env=fresh)
        with smoke.application(restored, fresh) as base:
            with stage(Phase.NATIVE, target, base) as client:
                client.exercise(metadata, 'native')
    checking(Phase.FINAL)
    checkpoint.check(source, identity, approved)
    return approved


def main(tools, revision, run):
    check(__debug__ and os.getuid() != 0 and socket.if_nameindex() == [(1, 'lo')])
    os.umask(0o077)
    check(re.fullmatch('[a-f0-9]{40}', revision) and re.fullmatch('[0-9]+-[0-9]+', run))
    check(ROOT == Path.cwd() and Path(smoke.BINARY) == ROOT / 'target/debug/forge-server')
    check(smoke.run('git', 'rev-parse', 'HEAD').stdout.decode().strip() == revision)
    check(not smoke.run('git', 'status', '--porcelain').stdout)
    smoke.run('bash', '-ec', 'source tools/e7/registry-service.sh; registry_check_binary',
              env=dict(os.environ, E7_REGISTRY_BIN=str(tools / 'registry')))
    digests = {name: fingerprint(Path(path)) for name, path in
               [('candidate', smoke.BINARY), ('registry', tools / 'registry'), ('skopeo', '/usr/bin/skopeo')]}
    print(json.dumps({'revision': revision, 'sha256': digests}), flush=True)
    identity = checkpoint.Identity('isolated-lab', run, 'synthetic-metadata', 'registry-volume', 'filesystem')
    with tempfile.TemporaryDirectory(prefix='oci-') as work:
        approved = exercise(Path(work), tools, identity)
    check(fingerprint(Path(smoke.BINARY)) == digests['candidate'])
    print(json.dumps({'status': 'passed', 'revision': revision, 'capture_sha256': approved,
                      'freeze_id': run, 'cleanup_paused': True, 'phases': ['registry', 'native'],
                      'blocked': ['enabled_cleanup', 'wrong_blob_store', 'missing_layer', 'reporter_push',
                                  'anonymous_pull', 'outsider_pull', 'revoked_pull']}))


if __name__ == '__main__':
    try:
        main(Path(sys.argv[1]), *sys.argv[2:])
    except Exception as error:
        sys.exit(diagnostic(error))
