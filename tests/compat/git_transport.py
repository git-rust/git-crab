"""Compare ordinary Git v2 clone/fetch, receive-pack and nested permissions on CE and Forge."""

import argparse
import asyncio
from contextlib import ExitStack, contextmanager
import json
from pathlib import Path
import shlex
import ssl
from threading import Thread
from urllib.parse import urlsplit
from uuid import uuid4

from ci_deployments import wait_for
from git_stock_ssh import stock_proxy
from run import PIN, api, git as source_git, disposable_server, smoke


@contextmanager
def tls_bridge(root, origin, env):
    certificate, key = root / 'tls.crt', root / 'tls.key'
    smoke.run('openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-sha256', '-noenc',
              '-keyout', key, '-out', certificate, '-days', '1', '-subj', '/CN=127.0.0.1',
              '-addext', 'subjectAltName=IP:127.0.0.1', env=env)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    upstream = urlsplit(origin)
    loop = asyncio.new_event_loop()
    connections = set()

    async def relay(reader, writer):
        try:
            while chunk := await reader.read(65536):
                writer.write(chunk)
                await writer.drain()
        except (ConnectionError, ssl.SSLError):
            return  # The peer disconnected during relay.
        finally:
            writer.close()

    async def connect(reader, writer):
        task = asyncio.current_task()
        connections.add(task)
        try:
            remote_reader, remote_writer = await asyncio.open_connection(upstream.hostname, upstream.port)
            await asyncio.gather(relay(reader, remote_writer), relay(remote_reader, writer))
        finally:
            writer.close()
            connections.discard(task)

    thread = Thread(target=loop.run_forever, daemon=True)
    thread.start()
    listener = asyncio.run_coroutine_threadsafe(
        asyncio.start_server(connect, '127.0.0.1', 0, ssl=context), loop).result(10)

    async def shutdown():
        listener.close()
        await listener.wait_closed()
        pending = tuple(connections)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    try:
        yield f'https://127.0.0.1:{listener.sockets[0].getsockname()[1]}', certificate
    finally:
        asyncio.run_coroutine_threadsafe(shutdown(), loop).result(10)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(10)
        loop.close()


def configure_ssh(args, root, env, base, path, token, cleanup):
    client = root / 'git-client-key'
    smoke.run('ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', client, env=env)
    status, registered = api(base, token, '/user/keys', 'POST', {
        'title': 'git transport fixture ' + path, 'key': client.with_suffix('.pub').read_text(),
    })
    assert status == 201, status
    key_present = True

    def remove_key():
        nonlocal key_present
        if key_present:
            assert api(base, token, '/user/keys/' + str(registered['id']), 'DELETE')[0] == 204
            key_present = False

    cleanup.callback(remove_key)
    if args.base:
        host_key = root / 'lab-host-key'
        smoke.run('ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', host_key, env=env)
        proxy_command = cleanup.enter_context(stock_proxy(args.ce_container, host_key))
        remote = 'ssh://git@forge-test/' + path + '.git'
    else:
        host_key = root / 'repos' / '.forge-ssh-host-key'
        proxy_command = None
        remote = smoke.ssh_url(root).removesuffix('alice/demo.git') + path + '.git'
    host_public = smoke.run('ssh-keygen', '-y', '-f', host_key, env=env).stdout
    (root / 'known-hosts').write_bytes(b'forge-test ' + host_public)
    settings = smoke.ssh_context(root, env, client)
    if proxy_command:
        settings['GIT_SSH_COMMAND'] += ' ' + shlex.join(['-o', 'ProxyCommand=' + proxy_command])
    return remote, settings, remove_key


