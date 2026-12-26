"""Opt-in Skopeo and signed-token checks for a disposable TLS loopback Registry."""

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import ssl
import stat
import subprocess
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

SERVICE = 'container_registry'
MEDIA = 'application/vnd.oci.image.manifest.v1+json'
LIMIT = 8 * 1024 * 1024


def check(ok):
    if not ok:
        raise ValueError('client verification failed')


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


def command(*args, data=None, env=None):
    result = subprocess.run(args, input=data, capture_output=True, timeout=90, env=env)
    check(result.returncode == 0)
    return result.stdout


def decode(value):
    return base64.urlsafe_b64decode(value + '=' * (-len(value) % 4))


def check_token(token, public_key, issuer, actor, path, actions):
    head, body, signature = token.split('.')
    check(json.loads(decode(head))['alg'] == 'RS256')
    with tempfile.NamedTemporaryFile(dir=public_key.parent) as proof:
        proof.write(decode(signature))
        proof.flush()
        command('openssl', 'dgst', '-sha256', '-verify', public_key, '-signature', proof.name,
                data=f'{head}.{body}'.encode())
    claims = json.loads(decode(body))
    check(claims['iss'] == issuer and claims['sub'] == actor and claims['aud'] == SERVICE)
    check(claims['nbf'] <= time.time() < claims['exp'] and 0 < claims['exp'] - claims['iat'] <= 300)
    grants = [(grant['type'], grant['name'], sorted(grant['actions'])) for grant in claims['access']]
    check(grants == ([('repository', path, actions)] if actions else []))


def verify_copy(directory, ref):
    raw = (directory / 'manifest.json').read_bytes()
    check('sha256:' + hashlib.sha256(raw).hexdigest() == ref)
    manifest = json.loads(raw)
    for descriptor in [manifest['config'], *manifest['layers']]:
        name = descriptor['digest']
        check(re.fullmatch('sha256:[0-9a-f]{64}', name))
        payload = (directory / name[7:]).read_bytes()
        check(len(payload) == descriptor['size'] and 'sha256:' + hashlib.sha256(payload).hexdigest() == name)


