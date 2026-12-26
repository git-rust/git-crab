"""Seed matching small private projects on two isolated GitLab-compatible instances."""
import argparse
import base64
import json
import os
from pathlib import Path
import subprocess
import tempfile
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen


NAME = 'interface-parity'
ISSUE = 'Improve the installation guide'
MERGE_REQUEST = 'Document the configuration file'
WIKI = 'Project handbook'
DESCRIPTION = 'A small project for comparing the repository interface.'


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def api(config, path, method='GET', data=None):
    request = Request(config['base'].rstrip('/') + '/api/v4' + path, method=method,
                      headers={'PRIVATE-TOKEN': config['token'], 'Content-Type': 'application/json'},
                      data=json.dumps(data).encode() if data is not None else None)
    send = build_opener(NoRedirect).open if config.get('no_redirects') else urlopen
    with send(request, timeout=30) as response:
        return json.load(response)


def git(root, *args, env=None):
    return subprocess.check_output(['git', '-C', root, *args], text=True,
                                   env=os.environ | (env or {}), stderr=subprocess.DEVNULL).strip()


def prepare(root):
    git(root, 'init', '--initial-branch=main')
    identity = {'GIT_AUTHOR_NAME': 'UI Parity', 'GIT_AUTHOR_EMAIL': 'ui@example.test',
                'GIT_COMMITTER_NAME': 'UI Parity', 'GIT_COMMITTER_EMAIL': 'ui@example.test',
                'GIT_AUTHOR_DATE': '2026-01-14T12:00:00Z', 'GIT_COMMITTER_DATE': '2026-01-14T12:00:00Z'}
    (root / 'src').mkdir()
    (root / 'src/main.rs').write_text('fn main() {\n    println!("Hello, world!");\n}\n')
    (root / 'README.md').write_text('# Interface parity\n\nA small repository with a Rust example.\n')
    git(root, 'add', '.')
    git(root, 'commit', '-m', 'Add source files and README', env=identity)
    git(root, 'checkout', '-b', 'docs-update')
    (root / 'CONFIG.md').write_text('# Configuration\n\nSet the application port before starting.\n')
    git(root, 'add', '.')
    git(root, 'commit', '-m', 'Document the configuration file', env=identity)


def seed(root, config):
    namespace = config['username'] + '/' + NAME
    try:
        project = api(config, '/projects/' + quote(namespace, safe=''))
    except HTTPError as error:
        if error.code != 404:
            raise
        project = api(config, '/projects', 'POST', {'name': NAME, 'path': NAME,
                      'description': DESCRIPTION, 'visibility': 'private', 'default_branch': 'main'})
    if (project['path_with_namespace'], project['visibility'], project['description']) != (namespace, 'private', DESCRIPTION):
        raise RuntimeError('existing project does not match the dedicated fixture')
    scope = '/projects/' + str(project['id'])
    remote = config['base'].rstrip('/') + '/' + namespace + '.git'
    auth = base64.b64encode((config['username'] + ':' + config['token']).encode()).decode()
    branches = api(config, scope + '/repository/branches')
    expected = {name: git(root, 'rev-parse', name) for name in ('main', 'docs-update')}
    if any(expected.get(branch['name']) != branch['commit']['id'] for branch in branches):
        raise RuntimeError('existing branch history differs from the fixture')
    git(root, 'push', remote, 'main:refs/heads/main', 'docs-update:refs/heads/docs-update', env={
        'GIT_CONFIG_COUNT': '2' if config.get('no_redirects') else '1',
        'GIT_CONFIG_KEY_1': 'http.followRedirects', 'GIT_CONFIG_VALUE_1': 'false',
        'GIT_CONFIG_KEY_0': 'http.extraHeader',
        'GIT_CONFIG_VALUE_0': 'Authorization: Basic ' + auth, 'GIT_TERMINAL_PROMPT': '0'})

    def single(path, fields):
        objects = api(config, scope + path)
        if not objects:
            return api(config, scope + path, 'POST', fields)
        if len(objects) != 1 or objects[0]['title'] != fields['title']:
            raise RuntimeError(f'unexpected existing content in fixture {path}')
        existing = objects[0]
        if path == '/wikis':
            existing = api(config, scope + '/wikis/' + quote(existing['slug'], safe=''))
        if any(existing.get(key) != value for key, value in fields.items()):
            raise RuntimeError(f'existing fixture changed in {path}')
        return existing

    issue = single('/issues', {'title': ISSUE, 'description': 'Add a setup example for local development.'})
    mr = single('/merge_requests', {'title': MERGE_REQUEST, 'description': 'Describe how to configure a local instance.',
                                    'source_branch': 'docs-update', 'target_branch': 'main'})
    wiki = single('/wikis', {'title': 'home', 'content': '# ' + WIKI + '\n\nWelcome to the project wiki.\n'})
    if api(config, scope + '/repository/branches/main')['commit']['id'] != expected['main']:
        raise RuntimeError('seeded repository head differs from the expected commit')
    return {'path': project['path_with_namespace'], 'issue': issue['iid'], 'merge_request': mr['iid'],
            'wiki': wiki['slug'], 'head': git(root, 'rev-parse', 'main'), 'source': git(root, 'rev-parse', 'docs-update')}


def empty_profile(config):
    account = api(config, '/user')
    if account['username'] != config['username']:
        raise RuntimeError('incorrect token for the empty dashboard account')
    if api(config, '/projects?owned=true&per_page=1'):
        raise RuntimeError('the empty dashboard account already owns a project')
    return {'empty_profile': account['username']}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ce', type=Path, required=True)
    parser.add_argument('--forge', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--empty-dashboard', action='store_true', help='Verify a separate pair of fresh accounts and skip seeding')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        if not args.empty_dashboard:
            prepare(root)
        manifest = {}
        for side, path in [('ce', args.ce), ('forge', args.forge)]:
            config = json.loads(path.read_text())
            manifest[side] = empty_profile(config) if args.empty_dashboard else seed(root, config)
    if manifest['ce'] != manifest['forge']:
        raise RuntimeError('Use matching dedicated accounts on both instances')
    args.output.write_text(json.dumps(manifest, indent=2) + '\n')
