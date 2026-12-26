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
    job_ids = {rest_job['id'], graphql_job['id']}
    assert len(job_ids) == 2

    def bridges():
        rows = call('GET', route)
        assert len(rows) == 2 and {row['id'] for row in rows} == job_ids
        return {row['id']: row for row in rows}

    def target_ids():
        return {row['id'] for row in call('GET', dest + '/pipelines')}

    initial = target_ids()

    def unchanged():
        assert all(job['status'] == 'manual' and job['downstream_pipeline'] is None
                   for job in bridges().values())
        assert target_ids() == initial

    def play_rest():
        code, _ = api(base, peer_token, f"{src}/jobs/{rest_job['id']}/play", 'POST')
        return code

    def play_graphql(allowed):
        payload = peer_json('/api/graphql', {
            'query': 'mutation($id: CiProcessableID!) { jobPlay(input:{id:$id}) { job { id } errors } }',
            'variables': {'id': gid},
        })
        mutation = payload.get('data', {}).get('jobPlay')
        if allowed:
            assert mutation == {'job': {'id': gid}, 'errors': []}, payload
        else:
            assert mutation is None and payload.get('errors'), payload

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
        assert {job['id'] for job in jobs} == {f"gid://gitlab/Ci::Bridge/{key}" for key in job_ids}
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
        if allowed:
            # Both IDs were just listed as playable. A client can retain them
            # while an administrator independently revokes the target grant.
            call('DELETE', dest + f"/members/{peer['id']}", expected=204)
            role = 'revoked'
        outcome[role] = play_rest()
        assert outcome[role] == 403, role
        unchanged()
        play_graphql(False)
        unchanged()

    call('POST', dest + '/members', {'user_id': peer['id'], 'access_level': 40}, 201)
    linked = {}

    def check_link(played):
        child = wait(lambda: bridges()[played['id']]['downstream_pipeline'])
        assert child['id'] not in initial and child['id'] not in linked.values()
        linked[played['id']] = child['id']
        assert target_ids() == initial | set(linked.values())
        for job_id, job in bridges().items():
            if job_id not in linked:
                assert job['status'] == 'manual' and job['downstream_pipeline'] is None
                continue
            downstream = job['downstream_pipeline']
            assert downstream['id'] == linked[job_id]
            target_row = call('GET', dest + f"/pipelines/{linked[job_id]}")
            for row in (downstream, target_row):
                assert (row['id'], row['project_id'], row['ref'], row['source']) == (
                    linked[job_id], target['id'], 'restricted', 'pipeline')

    outcome['maintainer'] = play_rest()
    assert outcome['maintainer'] == 200
    check_link(rest_job)
    play_graphql(True)
    check_link(graphql_job)
    return {'statuses': outcome, 'target_pipelines': len(linked), 'projection_checked': True,
            'revocation_checked': True}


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
