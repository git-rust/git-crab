"""Exercise the private project npm registry on GitLab CE and Forge with npm itself."""
import argparse
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha1, sha256, sha512
import json
import os
from pathlib import Path
import shlex
import subprocess
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

from ci_deployments import wait_for
from ci_rules import run_job
from run import PIN, api, git, server, smoke


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


def exercise(root, env, base, owner, token, args):
    suffix = uuid4().hex[:8]
    label = 'npm-registry-' + suffix
    scope = 'qa-' + suffix
    package_name, dependency_name = f'@{scope}/widget', f'@{scope}/leaf'
    code, project = api(base, token, '/projects', 'POST', {
        'name': label, 'visibility': 'private', 'auto_devops_enabled': False,
    })
    assert code == 201
    project_path = f"/projects/{project['id']}"
    registry = base + '/api/v4' + project_path + '/packages/npm/'
    metadata_url = registry + quote(package_name, safe='@')
    peer = env['QA_PEER_TOKEN'] if args.base else smoke.run(
        smoke.BINARY, 'create-user', 'npm-registry-peer', env=env).stdout.decode().strip()
    opener = build_opener(NoRedirect)

    def rest(path, method='GET', data=None, expected=200):
        code, result = api(base, token, project_path + path, method, data)
        assert code == expected, (method, path, code, expected)
        return result

    def fetch(url, credential=None, method='GET', data=None):
        assert url.startswith(registry)
        headers = {'Authorization': 'Bearer ' + credential} if credential else {}
        if data is not None:
            headers['Content-Type'] = 'application/json'
        try:
            response = opener.open(Request(url, headers=headers, method=method,
                                           data=json.dumps(data).encode() if data is not None else None), timeout=15)
        except HTTPError as error:
            response = error
        with response:
            return response.status, response.read()

    def view(credential=token):
        status, body = fetch(metadata_url, credential)
        return json.loads(body) if status == 200 else None

    def npm(cwd, *command, credential=token, expected=True):
        config = cwd / '.npmrc'
        config.write_text(f'registry={registry}\n@{scope}:registry={registry}\n'
                          f"//{registry.split('://', 1)[1]}:_authToken=${{QA_NPM_TOKEN}}\n")
        config.chmod(0o600)
        process = subprocess.run([args.npm, *command, '--ignore-scripts', '--no-audit', '--no-fund',
                                  '--fetch-retries=0', '--cache', str(cwd / '.npm-cache')],
                                 cwd=cwd, env=env | {'NPM_CONFIG_USERCONFIG': str(config),
                                                      'QA_NPM_TOKEN': credential},
                                 capture_output=True, text=True, timeout=35)
        output = (process.stdout + process.stderr).replace(credential, '[redacted]')
        assert (process.returncode == 0) == expected, (command, output)
        return output

    def publish(package, version, value, *, dependency=False, tag='latest', expected=True, credential=token):
        work = root / ('publish-' + uuid4().hex[:8])
        work.mkdir()
        manifest = {'name': package, 'version': version, 'main': 'index.js',
                    'files': ['index.js'], 'license': 'MIT'}
        if dependency:
            manifest['dependencies'] = {dependency_name: '^1.0.0'}
        (work / 'package.json').write_text(json.dumps(manifest))
        (work / 'index.js').write_text('module.exports = ' + json.dumps(value) + '\n')
        return npm(work, 'publish', '--tag', tag, credential=credential, expected=expected)

    def install(specifier, version, content, credential=token):
        work = root / ('install-' + uuid4().hex[:8])
        work.mkdir()
        (work / 'package.json').write_text('{"name":"fixture","version":"1.0.0","private":true}')
        npm(work, 'install', specifier, credential=credential)
        manifest = json.loads((work / 'node_modules' / package_name / 'package.json').read_text())
        assert manifest['version'] == version
        assert (work / 'node_modules' / package_name / 'index.js').read_text().strip() == (
            'module.exports = ' + json.dumps(content))
        assert json.loads((work / 'node_modules' / dependency_name / 'package.json').read_text())['version'] == '1.0.0'

    def visible(version):
        metadata = view()
        return metadata if metadata and version in metadata['versions'] else None

    def exercise_tags(route, peer_user, latest):
        work = root / 'manage-tags'
        work.mkdir()
        canary = route + '/canary'

        def tags(credential=token):
            status, raw = fetch(route, credential)
            assert status == 200
            return json.loads(raw)

        def tag_value(name, target):
            return wait_for(lambda: tags().get(name) == target and view()['dist-tags'].get(name) == target,
                            f'{name} did not reach {target!r} in both responses')

        assert fetch(canary, peer, 'PUT', '1.0.0')[0] == 403
        assert fetch(route + '/beta', peer, 'DELETE')[0] == 403
        rest(f"/members/{peer_user['id']}", 'PUT', {'access_level': 30})
        npm(work, 'dist-tag', 'add', package_name + '@1.0.0', 'canary', credential=peer)
        tag_value('canary', '1.0.0')
        install(package_name + '@canary', '1.0.0', 'previous', peer)
        npm(work, 'dist-tag', 'add', package_name + '@1.1.0', 'canary', credential=peer)
        tag_value('canary', '1.1.0')
        install(package_name + '@canary', '1.1.0', 'current', peer)
        assert fetch(canary, peer, 'PUT', '')[0] == 400
        assert fetch(canary, peer, 'PUT', '8.8.8')[0] == 404
        assert fetch(canary, peer, 'DELETE')[0] == 403
        assert tags(peer)['canary'] == '1.1.0'

        if not args.base:
            race = route + '/concurrent'
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(fetch, race, peer, 'PUT', version) for version in ('1.0.0', '1.1.0')]
                assert all(future.result()[0] == 204 for future in futures)
            package_tags = [tag for row in rest('/packages?package_type=npm') for tag in row['tags']
                            if tag['name'] == 'concurrent']
            assert len(package_tags) == 1 and tags()['concurrent'] in ('1.0.0', '1.1.0')
            assert fetch(race, token, 'DELETE')[0] == 204

        rest(f"/members/{peer_user['id']}", 'PUT', {'access_level': 40})
        npm(work, 'dist-tag', 'rm', package_name, 'canary', credential=peer)
        tag_value('canary', None)
        assert fetch(canary, peer, 'DELETE')[0] == 404
        npm(work, 'dist-tag', 'add', package_name + '@1.0.0', 'latest', credential=peer)
        tag_value('latest', '1.0.0')
        install(package_name, '1.0.0', 'previous', peer)
        previous, = [row for row in rest('/packages?package_type=npm')
                     if row['name'] == package_name and row['version'] == '1.0.0']
        reassigned, = [tag for tag in previous['tags'] if tag['name'] == 'latest']
        assert reassigned['id'] == latest['id'] and reassigned['package_id'] == previous['id']
        assert reassigned['created_at'] == latest['created_at']
        assert fetch(route + '/latest', peer, 'DELETE')[0] == 204
        tag_value('latest', '2.0.0-beta.1')
        assert 'latest' not in {tag['name'] for row in rest('/packages?package_type=npm')
                                if row['name'] == package_name for tag in row['tags']}
        npm(work, 'dist-tag', 'add', package_name + '@1.1.0', 'latest', credential=peer)
        tag_value('latest', '1.1.0')

    def exercise_deprecation(peer_user):
        work = root / 'deprecation'
        work.mkdir()
        version = '1.0.0'
        spec = f'{package_name}@{version}'
        message = 'Use the current synthetic fixture instead'
        member = f"/members/{peer_user['id']}"
        rest(member, 'PUT', {'access_level': 30})
        npm(work, 'deprecate', spec, message, credential=peer, expected=False)
        assert 'deprecated' not in view()['versions'][version]
        rest(member, 'PUT', {'access_level': 40})
        npm(work, 'deprecate', spec, message, credential=peer)
        wait_for(lambda: view()['versions'][version].get('deprecated') == message,
                 'the deprecation message did not become visible', timeout=45)
        deprecated, = rest('/packages?package_type=npm&status=deprecated')
        assert (deprecated['name'], deprecated['version'], deprecated['status']) == (package_name, version, 'deprecated')
        install(spec, version, 'previous', peer)
        npm(work, 'deprecate', spec, '', credential=peer)
        wait_for(lambda: 'deprecated' not in view()['versions'][version],
                 'the deprecation message did not clear', timeout=45)
        assert rest('/packages?package_type=npm&status=deprecated') == []

    def exercise_runner():
        work = root / 'repo'
        smoke.git(env, 'init', '-b', 'main', work)
        (work / 'package.json').write_text('{"name":"runner-fixture","version":"1.0.0","private":true}')
        stage = work / 'runner-release'
        stage.mkdir()
        (stage / 'package.json').write_text(json.dumps({'name': package_name, 'version': '1.2.0'}))
        (stage / 'index.js').write_text('module.exports = "runner"\n')
        executable = shlex.quote(args.npm)
        (work / '.gitlab-ci.yml').write_text(f"""workflow:
  rules:
    - if: '$CI_PIPELINE_SOURCE == "api"'
npm_registry:
  tags: ['{label}']
  script:
    - |
      cat > .npmrc <<'NPMRC'
      registry={registry}
      @{scope}:registry={registry}
      //{registry.split('://', 1)[1]}:_authToken=${{CI_JOB_TOKEN}}
      NPMRC
      {executable} install {package_name}@1.1.0 --ignore-scripts --no-audit --no-fund --fetch-retries=0
      node -e 'if (require("{package_name}/package.json").version !== "1.1.0") process.exit(1)'
      {executable} publish ./runner-release --tag runner --ignore-scripts --fetch-retries=0
      {executable} dist-tag add {package_name}@1.1.0 runner-promoted --fetch-retries=0
      echo npm-registry-runner-verified
""")
        smoke.git(env, 'add', '.', cwd=work)
        smoke.git(env, '-c', 'user.name=Registry QA', '-c', 'user.email=qa@example.invalid',
                  'commit', '-m', 'Exercise the npm registry from a job', cwd=work)
        remote = base + '/' + project['path_with_namespace'] + '.git'
        smoke.git(env, 'push', remote, 'HEAD:refs/heads/main', cwd=work, credentials=smoke.auth(owner, token))
        wait_for(lambda: api(base, token, project_path + '/repository/branches/main')[0] == 200,
                 'Runner fixture branch was not ready')
        rest('/pipeline', 'POST', {'ref': 'main'}, 201)
        run_job(root, env, base, token, project['id'], 'main', label, args.runner, {'npm_registry'},
                trace_marker=b'npm-registry-runner-verified', pipeline_source='api')
        def changes_visible():
            published = visible('1.2.0')
            return published if published and published['dist-tags'].get('runner-promoted') == '1.1.0' else None

        published = wait_for(changes_visible, 'the Runner publication and tag did not become visible', timeout=45)
        assert published['dist-tags']['runner'] == '1.2.0'
        assert published['dist-tags']['runner-promoted'] == '1.1.0'

    try:
        publish(dependency_name, '1.0.0', 'dependency')
        publish(package_name, '1.0.0', 'previous', dependency=True)
        wait_for(lambda: visible('1.0.0'), 'first published version did not become installable', timeout=45)
        publish(package_name, '1.1.0', 'current', dependency=True)
        wait_for(lambda: visible('1.1.0'), 'new latest did not become installable', timeout=45)
        publish(package_name, '2.0.0-beta.1', 'beta', dependency=True, tag='beta')
        metadata = wait_for(lambda: visible('2.0.0-beta.1'), 'beta did not become installable', timeout=45)
        assert metadata['name'] == package_name
        assert set(metadata['versions']) == {'1.0.0', '1.1.0', '2.0.0-beta.1'}
        assert metadata['dist-tags'] == {'latest': '1.1.0', 'beta': '2.0.0-beta.1'}
        dist_tags = registry + '-/package/' + quote(package_name, safe='@') + '/dist-tags'
        status, tags = fetch(dist_tags, token)
        assert status == 200 and json.loads(tags) == metadata['dist-tags']
        version = metadata['versions']['1.1.0']
        assert version['dependencies'] == {dependency_name: '^1.0.0'}
        tarball = version['dist']['tarball']
        status, archive = fetch(tarball, token)
        assert status == 200 and archive.startswith(b'\x1f\x8b')
        assert version['dist']['shasum'] == sha1(archive).hexdigest()
        if not args.base:
            assert version['dist']['integrity'] == 'sha512-' + b64encode(sha512(archive).digest()).decode()
        for credential in (None, peer):
            for url in (metadata_url, tarball):
                assert fetch(url, credential)[0] in (401, 403, 404)

        peer_status, peer_user = api(base, peer, '/user')
        assert peer_status == 200
        rest('/members', 'POST', {'user_id': peer_user['id'], 'access_level': 20}, 201)
        assert view(peer)['dist-tags'] == metadata['dist-tags']
        assert fetch(tarball, peer) == (200, archive)
        publish(package_name, '3.0.0', 'forbidden', dependency=True, expected=False, credential=peer)
        assert not visible('3.0.0')
        install(package_name, '1.1.0', 'current', peer)
        install(package_name + '@beta', '2.0.0-beta.1', 'beta')

        rows = rest('/packages?package_type=npm')
        assert {row['name'] for row in rows} == {package_name, dependency_name}
        assert all(row['package_type'] == 'npm' for row in rows)
        assert rest('/packages?package_type=generic') == []
        published, = [row for row in rows if row['name'] == package_name and row['version'] == '1.1.0']
        latest, = published['tags']
        assert latest['name'] == 'latest' and latest['package_id'] == published['id']
        assert latest['project_id'] == project['id'] and latest['created_at'] and latest['updated_at']
        files = rest(f"/packages/{published['id']}/package_files")
        tgz, = [file for file in files if file['file_name'].endswith('.tgz')]
        assert tgz['file_name'] == f'{package_name}-1.1.0.tgz'
        assert tgz['file_sha1'] == sha1(archive).hexdigest()
        archive_sha256 = sha256(archive).hexdigest()
        if not args.base:
            assert tgz['file_sha256'] == archive_sha256

        if not args.base:
            publish(package_name, '1.1.0', 'replacement', dependency=True, expected=False)
            assert fetch(tarball, token)[1] == archive
            claimed = '3.2.0'
            rest('/packages/npm/' + quote(package_name, safe='@'), 'PUT', {
                'name': package_name,
                'versions': {claimed: {'name': package_name, 'version': claimed}},
                'dist-tags': {'latest': claimed},
                '_attachments': {f'{package_name}-{claimed}.tgz': {
                    'length': len(archive), 'data': b64encode(archive).decode(),
                }},
            }, 400)
            assert not visible(claimed) and view()['dist-tags'] == metadata['dist-tags']
            dash_name = f'@{scope}/-'
            publish(dash_name, '1.0.0', 'dash')
            status, body = fetch(registry + quote(dash_name, safe='@'), token)
            assert status == 200
            dash_url = json.loads(body)['versions']['1.0.0']['dist']['tarball']
            assert fetch(dash_url, token)[1].startswith(b'\x1f\x8b')
        exercise_tags(dist_tags, peer_user, latest)
        exercise_deprecation(peer_user)
        if args.runner:
            exercise_runner()

        # Previously authorized URLs and a fresh npm cache must respect revocation.
        tags_before_revocation = view()['dist-tags']
        rest(f"/members/{peer_user['id']}", 'DELETE', expected=204)
        for url in (metadata_url, dist_tags, tarball):
            assert fetch(url, peer)[0] in (401, 403, 404)
        denied = root / 'revoked'
        denied.mkdir()
        npm(denied, 'view', package_name + '@1.1.0', 'version', credential=peer, expected=False)
        assert fetch(tarball, token) == (200, archive)
        assert view()['dist-tags'] == tags_before_revocation

        return {'npm': subprocess.check_output([args.npm, '--version'], text=True).strip(),
                'revoked_member_denied_metadata_tags_and_tarball': True,
                'scoped_publish_and_latest_tag_move': True, 'prerelease_tag_install': True,
                'transitive_install_from_same_registry': True,
                'sha1_matches_the_download': True,
                'catalog_sha256': ('matched' if tgz['file_sha256'] == archive_sha256
                                   else 'absent' if not tgz['file_sha256'] else 'differs'),
                'sha512_integrity_returned': 'integrity' in version['dist'],
                'project_catalog_type_filter_and_tarball_sha1': True,
                'outsider_denied_reporter_reads_but_cannot_publish': True,
                'official_runner_install_and_publish_with_job_token': bool(args.runner),
                'official_runner_can_assign_a_dist_tag_with_job_token': bool(args.runner),
                'developer_creates_and_moves_tag_and_maintainer_can_remove': True,
                'maintainer_deprecates_while_version_remains_installable': True,
                'latest_install_follows_repointing_and_deleted_latest_falls_back': True,
                'bad_or_missing_versions_and_absent_tag_fail_without_changes': True,
                'concurrent_tag_updates_leave_one_pointer': True if not args.base else None,
                'inconsistent_tarball_manifest_rejected_atomically': True if not args.base else None,
                'duplicate_version_rejected_without_overwriting': True if not args.base else None}
    finally:
        rest('', 'DELETE', expected=202)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', help='Disposable stock CE with owner and peer credentials')
    parser.add_argument('--npm', default='npm')
    parser.add_argument('--runner', type=Path, help='Official GitLab Runner executable for the optional CI scenario')
    for field in ('upstream', 'output'):
        parser.add_argument('--' + field, type=Path, required=True)
    args = parser.parse_args()
    assert git(args.upstream, 'rev-parse', 'HEAD') == PIN
    with TemporaryDirectory(prefix='npm-project-registry-') as temporary:
        root = Path(temporary)
        env = os.environ.copy()
        with server(root, env, args.base) as (base, owner, token):
            result = exercise(root, env, base, owner, token, args)
    args.output.write_text(json.dumps(result, indent=2) + '\n')
