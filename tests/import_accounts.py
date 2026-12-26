"""Exercise an account snapshot, membership mapping and Git access through restore."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile

import smoke


def row(id_, username, name, **changes):
    return {'id': id_, 'username': username, 'name': name, 'state': 'active', 'user_type': 0,
            'external': False, 'verified_primary_email': None, **changes}


def write_snapshot(path, accounts):
    path.write_text(''.join(json.dumps(account, ensure_ascii=False) + '\n' for account in accounts))


def exercise(root, source_file, expected_profile=None):
    accounts = [json.loads(line) for line in source_file.read_text().splitlines()]
    assert len(accounts) == 1 and accounts[0]['state'] == 'active' and accounts[0]['user_type'] == 0
    source = accounts[0]
    assert source['verified_primary_email'] is None
    account_id = source['id']
    username = source['username']
    next_id = account_id + 1000
    snapshot = root / 'accounts.ndjson'
    explicit = root / 'existing.tsv'
    members = root / 'project-members.ndjson'
    mapping = root / 'users.tsv'
    explicit.write_text(f'{next_id + 1}\tlocal-alias\n')
    normal = [source, row(next_id + 1, 'source.alias', 'Source alias'),
              row(next_id + 2, 'external-user', 'External user', external=True),
              row(next_id + 3, 'blocked-user', 'Blocked user', state='blocked'),
              row(next_id + 4, 'project-bot', 'Project bot', user_type=6)]
    destination = root / 'live'
    restored = root / 'restored'
    destination.mkdir()
    restored.mkdir()
    env = os.environ.copy()

    def cli(*args, check=True):
        return smoke.run(smoke.BINARY, *args, env=env, check=check)

    def sql(statement):
        return smoke.run('psql', env['DATABASE_URL'], '-XqAt', '-v', 'ON_ERROR_STOP=1', '-c', statement,
                         env=env).stdout.decode().strip()

    def import_accounts(check=True):
        return cli('import-accounts', '--source-instance', 'ce-lab', '--source', snapshot,
                   '--existing', explicit, check=check)

    def verify_profile(base, credentials, reader):
        status, raw = smoke.api(base, '/api/v4/user', credentials)
        assert status == 200
        account = json.loads(raw)
        assert account['name'] == source['name']
        if expected_profile is None:
            return
        status, raw = smoke.api(base, f"/api/v4/users/{account['id']}", reader)
        assert status == 200
        profile = json.loads(raw)
        fields = expected_profile['profile']
        preferences = {'preferred_language', 'private_profile'}
        result = {
            'profile': {field: profile[field] for field in fields},
            'self': {field: account[field] for field in expected_profile['self']},
            'reader_has_account_settings': bool(preferences.intersection(profile)),
            'reader_has_primary_email': 'email' in profile,
        }
        assert expected_profile == result
        assert 'email' not in account, 'the source email was excluded from the snapshot'

    with smoke.cluster(destination, env) as dsn:
        env['DATABASE_URL'] = dsn
        owner_token = cli('create-user', 'owner').stdout.decode().strip()
        owner = smoke.auth('owner', owner_token)
        alias_token = cli('create-user', 'local-alias').stdout.decode().strip()
        write_snapshot(snapshot, [*normal, row(next_id + 5, 'owner', 'Conflicting owner')])
        assert import_accounts(check=False).returncode != 0
        assert sql('SELECT count(*) FROM accounts') == '2'
        assert sql('SELECT count(*) FROM gitlab_account_imports') == '0'

        # A verified address collision is a transactional failure, never an identity match.
        write_snapshot(snapshot, [*normal,
                                  row(next_id + 7, 'first-address', 'Shared Name',
                                      verified_primary_email='shared@example.invalid'),
                                  row(next_id + 8, 'second-address', 'Shared Name',
                                      verified_primary_email='Shared@example.invalid')])
        collision = import_accounts(check=False)
        assert collision.returncode and not collision.stdout
        assert b'example.invalid' not in collision.stderr
        assert sql('SELECT count(*) FROM accounts') == '2'
        assert sql('SELECT count(*) FROM gitlab_account_imports') == '0'

        if expected_profile is not None:
            invalid = row(next_id + 6, 'invalid-profile', 'Invalid website',
                          profile={'website_url': 'javascript:invalid_fixture'})
            write_snapshot(snapshot, [*normal, invalid])
            assert import_accounts(check=False).returncode != 0
            assert sql('SELECT count(*) FROM gitlab_account_imports') == '0'

        write_snapshot(snapshot, normal)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = list(pool.map(lambda _: import_accounts(), range(2)))
        expected = f'{account_id}\t{username}\n{next_id + 1}\tlocal-alias\n{next_id + 2}\texternal-user\n'
        expected += f'{next_id + 3}\tblocked-user\n{next_id + 4}\tproject-bot\n'
        expected = expected.encode()
        assert first.stdout == second.stdout == expected
        assert sum(b'2 provisioned' in result.stderr for result in (first, second)) == 1
        assert sql('SELECT count(*) FROM accounts') == '6'
        assert sql('SELECT count(*) FROM accounts WHERE blocked') == '2'
        assert sql("SELECT external IS TRUE FROM accounts WHERE username='external-user'") == 't'
        assert sql('SELECT count(*) FROM accounts WHERE password_hash IS NOT NULL OR instance_admin') == '0'
        mapping.write_bytes(expected)
        changed = {**source, 'username': 'renamed-at-cutover', 'name': 'Later source name'}
        if expected_profile is not None:
            changed['profile'] = {**source['profile'], 'bio': 'Later profile text'}
        write_snapshot(snapshot, [changed, *normal[1:]])
        assert import_accounts().stdout == expected

        # Refuse to remap a previously imported identity to another native account.
        explicit.write_text(f'{account_id}\towner\n{next_id + 1}\tlocal-alias\n')
        assert import_accounts(check=False).returncode != 0
        explicit.write_text(f'{next_id + 1}\tlocal-alias\n')
        assert sql('SELECT count(*) FROM gitlab_account_imports') == '5'
        # The operator provisions credentials separately after the accounts are associated.
        token = cli('rotate-token', username).stdout.decode().strip()
        credentials = smoke.auth(username, token)
        with smoke.application(destination, env) as base:
            assert smoke.api(base, '/api/v4/user', smoke.auth('local-alias', alias_token))[0] == 200
            verify_profile(base, credentials, owner)
            status, data = smoke.api(base, '/api/v4/projects', owner, 'POST', {
                'name': 'identity-test', 'initialize_with_readme': True,
            })
            assert status == 201
            project = json.loads(data)
            origin = base + '/owner/identity-test.git'
            assert smoke.git(env, 'ls-remote', origin, credentials=credentials, check=False).returncode != 0

            write_snapshot(members, [{'id': 482, 'source_type': 'Project', 'source_id': 20,
                                      'user_id': account_id, 'access_level': 20}])
            cli('import-project-members', '--owner', 'owner', '--name', 'identity-test', '--source-project', '20',
                '--source', members, '--users', mapping)
            tip = smoke.git(env, 'ls-remote', origin, f"refs/heads/{project['default_branch']}",
                            credentials=credentials).stdout.split()[0]
        cli('backup', '--repos', destination / 'repos', '--destination', root / 'backup')

    with smoke.cluster(restored, env) as dsn:
        env['DATABASE_URL'] = dsn
        cli('restore', '--source', root / 'backup', '--repos', restored / 'repos')
        assert import_accounts().stdout == expected
        with smoke.application(restored, env) as base:
            verify_profile(base, credentials, owner)
            recovered = smoke.git(env, 'ls-remote', base + '/owner/identity-test.git',
                                  f"refs/heads/{project['default_branch']}", credentials=credentials).stdout.split()[0]
            assert recovered == tip


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--synthetic', action='store_true', help='Use a disposable local account fixture')
    source.add_argument('--ce-snapshot', type=Path, help='One active lab account exported from GitLab CE')
    parser.add_argument('--expected-profile', type=Path, help='Selected self and reader API fields from that CE profile')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='forge-import-accounts-') as directory:
        expected = json.loads(args.expected_profile.read_text()) if args.expected_profile else None
        if args.synthetic:
            args.ce_snapshot = Path(directory) / 'synthetic.ndjson'
            write_snapshot(args.ce_snapshot, [row(7, 'test-member', 'Test Member')])
        exercise(Path(directory), args.ce_snapshot, expected)
    print('PASS: Account import, username and email collision rollback, concurrent replay, explicit identity claim, membership and restored Git')
