"""Compare due schedule behavior when its branch becomes protected and is reopened."""

import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
from uuid import uuid4

from ci_deployments import wait_for
from ci_rules import run_job
from run import PIN, api, git, disposable_server, smoke


def exercise(args, root, env, base, owner, token):
    label = 'schedule-protection-' + uuid4().hex[:8]

    def call(path, method='GET', body=None, status=200, credential=token):
        observed, result = api(base, credential, path, method, body)
        assert observed == status, (method, path, observed, status)
        return result

    with ExitStack() as cleanup:
        peer_name = label + '-peer'
        if args.base:
            peer = call('/users', 'POST', {
                'name': peer_name, 'username': peer_name, 'email': peer_name + '@example.test',
                'force_random_password': True, 'skip_confirmation': True,
            }, 201)
            cleanup.callback(call, f"/users/{peer['id']}?hard_delete=true", 'DELETE', status=204)
            peer_token = call(f"/users/{peer['id']}/personal_access_tokens", 'POST',
                              {'name': label, 'scopes': ['api']}, 201)['token']
            cleanup.callback(call, '/user', status=401, credential=peer_token)
            cleanup.callback(call, '/personal_access_tokens/self', 'DELETE', status=204, credential=peer_token)
        else:
            peer_token = smoke.run(smoke.BINARY, 'create-user', peer_name, env=env).stdout.decode().strip()
            peer = call('/user', credential=peer_token)
        assert call('/user', credential=peer_token)['id'] == peer['id']
        project = call('/projects', 'POST', {
            'name': label, 'visibility': 'private', 'initialize_with_readme': True,
            'default_branch': 'main', 'auto_devops_enabled': False,
        }, 201)
        project_id = int(project['id'])
        scope = f'/projects/{project_id}'
        cleanup.callback(call, scope, 'DELETE', status=202)
        call(scope + '/members', 'POST', {'user_id': peer['id'], 'access_level': 30}, 201)

        work = root / 'checkout'
        smoke.git(env, 'init', '-b', 'main', work)
        marker = b'reopened-ref-ran-as-schedule-owner'
        (work / '.gitlab-ci.yml').write_text(json.dumps({
            'workflow': {'rules': [{'if': '$CI_PIPELINE_SOURCE == "schedule"'}]},
            'scheduled': {'tags': [label], 'script': [
                'test "$CI_PIPELINE_SOURCE" = schedule',
                f'test "$GITLAB_USER_LOGIN" = "{peer_name}"',
                f'echo {marker.decode()}',
            ]},
        }))
        smoke.git(env, 'add', '.', cwd=work)
        smoke.git(env, '-c', 'user.name=Schedule QA', '-c', 'user.email=ci@example.test',
                  'commit', '-m', 'Add a schedule-only Runner job', cwd=work)
        sha = git(work, 'rev-parse', 'HEAD')
        remote = base + '/' + project['path_with_namespace'] + '.git'
        smoke.git(env, 'push', remote, 'HEAD:refs/heads/' + label, cwd=work, credentials=smoke.auth(owner, token))
        wait_for(lambda: api(base, token, scope + '/repository/branches/' + label)[0] == 200,
                 'schedule branch is not visible')

        initial = call(scope + '/pipeline_schedules', 'POST', {
            'description': label, 'ref': 'refs/heads/' + label, 'cron': '0 9 15 1 *', 'cron_timezone': 'UTC',
        }, 201, credential=peer_token)
        number = int(initial['id'])
        path = scope + f'/pipeline_schedules/{number}'
        protection = scope + '/protected_branches'
        call(protection, 'POST', {'name': label, 'push_access_level': 40, 'merge_access_level': 40}, 201)
        assert call(scope + f"/members/all/{peer['id']}")['access_level'] == 30
        manual_status, _ = api(base, peer_token, path + '/play', 'POST')
        assert manual_status == 403, manual_status
        assert call(path + '/pipelines') == []

        def due_occurrence():
            if args.base:
                script = f"""
entry = Ci::PipelineSchedule.find_by!(id: {number}, project_id: {project_id})
abort 'unexpected schedule fixture' unless entry.active? &&
  entry.project.private? && entry.project.path == {json.dumps(label)} &&
  entry.owner.username == {json.dumps(peer_name)}
entry.update_column(:next_run_at, 2.seconds.ago)
RunPipelineScheduleWorker.new.perform(entry.id, entry.owner_id, {{'scheduling' => true}})
"""
                subprocess.run(['docker', 'exec', '-i', args.ce_container,
                                '/opt/gitlab/bin/gitlab-rails', 'runner', '-'],
                               input=script, text=True, capture_output=True, check=True, timeout=90)
            else:
                updated = smoke.run(
                    'psql', '-XqAt', '-v', 'ON_ERROR_STOP=1', env['DATABASE_URL'], '-c',
                    "UPDATE ci_pipeline_schedules AS s SET next_run_at=now()-interval '2 seconds' "
                    f"FROM forge_projects p WHERE s.project_id=p.id AND p.api_id={project_id} AND s.id={number} "
                    f"AND p.name='{label}' AND p.visibility='private' AND s.owner='{peer_name}' AND s.active "
                    'RETURNING s.id', env=env,
                ).stdout.strip()
                assert int(updated) == number

            def advanced():
                item = call(path)
                return item if datetime.fromisoformat(item['next_run_at']) > datetime.now(timezone.utc) else None

            return wait_for(advanced, 'due occurrence did not advance next_run_at')

        denied_run = due_occurrence()
        assert denied_run['owner']['id'] == peer['id']
        assert denied_run['active'], 'ref denial deactivated an eligible schedule owner'
        assert call(path + '/pipelines') == [], 'protected branch ran a schedule owned by a developer'

        call(protection + '/' + label, 'DELETE', status=204)
        recovered = due_occurrence()
        assert recovered['active'] and recovered['owner']['id'] == peer['id']
        item, = wait_for(lambda: call(path + '/pipelines'), 'reopened ref produced no scheduled pipeline')
        assert item['source'] == 'schedule' and item['sha'] == sha
        run_job(root, env, base, token, project_id, label, label, args.runner, {'scheduled'},
                trace_marker=marker, pipeline_source='schedule')
        wait_for(lambda: call(scope + f"/pipelines/{item['id']}")['status'] == 'success',
                 'completed Runner job did not update pipeline')
        assert [row['id'] for row in call(path + '/pipelines')] == [item['id']]
        return {
            'manual_play_refused_for_developer_on_protected_branch': True,
            'denied_automatic_occurrence_advances_next_run_without_creating_pipeline': True,
            'eligible_owner_membership_and_active_schedule_survive_ref_denial': True,
            'reopened_branch_runs_on_next_occurrence_as_schedule_owner': True,
            'official_runner_completed_the_recovered_occurrence': True,
        }


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base')
    parser.add_argument('--ce-container', help='Disposable stock GitLab container backing --base')
    parser.add_argument('--upstream', type=Path, required=True)
    parser.add_argument('--runner', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if bool(args.base) != bool(args.ce_container):
        parser.error('provide --base and --ce-container together for stock CE')
    assert git(args.upstream, 'rev-parse', 'HEAD') == PIN
    args.runner = args.runner.resolve()
    with disposable_server(args.base, prefix='forge-schedule-protection-') as (root, env, base, owner, token):
        result = exercise(args, root, env, base, owner, token)
    args.output.write_text(json.dumps(result, indent=2) + '\n')
