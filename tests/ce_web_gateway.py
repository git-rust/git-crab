"""Exercise the Rust gateway as a client would, including streamed HTTP and WebSockets."""
import argparse
import base64
from contextlib import contextmanager
import hashlib
import gzip
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import select
import socket
import subprocess
import tempfile
from threading import Event, Thread
from urllib.parse import urlsplit
import zipfile


@contextmanager
def gateway(binary, upstream, public, assets=None, trusted_proxy=None, pipeline_inputs_binding=None):
    env = os.environ.copy()
    env.pop('DATABASE_URL', None)
    env.pop('FORGE_CE_WEB_TRUSTED_PROXY', None)
    env.pop('FORGE_CE_WEB_PIPELINE_INPUTS_BINDING', None)
    command = [str(binary), '--upstream', upstream, '--public-url', public, '--listen', '127.0.0.1:0']
    if assets is not None:
        command.extend(['--assets', str(assets)])
    if trusted_proxy is not None:
        command.extend(['--trusted-proxy', trusted_proxy])
    if pipeline_inputs_binding is not None:
        command.extend(['--pipeline-inputs-binding', str(pipeline_inputs_binding)])
    with subprocess.Popen(command, env=env, stdout=subprocess.PIPE, text=True) as proc:
        try:
            ready, _, _ = select.select([proc.stdout], [], [], 10)
            if not ready:
                raise RuntimeError('Rust gateway did not start')
            line = proc.stdout.readline()
            match = re.fullmatch(r'GitLab CE web gateway listening on 127\.0\.0\.1:(\d+)\n', line)
            if not match:
                raise RuntimeError('Rust gateway exited before listening')
            yield int(match[1]), proc
        finally:
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=10)


def request(port, public, path, method='GET', body=None, headers=None):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
    try:
        conn.request(method, path, body=body, headers={'Host': urlsplit(public).netloc, **(headers or {})})
        response = conn.getresponse()
        return response.status, response.headers, response.read()
    finally:
        conn.close()


class Upstream(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *_args):
        pass

    def reply(self, status, content=b'', headers=()):
        self.send_response(status)
        for key, value in headers:
            self.send_header(key, value)
        self.send_header('Content-Length', str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self):
        if self.path == '/actioncable':
            self.websocket()
        elif self.path == '/shutdown-stream':
            self.send_response(200)
            self.send_header('Content-Length', '11')
            self.end_headers()
            self.wfile.write(b'hello ')
            assert self.server.finish_stream.wait(5)
            self.wfile.write(b'world')
        elif self.path == '/redirect':
            self.reply(302, headers=[('Location', 'http://gitlab.test/home')])
        elif self.path == '/assets/browser.js':
            self.reply(200, b'/* original GitLab build */' * 16384,
                       [('Content-Type', 'text/javascript'), ('ETag', '"ce-js"')])
        else:
            self.echo()

    def do_POST(self):
        self.echo()

    def echo(self):
        body = self.rfile.read(int(self.headers.get('Content-Length', '0')))
        info = {'method': self.command, 'path': self.path, 'body_sha': hashlib.sha256(body).hexdigest(),
                'headers': {name.lower(): value for name, value in self.headers.items()}}
        self.reply(200, json.dumps(info).encode(), [
            ('Content-Type', 'application/json'), ('Set-Cookie', '_session=one; HttpOnly'),
            ('Set-Cookie', 'locale=en'), ('Connection', 'x-upstream-hop'), ('X-Upstream-Hop', 'hidden'),
        ])

    def websocket(self):
        key = self.headers.get('Sec-WebSocket-Key', '')
        hashed = hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()
        self.send_response(101)
        self.send_header('Upgrade', 'websocket')
        self.send_header('Connection', 'Upgrade')
        self.send_header('Sec-WebSocket-Accept', base64.b64encode(hashed).decode())
        self.end_headers()
        self.wfile.write(b'\x81\x07welcome')
        received = self.rfile.read(10)
        assert received[:2] == b'\x81\x84'
        content = bytes(value ^ received[2 + i] for i, value in enumerate(received[6:]))
        self.wfile.write(b'\x81\x04' + content)
        self.close_connection = True


