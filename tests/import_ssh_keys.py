"""Restore CE account public keys and test the native Git/SSH authorization path."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import os
from pathlib import Path
import tempfile

import smoke


def write_snapshot(snapshot, rows):
    # Match the public export schema and keep even the intermediate file owner-only.
    fields = {'id', 'user_id', 'title', 'key', 'fingerprint_sha256', 'usage_type', 'type',
              'created_at', 'expires_at', 'last_used_at', 'state', 'user_type', 'external',
              'isolated_organization'}
    for row in rows:
        key = row.get('key')
        if row.keys() - fields or (key is not None and (
                not key.startswith(('ssh-', 'ecdsa-', 'sk-')) or len(key.splitlines()) != 1)):
            raise ValueError('expected a public SSH key export')
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=snapshot.parent, delete=False) as out:
        for row in rows:
            json.dump(row, out)
            out.write('\n')
    os.replace(out.name, snapshot)


def exercise(root, account_snapshot, fixture):
    account, = [json.loads(line) for line in account_snapshot.read_text().splitlines()]
    source = [json.loads(line) for line in (fixture / 'source.ndjson').read_text().splitlines()]
    ids = json.loads((fixture / 'ids.json').read_text())
    by_id = {key['id']: key for key in source}
    auth_key, signing_key = by_id[ids['auth']], by_id[ids['sign']]
    assert auth_key['user_id'] == signing_key['user_id'] == account['id']
    assert auth_key['usage_type'] == 1 and signing_key['usage_type'] == 2
    assert auth_key['expires_at'] and signing_key['expires_at']
    env = os.environ.copy()
    live, restored = root / 'live', root / 'restored'
    live.mkdir()
    restored.mkdir()
    snapshot = root / 'keys.ndjson'

    def cli(*args, check=True):
        return smoke.run(smoke.BINARY, *args, env=env, check=check)

    def sql_count(table):
        return int(smoke.run('psql', '-XqAt', env['DATABASE_URL'], '-c', f'SELECT count(*) FROM {table}',
                             env=env).stdout.strip())

    def import_keys(check=True):
        return cli('import-ssh-keys', '--source-instance', 'ce-lab', '--source', snapshot, check=check)

    def response(base, path, credential, verb='GET', data=None, status=200):
        code, content = smoke.api(base, path, credential, verb, data)
        assert code == status, (path, code)
        return json.loads(content) if content else None

    def pinned_host(where):
        public = smoke.run('ssh-keygen', '-y', '-f', where / 'repos/.forge-ssh-host-key', env=env).stdout
        (root / 'known-hosts').write_bytes(b'forge-test ' + public)

    def git_access(key, remote):
        settings = smoke.ssh_context(root, env, key)
        return smoke.git(settings, 'ls-remote', '--heads', remote, check=False)

    expired = root / 'expired-key'
    smoke.run('ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', expired, env=env)
    expired_public = expired.with_suffix('.pub')
    fingerprint = smoke.run('ssh-keygen', '-E', 'sha256', '-lf', expired_public, env=env).stdout.decode().split()[1]
    next_id = max(by_id) + 100
    expired_key = auth_key | {'id': next_id, 'title': 'Previously expired CE key',
                             'key': expired_public.read_text(), 'fingerprint_sha256': fingerprint.removeprefix('SHA256:'),
                             'expires_at': '2000-01-01T00:00:00Z'}
    restricted = [auth_key | {'id': next_id + 1, 'type': 'DeployKey', 'key': None},
                  auth_key | {'id': next_id + 2, 'isolated_organization': True},
                  auth_key | {'id': next_id + 3, 'state': 'blocked'}]

    with smoke.cluster(live, env) as dsn:
        env['DATABASE_URL'] = dsn
        owner = smoke.auth('owner', cli('create-user', 'owner').stdout.decode().strip())
        write_snapshot(snapshot, source)
        assert import_keys(check=False).returncode != 0 and sql_count('ssh_keys') == 0
        cli('import-accounts', '--source-instance', 'ce-lab', '--source', account_snapshot)
        username = account['username']
        credentials = smoke.auth(username, cli('rotate-token', username).stdout.decode().strip())

        write_snapshot(snapshot, [auth_key, signing_key | {'fingerprint_sha256': 'incorrect'}])
        assert import_keys(check=False).returncode != 0 and sql_count('ssh_keys') == 0
        write_snapshot(snapshot, source + [expired_key] + restricted)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(lambda _: import_keys(), range(2))
        assert sum(b'3 imported' in outcome.stderr for outcome in (first, second)) == 1
        assert all(b'3 restricted' in outcome.stderr for outcome in (first, second))
        assert sql_count('ssh_keys') == 3 and sql_count('gitlab_ssh_key_imports') == 3

        with smoke.application(live, env) as base:
            project = response(base, '/api/v4/projects', owner, 'POST',
                               {'name': 'key-migration', 'visibility': 'private', 'initialize_with_readme': True}, 201)
            remote = project['ssh_url_to_repo']
            pinned_host(live)
            assert git_access(fixture / 'auth', remote).returncode != 0
            user = response(base, '/api/v4/user', credentials)
            response(base, f"/api/v4/projects/{project['id']}/members", owner, 'POST',
                     {'user_id': user['id'], 'access_level': 20}, 201)
            accessed = git_access(fixture / 'auth', remote)
            assert accessed.returncode == 0 and b'refs/heads/' in accessed.stdout
            assert git_access(fixture / 'sign', remote).returncode != 0
            assert git_access(expired, remote).returncode != 0
            native = {key['title']: key for key in response(base, '/api/ssh-keys', credentials)}
            listed = {key['title']: key for key in response(base, '/api/v4/user/keys', credentials)}
            for exported, usage in [(auth_key, 'auth'), (signing_key, 'signing')]:
                key = listed[exported['title']]
                assert key['usage_type'] == usage
                assert 'fingerprint' not in key
                assert native[exported['title']]['fingerprint'] == 'SHA256:' + exported['fingerprint_sha256'].rstrip('=')
                assert key['key'] == ' '.join(exported['key'].split()[:2])
                assert datetime.fromisoformat(key['expires_at']) == datetime.fromisoformat(exported['expires_at'])
                assert datetime.fromisoformat(key['created_at']) == datetime.fromisoformat(exported['created_at'])
            key_id = listed[auth_key['title']]['id']
            response(base, f'/api/v4/user/keys/{key_id}', credentials, 'DELETE', status=204)
            assert b'1 kept removed' in import_keys().stderr
            assert git_access(fixture / 'auth', remote).returncode != 0
        cli('backup', '--repos', live / 'repos', '--destination', root / 'backup')

    with smoke.cluster(restored, env) as dsn:
        env['DATABASE_URL'] = dsn
        cli('restore', '--repos', restored / 'repos', '--source', root / 'backup')
        assert b'1 kept removed' in import_keys().stderr
        with smoke.application(restored, env) as base:
            pinned_host(restored)
            visible = response(base, '/api/v4/projects/owner%2Fkey-migration', credentials)
            assert git_access(fixture / 'auth', visible['ssh_url_to_repo']).returncode != 0
            assert len(response(base, '/api/v4/user/keys', credentials)) == 2
            assert git_access(fixture / 'sign', visible['ssh_url_to_repo']).returncode != 0
            assert git_access(expired, visible['ssh_url_to_repo']).returncode != 0

        # A local block must also stop a key from a still-active source snapshot.
        smoke.run('psql', '-XqAt', env['DATABASE_URL'], '-v', 'ON_ERROR_STOP=1', '-c',
                  "UPDATE accounts SET blocked=true WHERE username IN "
                  "(SELECT username FROM gitlab_account_imports WHERE source_instance='ce-lab')", env=env)
        write_snapshot(snapshot, [auth_key | {'id': next_id + 4}])
        refused = import_keys(check=False)
        assert refused.returncode and b'cannot own credentials' in refused.stderr
        assert sql_count('ssh_keys') == 2 and sql_count('gitlab_ssh_key_imports') == 3

    print('PASS: public key export, native SSH membership, scope and expiry, atomic replay and revocation after restore')


def synthetic(root):
    account = root / 'account.ndjson'
    account.write_text(json.dumps({'id': 7, 'username': 'test-member', 'state': 'active', 'user_type': 0}) + '\n')
    keys = []
    for usage, label in enumerate(('auth', 'sign'), 1):
        path = root / label
        smoke.run('ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', '', '-f', path)
        public = path.with_suffix('.pub')
        digest = smoke.run('ssh-keygen', '-E', 'sha256', '-lf', public).stdout.decode().split()[1]
        keys.append({'id': usage, 'user_id': 7, 'state': 'active', 'title': label,
                     'key': public.read_text(), 'fingerprint_sha256': digest.removeprefix('SHA256:'),
                     'usage_type': usage, 'created_at': '2020-01-02T03:04:05Z',
                     'expires_at': '2099-01-01T00:00:00Z', 'isolated_organization': False})
    write_snapshot(root / 'source.ndjson', keys)
    (root / 'ids.json').write_text(json.dumps({'auth': 1, 'sign': 2}))
    return account


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--synthetic', action='store_true', help='Generate disposable local public keys')
    parser.add_argument('--accounts', type=Path)
    parser.add_argument('--fixture', type=Path)
    arguments = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='forge-key-import-') as directory:
        root = Path(directory)
        if arguments.synthetic and not (arguments.accounts or arguments.fixture):
            exercise(root, synthetic(root), root)
        elif not arguments.synthetic and arguments.accounts and arguments.fixture:
            exercise(root, arguments.accounts, arguments.fixture)
        else:
            parser.error('specify --synthetic or both --accounts and --fixture')