def exercise(args, root, env, base, owner, token):
    label = 'paired-git-' + uuid4().hex[:8]

    def call(path, method='GET', body=None, expect=200, credential=token):
        status, result = api(base, credential, path, method, body)
        assert status == expect, (method, path, status, expect)
        return result

    def v2_trace(file):
        packets = file.read_bytes()
        return b'version 2' in packets and b'command=fetch' in packets

    def repo_commit(work, filename):
        (work / filename).write_text(filename + '\n')
        smoke.git(env, 'add', filename, cwd=work)
        smoke.git(env, '-c', 'user.name=Protocol QA', '-c', 'user.email=qa@example.test',
                  'commit', '-m', f'Fixture: {filename}', cwd=work)
        return source_git(work, 'rev-parse', 'HEAD')

    with ExitStack() as cleanup:
        peer_token = env['QA_PEER_TOKEN'] if args.base else smoke.run(
            smoke.BINARY, 'create-user', 'peer', env=env).stdout.decode().strip()
        peer = call('/user', credential=peer_token)
        parent = call('/groups', 'POST', {'name': label, 'path': label, 'visibility': 'private'}, 201)
        group = f"/groups/{parent['id']}"
        if args.base:
            cleanup.callback(call, group, 'DELETE', expect=202)
        nested = call('/groups', 'POST', {'name': 'Nested', 'path': 'nested', 'parent_id': parent['id']}, 201)
        project = call('/projects', 'POST', {'name': 'repository', 'namespace_id': nested['id'],
                       'visibility': 'private', 'initialize_with_readme': True, 'default_branch': 'main'}, 201)
        path, scope = project['path_with_namespace'], f"/projects/{project['id']}"
        cleanup.callback(call, scope, 'DELETE', expect=202)
        assert path == label + '/nested/repository'
        member = group + '/members/' + str(peer['id'])
        tls, cert = cleanup.enter_context(tls_bridge(root, base, env))
        tls_url = tls + '/' + path + '.git'
        owner_auth = smoke.auth(owner, token)
        peer_auth = smoke.auth(peer['username'], peer_token)

        def https(*commands, credential=owner_auth, work=None, trace=None, check=True):
            settings = env | ({'GIT_TRACE_PACKET': str(trace)} if trace else {})
            return smoke.git(settings, '-c', f'http.sslCAInfo={cert}', '-c', 'protocol.version=2',
                             *commands, cwd=work, credentials=credential, check=check)

        def peer_https(*commands, **kwargs):
            return https(*commands, credential=peer_auth, **kwargs)

        transports = {'https': (tls_url, peer_https)}
        revoke_key = None
        if not args.https_only:
            ssh_url, ssh_settings, revoke_key = configure_ssh(args, root, env, base, path, peer_token, cleanup)

            def ssh(*commands, work=None, trace=None, check=True):
                settings = ssh_settings | ({'GIT_TRACE_PACKET': str(trace)} if trace else {})
                return smoke.git(settings, '-c', 'protocol.version=2', *commands,
                                 cwd=work, check=check)

            transports['ssh'] = (ssh_url, ssh)

        work = root / 'owner-checkout'
        https('clone', tls_url, work)
        seed = repo_commit(work, 'seed.txt')
        https('push', tls_url, 'HEAD:refs/heads/main', work=work)
        for remote, client in transports.values():
            assert client('ls-remote', remote, check=False).returncode != 0
        call(group + '/members', 'POST', {'user_id': peer['id'], 'access_level': 20}, 201)

        shallow_repos = {}
        for transport, (remote, client) in transports.items():
            shallow = root / ('shallow-' + transport)
            trace = root / (transport + '-clone.trace')
            client('clone', '--depth=1', '--branch=main', remote, shallow, trace=trace)
            assert v2_trace(trace), f'{transport} did not clone with protocol v2'
            assert source_git(shallow, 'rev-parse', '--is-shallow-repository') == 'true'
            assert source_git(shallow, 'rev-list', '--count', 'HEAD') == '1'
            assert source_git(shallow, 'rev-parse', 'HEAD') == seed
            shallow_repos[transport] = shallow
            assert client('push', remote, 'HEAD:refs/heads/reporter-denied', work=work, check=False).returncode != 0

        advanced = repo_commit(work, 'advance.txt')
        https('push', tls_url, 'HEAD:refs/heads/main', work=work)
        for transport, (remote, client) in transports.items():
            shallow = shallow_repos[transport]
            trace = root / (transport + '-fetch.trace')
            client('fetch', '--depth=1', remote, 'refs/heads/main', work=shallow, trace=trace)
            assert v2_trace(trace) and source_git(shallow, 'rev-parse', 'FETCH_HEAD') == advanced
        call(member, 'PUT', {'access_level': 30})

        def pushes():
            rows = call(scope + '/events?action=pushed')
            return [(row['id'], row['author_username'], row['push_data']) for row in rows if row.get('push_data')]

        def requests():
            return [(row['iid'], row['source_branch'], row['title']) for row in call(scope + '/merge_requests')]

        receive = {}
        for transport, (remote, client) in transports.items():
            branch, tag = 'topic-' + transport, 'fixture-' + transport
            smoke.git(env, 'switch', '-C', branch, advanced, cwd=work)
            oid = repo_commit(work, transport + '.txt')
            trace = root / (transport + '-push.trace')
            title = 'Reviewed via ' + transport
            client('push', '-o', 'merge_request.create', '-o', 'merge_request.target=main',
                   '-o', 'merge_request.title=' + title, remote, 'HEAD:refs/heads/' + branch,
                   work=work, trace=trace)
            packets = trace.read_bytes()
            assert b'push-options' in packets and b'version 2' not in packets
            receive[transport] = 1 if b'version 1' in packets else 0
            wait_for(lambda: any(r[1:] == (branch, title) for r in requests()), 'push options did not open a merge request')
            wait_for(lambda: any(row[1] == peer['username'] and row[2]['commit_to'] == oid for row in pushes()),
                     'developer push event not visible')
            smoke.git(env, '-c', 'user.name=Protocol QA', '-c', 'user.email=qa@example.test',
                      'tag', '-a', tag, '-m', tag, cwd=work)
            client('push', remote, 'refs/tags/' + tag, work=work)
            client('fetch', remote, 'refs/tags/' + tag, work=shallow_repos[transport])
            assert source_git(shallow_repos[transport], 'rev-parse', 'FETCH_HEAD^{commit}') == oid
            wait_for(lambda: any(row[2]['ref_type'] == 'tag' and row[2]['ref'] == tag for row in pushes()),
                     'developer tag event not visible')

        refs_before = https('ls-remote', tls_url).stdout
        events_before, reviews_before = pushes(), requests()
        call(member, 'DELETE', expect=204)
        for transport, (remote, client) in transports.items():
            assert client('ls-remote', remote, check=False).returncode != 0
            assert client('fetch', remote, 'main', work=shallow_repos[transport], check=False).returncode != 0
            assert client('push', '-o', 'merge_request.create', remote,
                          f'HEAD:refs/heads/revoked-{transport}', work=work, check=False).returncode != 0
        assert https('ls-remote', tls_url).stdout == refs_before
        assert pushes() == events_before and requests() == reviews_before
        report = {'nested_private_project': True, 'trusted_local_tls': True,
                  'upload_pack_v2_shallow_clone_and_fetch': list(transports),
                  'receive_pack_version_with_push_options': receive,
                  'annotated_tag_and_merge_request_events': True,
                  'inherited_reporter_read_and_developer_write': True,
                  'revoked_member_denied_without_mutating_refs_or_events': True}
        if revoke_key:
            call(group + '/members', 'POST', {'user_id': peer['id'], 'access_level': 20}, 201)
            remote, client = transports['ssh']
            assert client('ls-remote', remote).stdout == refs_before
            revoke_key()
            assert client('ls-remote', remote, check=False).returncode != 0
            assert peer_https('ls-remote', tls_url).stdout == refs_before
            assert pushes() == events_before and requests() == reviews_before
            report['revoked_ssh_key_denied_with_unchanged_https_access'] = True
        return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', help='Stock CE HTTP loopback URL and QA_USERNAME, QA_TOKEN, QA_PEER_TOKEN')
    parser.add_argument('--ce-container')
    parser.add_argument('--https-only', action='store_true')
    parser.add_argument('--upstream', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.base and (urlsplit(args.base).hostname != '127.0.0.1' or not (args.ce_container or args.https_only)):
        parser.error('choose a stock CE loopback URL and its sandboxed SSH container, or --https-only')
    assert source_git(args.upstream, 'rev-parse', 'HEAD') == PIN
    with disposable_server(args.base, prefix='paired-git-transport-') as (root, env, base, owner, token):
        result = exercise(args, root, env, base, owner, token)
    args.output.write_text(json.dumps(result, indent=2) + '\n')