class PipelineUpstream(Upstream):
    """Loopback CE identity and Forge API for one bound pipeline."""
    user = {'id': 8, 'username': 'owner'}
    pipeline = {'id': 42, 'project_id': 9, 'user': user, 'ref': 'main', 'source': 'web',
                'tag': False, 'sha': 'a' * 40, 'status': 'success'}

    def send_json(self, data):
        self.reply(200, json.dumps(data).encode(), [('Content-Type', 'application/json')])

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if (self.path != '/api/graphql' or payload['variables']['path'] != 'group/demo'
                or self.headers.get('Cookie') != '_session=fixture' or 'private-token' in self.headers):
            return self.reply(403)
        return self.send_json({'data': {
            'currentUser': {'id': 'gid://gitlab/User/1', 'username': 'owner'},
            'project': {'id': 'gid://gitlab/Project/2', 'fullPath': 'group/demo',
                        'userPermissions': {'createPipeline': True}},
        }})

    def do_GET(self):
        if self.headers.get('private-token') != 'fixture' or 'Cookie' in self.headers:
            return self.reply(403)
        if self.path == '/api/v4/user':
            return self.send_json(self.user)
        if self.path == '/api/v4/projects/9/pipelines/42':
            return self.send_json(self.pipeline)
        match = re.fullmatch(r'/api/v4/projects/9/jobs/(11|12|13|14)(/artifacts)?', self.path)
        if not match:
            return self.reply(404)
        job = int(match[1])
        if not match[2]:
            # Job 12 belongs to another pipeline. Job 13 has an expired archive.
            pipeline = self.pipeline if job != 12 else dict(self.pipeline, id=43)
            return self.send_json({'id': job, 'name': 'package', 'pipeline': pipeline,
                                   'status': 'success', 'artifacts': [{'file_type': 'archive'}]})
        if job == 13:
            return self.reply(404)
        if self.headers.get('If-None-Match') == '*':
            return self.reply(304)
        if job == 14:
            return self.reply(200, b'not a zip', [('Content-Type', 'text/html')])
        return self.reply(200, self.server.archive, [('Content-Type', 'application/zip')])


def assert_job_artifacts(binary, public):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w') as package:
        package.writestr('result.txt', b'fixture\n')
    with ThreadingHTTPServer(('127.0.0.1', 0), PipelineUpstream) as origin, tempfile.TemporaryDirectory() as work:
        origin.archive = archive.getvalue()
        base = f'http://127.0.0.1:{origin.server_port}'
        binding = Path(work) / 'binding.json'
        binding.touch(mode=0o600)
        binding.write_text(json.dumps({
            'forge_origin': base, 'project_path': 'group/demo', 'username': 'owner',
            'ce_user_id': 1, 'ce_project_id': 2, 'forge_project_id': 9, 'forge_token': 'fixture',
            'submit': {'forge_user_id': 8, 'ref': 'main'}, 'result': {'ce_pipeline_id': 3, 'ce_job_id': 4},
        }))
        serving = Thread(target=origin.serve_forever, daemon=True)
        serving.start()
        try:
            with gateway(binary, base, public, pipeline_inputs_binding=binding) as (port, _):
                def get(path, expected):
                    status, headers, body = request(port, public, path, headers={'Cookie': '_session=fixture'})
                    assert status == expected, (path, status)
                    assert headers['Cache-Control'] == 'no-store'
                    return headers, body

                jobs = '/group/demo/-/forge-pipelines/42/jobs/'
                suffix = '/artifacts/download'
                headers, body = get(jobs + '11.json', 200)
                assert headers['X-Forge-Web'] == 'forge-job-details'
                details = json.loads(body)
                assert (details['id'], details['name'], details['pipeline']['id']) == (11, 'package', 42)
                path = details['artifact']['download_path']
                assert path == jobs + '11' + suffix
                headers, body = get(path, 200)
                assert body == origin.archive
                assert headers['Content-Type'] == 'application/zip'
                assert headers['Content-Disposition'] == 'attachment; filename="artifacts.zip"'
                assert headers['X-Content-Type-Options'] == 'nosniff'
                for job, status in [('12', 404), ('13', 200)]:
                    _, body = get(jobs + job + '.json', status)
                    assert 'artifact' not in json.loads(body)
                    get(jobs + job + suffix, 404)
                _, body = get(jobs + '14' + suffix, 502)
                assert b'not a zip' not in body
        finally:
            origin.shutdown()
            serving.join()


def assert_websocket(port):
    with socket.create_connection(('127.0.0.1', port), timeout=5) as connection:
        connection.sendall(b'GET /actioncable HTTP/1.1\r\nHost: gitlab.test\r\nUpgrade: websocket\r\n'
                           b'Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n'
                           b'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n')
        with connection.makefile('rb') as stream:
            assert stream.readline().startswith(b'HTTP/1.1 101')
            headers = {}
            while line := stream.readline():
                if line == b'\r\n':
                    break
                name, value = line.decode().split(':', 1)
                headers[name.lower()] = value.strip()
            assert headers['sec-websocket-accept'] == 's3pPLMBiTxaQ9kYGzzhZRbK+xOo='
            assert stream.read(9) == b'\x81\x07welcome'
            mask = b'1234'
            connection.sendall(b'\x81\x84' + mask + bytes(a ^ b for a, b in zip(b'ping', mask)))
            assert stream.read(6) == b'\x81\x04ping'


def assert_graceful_stop(origin, proc, port, public):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    try:
        conn.request('GET', '/shutdown-stream', headers={'Host': urlsplit(public).netloc})
        response = conn.getresponse()
        assert response.status == 200
        assert response.read(6) == b'hello '
        proc.terminate()
        # Wait until the listener stopped accepting, while the response is pending.
        for _ in range(50):
            try:
                with socket.create_connection(('127.0.0.1', port), timeout=.1):
                    pass
            except ConnectionRefusedError:
                break
            origin.finish_stream.wait(.02)
        else:
            raise AssertionError('gateway listener still accepts after SIGTERM')
        assert proc.poll() is None, 'SIGTERM dropped the in-flight request'
        origin.finish_stream.set()
        assert response.read() == b'world'
        assert proc.wait(timeout=5) == 0
    finally:
        origin.finish_stream.set()
        conn.close()