class Client:
    def __init__(self, config, work):
        self.base = config['base']
        check(re.fullmatch(r'https://127\.0\.0\.1:[1-9][0-9]{0,4}', self.base))
        check(config['isolated_fixture'] is True)
        self.work = work
        self.signer = work / 'issuer.pub'
        certificate = Path(config['issuer_certificate'])
        command('openssl', 'verify', '-CAfile', certificate, certificate)
        self.signer.write_bytes(command('openssl', 'x509', '-in', certificate, '-noout', '-pubkey'))
        self.issuer = config['issuer']
        self.host = self.base.removeprefix('https://')
        self.users = config['users']
        self.auth = {}
        for role in ('owner', 'developer', 'reporter', 'outsider', 'revoked'):
            user = self.users[role]
            check(user['username'] and user['token'])
            self.auth[role] = base64.b64encode(f"{user['username']}:{user['token']}".encode()).decode()
        check(len(set(self.auth.values())) == 5)
        self.trust = work / 'certs'
        self.trust.mkdir()
        ca = self.trust / 'ca.crt'
        shutil.copyfile(config['ca_certificate'], ca)
        context = ssl.create_default_context(cafile=str(ca))
        self.opener = build_opener(ProxyHandler({}), NoRedirect, HTTPSHandler(context=context))
        self.skopeo = shutil.which('skopeo')
        check(self.skopeo is not None)

    def request(self, path, authorized, allowed, method='GET'):
        headers = {'Accept': MEDIA if '/manifests/' in path else 'application/json'}
        if authorized:
            headers['Authorization'] = authorized
        try:
            response = self.opener.open(Request(self.base + path, headers=headers, method=method), timeout=20)
        except HTTPError as error:
            response = error
        with response:
            check(response.status in allowed)
            body = response.read(LIMIT + 1)
            check(len(body) <= LIMIT)
            return response.headers, body

    def grant(self, role, repository, actions):
        params = urlencode({'service': SERVICE, 'scope': f'repository:{repository}:pull,push'})
        _, data = self.request('/jwt/auth?' + params, 'Basic ' + self.auth[role], (200,))
        token = json.loads(data)['token']
        check_token(token, self.signer, self.issuer, self.users[role]['username'], repository, actions)
        return 'Bearer ' + token

    def copy(self, reference, directory, push=False):
        role, side = ('developer', 'dest') if push else ('reporter', 'src')
        file = self.work / 'auth.json'
        file.write_text(json.dumps({'auths': {self.host: {'auth': self.auth[role]}}}))
        file.chmod(0o600)
        local, remote = 'dir:' + str(directory), f'docker://{self.host}/{reference}'
        endpoints = (local, remote) if push else (remote, local)
        command(self.skopeo, 'copy', '--preserve-digests', f'--{side}-authfile', file,
                f'--{side}-cert-dir', self.trust, f'--{side}-tls-verify=true', *endpoints,
                env={'PATH': os.environ['PATH'], 'HOME': str(self.work), 'NO_PROXY': '127.0.0.1'})

    def exercise(self, source, phase):
        challenge, _ = self.request('/v2/', None, (401,))
        header = challenge['WWW-Authenticate']
        check(header.lower().startswith('bearer ') and f'realm="{self.base}/jwt/auth"' in header
              and f'service="{SERVICE}"' in header)
        project = f"/api/v4/projects/{source['rails']['project_id']}"
        owner = 'Bearer ' + self.users['owner']['token']
        _, data = self.request(project, owner, (200,))
        actual = json.loads(data)
        check(actual['visibility'] == 'private' and actual['path_with_namespace'] == source['project'])
        policy = actual.get('container_expiration_policy')
        check(policy is None or policy.get('enabled') is False)
        _, data = self.request(project + '/registry/repositories', owner, (200,))
        check(any(all(entry[key] == source['rails'][key] for key in ('id', 'project_id', 'name'))
                  for entry in json.loads(data)))

        registry = source['distribution']
        repository = registry['path']
        image = f'/v2/{repository}'
        reporter = self.grant('reporter', repository, ['pull'])
        self.grant('developer', repository, ['pull', 'push'])
        self.request(image + '/blobs/uploads/', reporter, (401, 403), 'POST')
        _, listing = self.request(image + '/tags/list', reporter, (200,))
        actual_tags = set(json.loads(listing)['tags'])
        expected = set(registry['tags'])
        if phase == 'native':
            expected.add('rehearsal-registry')
            _, previous = self.request(image + '/manifests/rehearsal-registry', reporter, (200,))
            check('sha256:' + hashlib.sha256(previous).hexdigest() == registry['tags']['latest'])
        check(actual_tags == expected)
        self.request(image + '/manifests/' + registry['deleted'], reporter, (404,))
        for tag, ref in registry['tags'].items():
            for separator, value in [(':', tag), ('@', ref)]:
                copied = self.work / (tag + ('-tag' if separator == ':' else '-digest'))
                self.copy(repository + separator + value, copied)
                verify_copy(copied, ref)

        latest = json.loads((self.work / 'latest-tag/manifest.json').read_bytes())
        layer = latest['layers'][0]['digest']
        for role in ('outsider', 'revoked', None):
            auth = self.grant(role, repository, []) if role else None
            self.request(image + '/manifests/latest', auth, (401, 403))
            self.request(image + '/blobs/' + layer, auth, (401, 403))

        # Only create a new tag. Never replace a live image or delete test data.
        probe = 'rehearsal-' + phase
        check(probe not in actual_tags)
        self.copy(repository + ':' + probe, self.work / 'latest-tag', push=True)
        headers, body = self.request(image + '/manifests/' + probe, reporter, (200,))
        check('sha256:' + hashlib.sha256(body).hexdigest() == headers['Docker-Content-Digest']
              == registry['tags']['latest'])


def verify(config, phase, metadata):
    try:
        mode = config.lstat().st_mode
        check(stat.S_ISREG(mode) and mode & 0o077 == 0)
        with tempfile.TemporaryDirectory() as work:
            Client(json.loads(config.read_bytes()), Path(work)).exercise(metadata, phase)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError) as error:
        raise ValueError('isolated registry verification failed') from error
