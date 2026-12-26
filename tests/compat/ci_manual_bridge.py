"""Compare manual trigger jobs using Git push and the REST Jobs API."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
from pathlib import Path
import time
from urllib.parse import urlencode
from uuid import uuid4

from run import PIN, api, disposable_server, smoke


def wait(check, diagnostic=None):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.25)
    if diagnostic:
        raise AssertionError(diagnostic())
    raise AssertionError('Pipeline or downstream did not reach its expected state')


def wait_for_bridge(call, route, expected_status):
    path = route + '/trigger_jobs'
    last = 'empty'

    def find_bridge():
        nonlocal last
        jobs = call('GET', path)
        if jobs == []:
            last = 'empty'
            return None
        assert isinstance(jobs, list) and len(jobs) == 1, f'{path}: expected one trigger job'
        job = jobs[0]
        last = job['status']
        return job if last == expected_status else None

    return wait(find_bridge, lambda: f'{path}: expected {expected_status} within 30s, last result {last}')


def exercise(root, env, base, user, token, cleanup, *, strict_enqueue=True):
    label = 'ci-manual-bridge-' + uuid4().hex[:8]

    def call(method, path, body=None, expected=200):
        status, data = api(base, token, path, method, body)
        assert status == expected, (method, path, status, expected)
        return data

    project = call('POST', '/projects', {'name': label, 'visibility': 'private',
                   'initialize_with_readme': True}, 201)
    scope = f"/projects/{project['id']}"
    cleanup.callback(call, 'DELETE', scope, expected=202)
    remote = base + '/' + project['path_with_namespace'] + '.git'
    report = {}
    for case, policy, bridge_status, after_status in (
        ('required', '  when: manual\n  allow_failure: false\n', 'manual', 'created'),
        ('optional', '  when: manual\n', 'manual', 'pending'),
        ('rules', '  rules: [{when: manual}]\n', 'manual', 'created'),
        ('waiting-for-child', '', 'manual', 'created'),
    ):
        branch = label + '-' + case
        mirror = case == 'waiting-for-child'
        checkout = root / case
        smoke.git(env, 'init', '-b', branch, checkout)
        (checkout / 'child.yml').write_text(
            'child: {when: manual, allow_failure: false, script: echo verified}\n')
        trigger = '    include: child.yml\n' + ('    strategy: mirror\n' if mirror else '')
        (checkout / '.gitlab-ci.yml').write_text(
            'stages: [trigger, verify]\nbridge:\n  stage: trigger\n' + policy + '  trigger:\n' + trigger
            + f'after: {{stage: verify, tags: [{label}], script: echo verified}}\n')
        smoke.git(env, 'add', '.', cwd=checkout)
        smoke.git(env, '-c', 'user.name=CI fixture', '-c', 'user.email=ci@example.invalid',
                  'commit', '-m', 'Manual bridge fixture', cwd=checkout)
        smoke.git(env, 'push', remote, 'HEAD:refs/heads/' + branch, cwd=checkout,
                  credentials=smoke.auth(user, token))
        pipeline, = wait(lambda: call('GET', scope + '/pipelines?' + urlencode({'ref': branch})))
        route = f"{scope}/pipelines/{pipeline['id']}"

        bridge = wait_for_bridge(call, route, bridge_status)
        job, = call('GET', route + '/jobs')
        assert job['name'] == 'after' and job['status'] == after_status, (case, job['status'])
        assert bridge['allow_failure'] == (case == 'optional')
        bridge_path = f"{scope}/jobs/{bridge['id']}"
        call('GET', bridge_path, expected=404)
        if mirror:
            linked = bridge['downstream_pipeline']['id']
            call('POST', bridge_path + '/play', expected=400)
            unchanged, = call('GET', route + '/trigger_jobs')
            assert unchanged['downstream_pipeline']['id'] == linked
        else:
            assert bridge['downstream_pipeline'] is None
            assert call('GET', route)['status'] == ('pending' if case == 'optional' else 'manual')
            if case == 'required':
                with ThreadPoolExecutor(max_workers=4) as clients:
                    attempts = list(clients.map(lambda _: api(base, token, bridge_path + '/play', 'POST'), range(4)))
                attempt_codes = sorted(code for code, _ in attempts)
                assert 200 in attempt_codes, attempt_codes
                if strict_enqueue:
                    assert attempt_codes == [200, 400, 400, 400], attempt_codes
                played = next(payload for code, payload in attempts if code == 200)
            else:
                played = call('POST', bridge_path + '/play')
            assert played['id'] == bridge['id'] and played['status'] in {'pending', 'success'}

            def released():
                item, = call('GET', route + '/trigger_jobs')
                next_job, = call('GET', route + '/jobs')
                return item['downstream_pipeline'] if item['status'] == 'success' and next_job['status'] == 'pending' else None

            downstream = wait(released)
            downstream_path = f"{scope}/pipelines/{downstream['id']}"
            child, = wait(lambda: call('GET', downstream_path + '/jobs'))
            assert child['name'] == 'child' and child['status'] == 'manual'
            assert call('GET', downstream_path)['source'] == 'parent_pipeline'
            call('POST', bridge_path + '/play', expected=400)
            same_branch = urlencode({'ref': branch, 'source': 'parent_pipeline'})
            assert [item['id'] for item in call('GET', scope + '/pipelines?' + same_branch)] == [downstream['id']]

        report[case] = {'initial_bridge': bridge['status'], 'after': after_status,
                        'playable': not mirror, 'repeat_play_rejected': True}
        if case == 'required':
            report[case]['parallel_play_statuses'] = attempt_codes
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', help='URL of the disposable pinned GitLab CE instance')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    with disposable_server(args.base, prefix='f30br-') as (root, env, base, user, token):
        if args.base:
            code, version = api(base, token, '/version')
            assert code == 200 and version['version'] == '19.6.2' and PIN.startswith(version['revision'])
        with ExitStack() as cleanup:
            result = exercise(root, env, base, user, token, cleanup, strict_enqueue=not args.base)
    content = json.dumps(result, indent=2) + '\n'
    if args.output:
        args.output.write_text(content)
    print(content, end='')


if __name__ == '__main__':
    main()