def exercise(binary):
    public = 'http://gitlab.test'
    assert_job_artifacts(binary, public)
    with ThreadingHTTPServer(('127.0.0.1', 0), Upstream) as origin:
        origin.finish_stream = Event()
        serving = Thread(target=origin.serve_forever, daemon=True)
        serving.start()
        try:
            with gateway(binary, f'http://127.0.0.1:{origin.server_port}', public) as (port, proc):
                path = '/api/v4/projects/group%2Fsub%2Fexample?ref=a%2Bb%2Fc&order=desc'
                data = (b'Git pack fixture\n' * 4096)
                status, headers, body = request(port, public, path, 'POST', data, {
                    'Authorization': 'Bearer test', 'Cookie': '_session=fixture',
                    'Origin': public, 'X-Forwarded-For': '192.0.2.42',
                    'Connection': 'X-Local', 'X-Local': 'should be stripped',
                })
                assert status == 200 and headers['X-Forge-Web'] == 'gitlab-ce'
                assert headers.get_all('Set-Cookie') == ['_session=one; HttpOnly', 'locale=en']
                assert 'X-Upstream-Hop' not in headers
                result = json.loads(body)
                assert (result['path'], result['method'], result['body_sha']) == (
                    path, 'POST', hashlib.sha256(data).hexdigest(),
                )
                forwarded = result['headers']
                assert 'x-local' not in forwarded
                assert forwarded['x-forwarded-for'] == '127.0.0.1'
                assert forwarded['x-forwarded-host'] == forwarded['host'] == 'gitlab.test'
                assert forwarded['x-forwarded-proto'] == 'http' and forwarded['x-forwarded-port'] == '80'
                assert forwarded['origin'] == public and forwarded['cookie'] == '_session=fixture'
                assert forwarded['authorization'] == 'Bearer test'

                status, headers, body = request(port, public, public + '/assets/browser.js')
                assert status == 200 and headers['ETag'] == '"ce-js"'
                assert body == b'/* original GitLab build */' * 16384
                assert request(port, public, '/redirect')[1]['Location'] == public + '/home'
                assert request(port, public, '/', headers={'Host': 'external.test'})[0] == 421
                assert request(port, public, 'http://external.test/')[0] == 421
                assert_websocket(port)
                assert_graceful_stop(origin, proc, port, public)

            https = 'https://gitlab.test'
            with gateway(binary, f'http://127.0.0.1:{origin.server_port}', https,
                         trusted_proxy='127.0.0.1') as (port, _):
                def forwarded(ip, **extras):
                    code, _, raw = request(port, https, '/', headers={'X-Forwarded-For': ip, **extras})
                    assert code == 200
                    values = json.loads(raw)['headers']
                    assert values['x-forwarded-proto'] == 'https' and values['x-forwarded-port'] == '443'
                    return values['x-forwarded-for']

                assert forwarded('2001:db8::1', **{'X-Forwarded-Proto': 'http'}) == '2001:db8::1'
                assert forwarded('::ffff:192.0.2.25') == '192.0.2.25'
                assert forwarded('192.0.2.40, 192.0.2.50') == '127.0.0.1'
                assert forwarded('192.0.2.40', Connection='X-Forwarded-For') == '127.0.0.1'

            with tempfile.TemporaryDirectory(prefix='ce-assets-') as directory:
                root = Path(directory)
                key = 'original-aaaaf123456.js'
                content = b'/* GitLab CE local assets */' * 2048
                (root / key).write_bytes(content)
                (root / f'{key}.gz').write_bytes(gzip.compress(content))
                with gateway(binary, f'http://127.0.0.1:{origin.server_port}', public, root) as (port, _):
                    path = '/assets/' + key
                    status, headers, body = request(port, public, path, headers={'Accept-Encoding': 'gzip'})
                    assert status == 200 and headers['Content-Encoding'] == 'gzip'
                    assert headers['X-Forge-Web'] == 'gitlab-ce-assets' and 'immutable' in headers['Cache-Control']
                    assert gzip.decompress(body) == content
                    assert request(port, public, path, 'HEAD')[2] == b''
                    code, _, portion = request(port, public, path, headers={'Range': 'bytes=1-4'})
                    assert code == 206 and portion == content[1:5]
                    assert request(port, public, '/assets/browser.js')[1]['X-Forge-Web'] == 'gitlab-ce'
        finally:
            origin.shutdown()
            serving.join()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('binary', type=Path)
    args = parser.parse_args()
    exercise(args.binary.resolve(strict=True))
    print('PASS: job artifacts, exact path, streaming, cookies, redirects, trusted peer IP, WebSockets, local assets and graceful SIGTERM')
