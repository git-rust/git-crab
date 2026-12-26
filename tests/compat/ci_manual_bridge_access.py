"""Verify manual cross-project Play authorizes the target before enqueueing."""

import argparse
from contextlib import ExitStack
import json
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import uuid4

from ci_manual_bridge import wait
from run import PIN, api, disposable_server, smoke


def exercise(root, env, base, user, token, peer_token, cleanup, *, forge_ui=False):
    label = 'ci-bridge-access-' + uuid4().hex[:8]

    def call(method, path, body=None, expected=200):
        code, data = api(base, token, path, method, body)
        assert code == expected, (method, path, code, expected)
        return data

    def create(suffix, branch, config):
        project = call('POST', '/projects', {'name': label + '-' + suffix, 'visibility': 'private',
                       'initialize_with_readme': True}, 201)
        scope = f"/projects/{project['id']}"
        cleanup.callback(call, 'DELETE', scope, expected=202)
        checkout = root / suffix
        smoke.git(env, 'init', '-b', branch, checkout)
        (checkout / '.gitlab-ci.yml').write_text(config)
        smoke.git(env, 'add', '.', cwd=checkout)
        smoke.git(env, '-c', 'user.name=CI fixture', '-c', 'user.email=ci@example.invalid',
                  'commit', '-m', 'Manual cross-project trigger', cwd=checkout)
        remote = base + '/' + project['path_with_namespace'] + '.git'
        smoke.git(env, 'push', remote, 'HEAD:refs/heads/' + branch, cwd=checkout,
                  credentials=smoke.auth(user, token))
        return project, scope

    target, dest = create('target', 'restricted',
                           'workflow: {rules: [{if: \'$CI_PIPELINE_SOURCE == "pipeline"\'}]}\n'
                           'child: {when: manual, allow_failure: false, script: echo verified}\n')
    call('POST', dest + '/protected_branches', {
        'name': 'restricted', 'push_access_level': 40, 'merge_access_level': 40,
    }, 201)
    definition = f'''  when: manual
  allow_failure: false
  variables:
    TARGET_PROJECT: {target['path_with_namespace']}
    TARGET_REF: restricted
  trigger:
    project: $TARGET_PROJECT
    branch: $TARGET_REF
    forward: {{yaml_variables: false}}
'''
    source, src = create('source', 'ready', 'first:\n' + definition + 'second:\n' + definition)
    code, peer = api(base, peer_token, '/user')
    assert code == 200
    call('POST', src + '/members', {'user_id': peer['id'], 'access_level': 30}, 201)
    query = urlencode({'ref': 'ready', 'source': 'push'})
    pipeline, = wait(lambda: call('GET', src + '/pipelines?' + query))
    route = f"{src}/pipelines/{pipeline['id']}/trigger_jobs"

    def manual():
        rows = call('GET', route)
        if len(rows) == 2 and all(job['status'] == 'manual' for job in rows):
            return sorted(rows, key=lambda row: row['name'])
        return None

    rest_job, graphql_job = wait(manual)
    gid = f"gid://gitlab/Ci::Bridge/{graphql_job['id']}"

    def peer_json(path, body=None):
        request = Request(base + path, headers={'PRIVATE-TOKEN': peer_token, 'Content-Type': 'application/json'},
                          data=json.dumps(body).encode() if body is not None else None)
        with urlopen(request, timeout=20) as response:
            return json.load(response)

    graph = '''query($path: ID!, $iid: ID!) { project(fullPath: $path) { pipeline(iid: $iid) {
      stages { nodes { groups { nodes { jobs { nodes {
        id playable canPlayJob detailedStatus { action { icon } }
      } } } } } }
    } } }'''
    outcome = {}
    for role, level in (('none', None), ('reporter', 20), ('developer', 30), ('maintainer', 40)):
        if level == 20:
            call('POST', dest + '/members', {'user_id': peer['id'], 'access_level': level}, 201)
        elif level:
            call('PUT', dest + f"/members/{peer['id']}", {'access_level': level})
        allowed = role == 'maintainer'
        projection = peer_json('/api/graphql', {'query': graph, 'variables': {
            'path': source['path_with_namespace'], 'iid': str(pipeline['iid']),
        }})
        assert not projection.get('errors'), projection
        stages = projection['data']['project']['pipeline']['stages']['nodes']
        jobs = [job for stage in stages for group in stage['groups']['nodes'] for job in group['jobs']['nodes']]
        assert len(jobs) == 2, jobs
        for job in jobs:
            assert job['playable'] and job['canPlayJob'] is allowed, job
            action = job['detailedStatus']['action']
            assert (action is not None and action['icon'] == 'play') == allowed, job
        if forge_ui:
            ui = f"/api/ui/projects/{source['id']}"
            row, = peer_json(ui + '/pipeline-list?ref=ready')['pipelines']
            assert row['has_manual_actions'] is allowed
            stages = peer_json(ui + f"/pipelines/{pipeline['id']}/stages")
            assert stages['can_manage'] and len(stages['jobs']) == 2
            assert all(job['playable'] is allowed for job in stages['jobs'])
        code, _ = api(base, peer_token, f"{src}/jobs/{rest_job['id']}/play", 'POST')
        payload = peer_json('/api/graphql', {
            'query': 'mutation($id: CiProcessableID!) { jobPlay(input:{id:$id}) { job { id } errors } }',
            'variables': {'id': gid},
        })
        mutation = payload.get('data', {}).get('jobPlay')
        if allowed:
            assert code == 200 and mutation == {'job': {'id': gid}, 'errors': []}, (code, payload)
        else:
            assert code == 403 and mutation is None and payload.get('errors'), (role, code, payload)
            assert all(job['status'] == 'manual' and job['downstream_pipeline'] is None
                       for job in call('GET', route))
        outcome[role] = code
    wait(lambda: all(job['downstream_pipeline'] for job in call('GET', route)))
    target_pipelines = call('GET', dest + '/pipelines?' + urlencode({'ref': 'restricted', 'source': 'pipeline'}))
    assert len(target_pipelines) == 2
    return {'statuses': outcome, 'target_pipelines': len(target_pipelines), 'projection_checked': True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', help='Disposable pinned GitLab CE with QA_USERNAME, QA_TOKEN and QA_PEER_TOKEN')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    with disposable_server(args.base, prefix='f30br-') as (root, env, base, user, token):
        if args.base:
            code, version = api(base, token, '/version')
            assert code == 200 and version['version'] == '19.6.2' and PIN.startswith(version['revision'])
            peer = env['QA_PEER_TOKEN']
        else:
            peer = smoke.run(smoke.BINARY, 'create-user', 'peer', env=env).stdout.decode().strip()
        with ExitStack() as cleanup:
            result = exercise(root, env, base, user, token, peer, cleanup, forge_ui=not args.base)
    content = json.dumps(result, indent=2) + '\n'
    if args.output:
        args.output.write_text(content)
    print(content, end='')


if __name__ == '__main__':
    main()
