"""Compare how CI schedule updates affect an already stored next_run_at."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
from uuid import uuid4

from run import PIN, api, git, disposable_server, smoke

CRON = '0 9 15 1 *'
STORED_RUN = '2040-06-15T12:35:00.000Z'


def seed_next_run(env, ce_container, project, name, owner, schedules):
    numbers = sorted(int(schedule['id']) for schedule in schedules)
    project_id = int(project['id'])
    if ce_container:
        script = f"""
project = Project.find({project_id})
abort 'not a disposable private fixture' unless project.private? && project.path == {json.dumps(name)}
owner = User.find_by!(username: {json.dumps(owner)})
schedules = Ci::PipelineSchedule.where(project: project, owner: owner, id: {numbers})
abort 'unexpected CI schedule fixtures' unless schedules.count == {len(numbers)}
schedules.update_all(next_run_at: Time.iso8601({json.dumps(STORED_RUN)}))
"""
        subprocess.run(['docker', 'exec', '-i', ce_container, '/opt/gitlab/bin/gitlab-rails', 'runner', '-'],
                       input=script, text=True, capture_output=True, check=True, timeout=90)
    else:
        result = smoke.run(
            'psql', '-XqAt', env['DATABASE_URL'], '-c',
            f"UPDATE ci_pipeline_schedules AS s SET next_run_at='{STORED_RUN}' "
            f"FROM forge_projects AS p WHERE s.project_id=p.id AND p.api_id={project_id} "
            f"AND p.name='{name}' AND p.visibility='private' "
            f"AND s.id IN ({','.join(map(str, numbers))}) RETURNING s.id",
            env=env,
        )
        assert sorted(map(int, result.stdout.splitlines())) == numbers


def exercise(env, ce_container, base, owner, token):
    def call(path, method='GET', body=None, expected=200):
        status, result = api(base, token, path, method, body)
        assert status == expected, (method, path, status, expected)
        return result

    name = 'schedule-next-run-' + uuid4().hex[:8]
    project = call('/projects', 'POST', {'name': name, 'visibility': 'private',
                    'initialize_with_readme': True, 'default_branch': 'main'}, 201)
    scope = f"/projects/{project['id']}"
    schedules = scope + '/pipeline_schedules'
    cases = {
        'same_cron': (False, {'cron': CRON}, 'retained'),
        'same_timezone': (False, {'cron_timezone': 'UTC'}, 'retained'),
        'same_values_while_active': (True, {'description': 'updated', 'cron': CRON,
                                            'cron_timezone': 'UTC', 'active': True}, 'retained'),
        'disabled': (True, {'active': False, 'cron': CRON, 'cron_timezone': 'UTC'}, 'retained'),
        'remains_inactive': (False, {'active': False}, 'retained'),
        'changed_cron': (False, {'cron': '0 10 15 1 *'}, '10:03'),
        'changed_timezone': (False, {'cron_timezone': 'America/New_York'}, '14:03'),
        'reactivated': (False, {'active': True}, '09:03'),
    }
    try:
        fixtures = {
            case: call(schedules, 'POST', {'description': case, 'ref': 'refs/heads/main',
                       'cron': CRON, 'cron_timezone': 'UTC', 'active': active}, 201)
            for case, (active, _, _) in cases.items()
        }
        seed_next_run(env, ce_container, project, name, owner, fixtures.values())
        observations = {}
        for case, (active, changes, expected) in cases.items():
            path = schedules + f"/{fixtures[case]['id']}"
            assert call(path)['next_run_at'] == STORED_RUN, case
            updated = call(path, 'PUT', changes)
            actual = updated['next_run_at']
            assert call(path)['next_run_at'] == actual, case
            assert updated['active'] is changes.get('active', active), case
            if expected == 'retained':
                assert actual == STORED_RUN, (case, actual)
            else:
                parsed = datetime.fromisoformat(actual)
                assert datetime.now(timezone.utc) < parsed < datetime.fromisoformat(STORED_RUN), (case, actual)
                assert parsed.strftime('%H:%M') == expected, (case, actual)
            observations[case] = expected
        return observations
    finally:
        call(scope, 'DELETE', expected=202)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base')
    parser.add_argument('--ce-container', help='Disposable stock GitLab container backing --base')
    parser.add_argument('--upstream', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if bool(args.base) != bool(args.ce_container):
        parser.error('provide --base and --ce-container together for stock CE')
    assert git(args.upstream, 'rev-parse', 'HEAD') == PIN
    with disposable_server(args.base, prefix='forge-schedule-next-run-') as (root, env, base, owner, token):
        result = exercise(env, args.ce_container, base, owner, token)
    args.output.write_text(json.dumps(result, indent=2) + '\n')
