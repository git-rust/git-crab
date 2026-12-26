"""Compare push skip behavior using Git and the public pipeline API."""
import argparse
import json
from pathlib import Path
import time
import uuid
from urllib.parse import urlencode

from run import api, disposable_server, smoke


def exercise(root, env, base, owner, token, project_path):
    prefix = 'skip-' + uuid.uuid4().hex[:8]
    if project_path:
        code, project = api(base, token, '/projects/' + project_path.replace('/', '%2F'))
        assert code == 200, code
    else:
        code, project = api(base, token, '/projects', 'POST', {
            'name': prefix, 'visibility': 'private', 'default_branch': 'main',
            'auto_devops_enabled': False,
        })
        assert code == 201, code
    scope = f"/projects/{project['id']}"
    remote = f"{base}/{project['path_with_namespace']}.git"
    credentials = smoke.auth(owner, token)
    work = root / 'repo'
    smoke.git(env, 'init', '-b', 'main', work)
    config = work / '.gitlab-ci.yml'
    config.write_text(f'hello:\n  tags: [{prefix}]\n  script: echo hello\n')
    smoke.git(env, 'add', '.', cwd=work)

    def commit(message):
        smoke.git(env, '-c', 'user.name=CI QA', '-c', 'user.email=qa@example.test',
                  'commit', '-a', '--allow-empty', '-m', message, cwd=work)
        return smoke.git(env, 'rev-parse', 'HEAD', cwd=work).stdout.decode().strip()

    def push(*args):
        smoke.git(env, 'push', *args, cwd=work, credentials=credentials)

    def pipelines(ref, source='push'):
        code, rows = api(base, token, scope + '/pipelines?' + urlencode({'ref': ref, 'source': source}))
        assert code == 200, code
        return rows

    def check(ref, sha, state, jobs, source='push'):
        limit = time.monotonic() + 45
        while time.monotonic() < limit:
            rows = pipelines(ref, source)
            if rows:
                item, = rows
                code, entries = api(base, token, scope + f"/pipelines/{item['id']}/jobs")
                assert code == 200, code
                if item['status'] in state and len(entries) == jobs:
                    assert item['sha'] == sha and item['ref'] == ref and item['source'] == source
                    return {'status': item['status'], 'jobs': len(entries)}
            time.sleep(.25)
        raise AssertionError(f'{ref} expected {state} and {jobs} jobs, saw {rows}')

    normal = commit('Valid CI configuration')
    normal_ref = prefix if project_path else 'main'
    push(remote, 'HEAD:refs/heads/' + normal_ref)
    scheduled = ('pending', 'running', 'success')
    report = {'normal': check(normal_ref, normal, scheduled, 1)}

    branch, tag = prefix + '-option', prefix + '-option-tag'
    push('-o', 'ci.skip', remote, 'HEAD:refs/heads/' + branch, 'HEAD:refs/tags/' + tag)
    report['branch_option'] = check(branch, normal, ('skipped',), 0)
    report['tag_option'] = check(tag, normal, ('skipped',), 0)

    for key, separator in [('body', '[sKip-CI]'), ('underscore', '[ci_SKIP]'),
                           ('two_spaces', '[ci  skip]')]:
        message = 'Headline followed by a body\n\nDetails ' + separator
        sha = commit(message)
        ref = prefix + '-' + key
        push(remote, 'HEAD:refs/heads/' + ref)
        report[key] = check(ref, sha, scheduled if key == 'two_spaces' else ('skipped',),
                            1 if key == 'two_spaces' else 0)
        if key == 'body':
            status, pipeline = api(base, token, scope + '/pipeline', 'POST', {'ref': ref})
            assert status == 201 and pipeline['sha'] == sha, (status, pipeline)
            report['manual_api_ignores_message'] = check(ref, sha, scheduled, 1, source='api')

    config.write_text('invalid: file: file')
    sha = commit('Invalid configuration [ci skip]')
    ref = prefix + '-invalid'
    push(remote, 'HEAD:refs/heads/' + ref)
    report['invalid_config_skipped'] = check(ref, sha, ('skipped',), 0)

    config.unlink()
    commit('No configuration [ci skip]')
    ref = prefix + '-no-config'
    push(remote, 'HEAD:refs/heads/' + ref)
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        assert pipelines(ref) == [], 'a skipped push without CI configuration created a pipeline'
        time.sleep(.25)
    report['missing_config_has_no_pipeline'] = True
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', help='A disposable CE instance with QA_USERNAME and QA_TOKEN')
    parser.add_argument('--project', help='An existing private test project on the disposable CE')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    with disposable_server(args.base, prefix='ci-skip-') as (root, env, base, owner, token):
        report = exercise(root, env, base, owner, token, args.project)
    if args.output:
        args.output.write_text(json.dumps(report, indent=2) + '\n')
    print('PASS: skipped push and tag pipelines, commit directives, invalid or absent configuration, and API runs')
