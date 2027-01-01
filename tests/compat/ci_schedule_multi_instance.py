"""Race two real scheduler workers while preserving the sole Serve storage lease."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from uuid import uuid4

from ci_deployments import wait_for
from ci_rules import run_job
from ci_schedule_owner_check_restart import lock_schedule
from run import api, git, smoke


def exercise(root, env, worker_test, runner):
    owner, peer = 'schedule-race-owner', 'schedule-race-peer'
    branch = 'schedule-race-' + uuid4().hex[:8]
    with smoke.cluster(root, env) as db:
        env['DATABASE_URL'] = db
        token = smoke.run(smoke.BINARY, 'create-user', owner, env=env).stdout.decode().strip()
        peer_token = smoke.run(smoke.BINARY, 'create-user', peer, env=env).stdout.decode().strip()

        def call(base, path, method='GET', body=None, expected=200, credential=token):
            status, payload = api(base, credential, path, method, body)
            assert status == expected, (method, path, status, expected)
            return payload

        def sql(query):
            return smoke.run('psql', '-XqAt', '-v', 'ON_ERROR_STOP=1', db, '-c', query,
                             env=env).stdout.decode().splitlines()

        repos = root / 'repos'
        with smoke.application(root, env, repos=repos) as base:
            project = call(base, '/projects', 'POST', {
                'name': branch, 'visibility': 'private', 'initialize_with_readme': True,
                'default_branch': 'main', 'auto_devops_enabled': False,
            }, 201)
            scope = f"/projects/{project['id']}"
            peer_id = call(base, '/user', credential=peer_token)['id']
            call(base, scope + '/members', 'POST', {'user_id': peer_id, 'access_level': 30}, 201)

            checkout = root / 'checkout'
            smoke.git(env, 'init', '-b', 'main', checkout)
            marker = b'schedule-race-runner-verified'
            (checkout / '.gitlab-ci.yml').write_text(json.dumps({
                'workflow': {'rules': [{'if': '$CI_PIPELINE_SOURCE == "schedule"'}]},
                'scheduled': {'tags': [branch], 'script': [
                    'test "$CI_PIPELINE_SOURCE" = schedule',
                    f'echo {marker.decode()}',
                ]},
            }))
            smoke.git(env, 'add', '.', cwd=checkout)
            smoke.git(env, '-c', 'user.name=Schedule QA', '-c', 'user.email=ci@example.test',
                      'commit', '-m', 'Schedule race fixture', cwd=checkout)
            sha = git(checkout, 'rev-parse', 'HEAD')
            remote = base + '/' + project['path_with_namespace'] + '.git'
            smoke.git(env, 'push', remote, f'HEAD:refs/heads/{branch}', cwd=checkout,
                      credentials=smoke.auth(owner, token))

            def schedule(name, credential):
                return call(base, scope + '/pipeline_schedules', 'POST', {
                    'description': name, 'ref': 'refs/heads/' + branch,
                    'cron': '0 9 15 1 *', 'cron_timezone': 'UTC',
                }, 201, credential=credential)

            due = schedule('due', token)
            revoked = schedule('revoked', peer_token)
            assert revoked['owner']['id'] == peer_id and revoked['active']

            duplicate = root / 'duplicate'
            duplicate.mkdir()
            try:
                with smoke.application(duplicate, env, repos=repos):
                    raise AssertionError('a second Serve acquired the repository storage')
            except RuntimeError as error:
                assert 'repository directory is in use' in str(error), error

        due_id, revoked_id = int(due['id']), int(revoked['id'])
        project_id = int(project['id'])
        schedule_root = scope + '/pipeline_schedules'
        due_path, revoked_path = f'{schedule_root}/{due_id}', f'{schedule_root}/{revoked_id}'
        assert sql("DELETE FROM members m USING forge_projects p WHERE p.id=m.project_id "
                   f"AND p.api_id={project_id} AND m.username='{peer}' RETURNING m.username") == [peer]
        assert sql("UPDATE ci_pipeline_schedules SET next_run_at=now()-interval '1 second' "
                   f"WHERE id={due_id} RETURNING id") == [str(due_id)]
        pending_query = f"SELECT queued_at FROM ci_schedule_owner_checks WHERE owner='{peer}'"
        pending = sql(pending_query)
        assert len(pending) == 1
        replicas = ('schedule-replica-a', 'schedule-replica-b')

        def replica(name):
            return smoke.process([
                worker_test, '--ignored', '--exact', 'v4::pipeline_schedules::tests::schedule_worker_fixture',
            ], env | {
                'FORGE_SCHEDULE_TEST_DATABASE_URL': db + '&application_name=' + name,
                'FORGE_SCHEDULE_TEST_REPOS': str(repos),
                'FORGE_SCHEDULE_TEST_ORIGIN': base,
            }, root / (name + '.log'))

        def blocked_workers():
            return sql("SELECT count(DISTINCT application_name) FROM pg_stat_activity "
                       "WHERE application_name IN ('schedule-replica-a','schedule-replica-b') "
                       "AND wait_event_type='Lock' AND query LIKE '%ci_pipeline_schedules s JOIN accounts a%' "
                       "AND query LIKE '%FOR UPDATE OF s%'")

        def occurrences():
            return sql(f'SELECT id FROM ci_pipelines WHERE schedule_id={due_id} ORDER BY id')

        with (lock_schedule(db, env, revoked_id) as release_revoked,
              lock_schedule(db, env, due_id) as release_due,
              replica(replicas[1]) as survivor):
            with replica(replicas[0]) as first:
                def both_waiting():
                    for name, process in zip(replicas, (first, survivor), strict=True):
                        assert process.poll() is None, (root / (name + '.log')).read_text()
                    return blocked_workers() == ['2']

                wait_for(both_waiting, 'both workers did not claim the due schedule')
                assert first.pid != survivor.pid and occurrences() == []
                assert sql(pending_query) not in (pending, [])
                assert sql(f'SELECT active FROM ci_pipeline_schedules WHERE id={revoked_id}') == ['t']

                release_due()
                wait_for(lambda: len(occurrences()) == 1,
                         'due schedule did not create a single pipeline')
                wait_for(lambda: blocked_workers() == ['0'], 'an occurrence worker remained blocked')
                occurrence, = occurrences()
                assert sql(f'SELECT source,sha FROM ci_pipelines WHERE id={int(occurrence)}') == [f'schedule|{sha}']
                next_run = datetime.fromisoformat(sql(
                    f'SELECT next_run_at FROM ci_pipeline_schedules WHERE id={due_id}')[0])
                assert next_run > datetime.now(timezone.utc)

            release_revoked()
            wait_for(lambda: sql(f'SELECT active FROM ci_pipeline_schedules WHERE id={revoked_id}') == ['f'],
                     'remaining worker did not drain the persisted revocation')
            assert survivor.poll() is None
            assert sql(pending_query) == []

        with smoke.application(root, env, repos=repos) as restarted:
            assert call(restarted, revoked_path)['next_run_at'] == revoked['next_run_at']
            assert call(restarted, revoked_path + '/pipelines') == []
            assert occurrences() == [occurrence]
            run_job(root, env, restarted, token, project_id, branch, branch, runner, {'scheduled'},
                    trace_marker=marker, pipeline_source='schedule')
            assert call(restarted, scope + f'/pipelines/{occurrence}')['status'] == 'success'
            assert [row['id'] for row in call(restarted, due_path + '/pipelines')] == [int(occurrence)]
    return {
        'second_serve_refuses_the_same_repository_directory': True,
        'scheduler_processes_observed_waiting_on_the_same_due_row': 2,
        'due_occurrence_created_one_pipeline_with_advanced_next_run': True,
        'official_runner_completed_the_shared_occurrence': True,
        'queued_revocation_survived_restart_and_a_locked_schedule': True,
        'remaining_worker_deactivated_without_changing_next_run_or_launching': True,
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--worker-test', required=True, type=Path)
    parser.add_argument('--runner', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='forge-schedule-replicas-') as directory:
        result = exercise(Path(directory), os.environ.copy(), args.worker_test.resolve(), args.runner.resolve())
    args.output.write_text(json.dumps(result, indent=2) + '\n')
