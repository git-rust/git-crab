"""Compare a due pipeline schedule across project archive and unarchive."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import time
from urllib.parse import urlsplit
from uuid import uuid4

from ci_deployments import wait_for
from ci_rules import run_job
from run import PIN, api, git, disposable_server, smoke

PAST = '2000-01-01T00:00:00+00:00'
MARKER = b'schedule-resumed-after-unarchive'
EXPECTED = {
    'archived_due_schedule_stays_active': True,
    'archived_due_occurrence_retained': True,
    'archived_schedule_creates_no_pipeline': True,
    'unarchived_schedule_runs_once_as_owner': True,
    'unarchived_schedule_stays_active_and_advances': True,
}


def exercise(root, env, base, owner, token, args):
    label = 'archive-schedule-' + uuid4().hex[:8]
    branch = 'scheduled'

    def call(path, method='GET', data=None, expected=200):
        status, body = api(base, token, path, method, data)
        assert status == expected, (method, path, status, expected)
        return body

    project = call('/projects', 'POST', {'name': label, 'visibility': 'private',
                                         'initialize_with_readme': True,
                                         'auto_devops_enabled': False}, 201)
    project_id = int(project['id'])
    scope = f'/projects/{project_id}'
    schedules = scope + '/pipeline_schedules'
    remote = base + '/' + project['path_with_namespace'] + '.git'
    work = root / 'repo'
    archived = False

    def stock_worker(number, is_archived):
        script = f"""
project = Project.find({project_id})
owner = User.find_by!(username: {json.dumps(owner)})
abort 'unexpected project' unless project.private? && project.path == {json.dumps(label)}
entry = Ci::PipelineSchedule.find_by!(project: project, owner: owner, id: {number}, active: true)
archived = {json.dumps(is_archived)}
abort 'unexpected archive state' unless project.self_or_ancestors_archived? == archived
entry.update_column(:next_run_at, Time.iso8601({json.dumps(PAST)})) if archived
abort 'expected a due occurrence' unless entry.next_run_at.past?
chosen = PipelineScheduleWorker.new.send(:schedules_for_active_projects, [entry])
abort 'unexpected cron selection' unless chosen.empty? == archived
RunPipelineScheduleWorker.new.perform(entry.id, entry.owner_id, {{ 'scheduling' => true }})
"""
        result = subprocess.run(
            ['docker', 'exec', '-i', args.ce_container, '/opt/gitlab/bin/gitlab-rails', 'runner', '-'],
            input=script, text=True, capture_output=True, timeout=90,
        )
        assert result.returncode == 0, result.stderr

    def seed_due(number):
        if args.base:
            stock_worker(number, True)
            return
        updated = smoke.run(
            'psql', '-XqAt', '-v', 'ON_ERROR_STOP=1', env['DATABASE_URL'], '-c',
            f"UPDATE ci_pipeline_schedules s SET next_run_at='{PAST}' FROM forge_projects p "
            f"WHERE s.project_id=p.id AND p.api_id={project_id} AND p.name='{label}' "
            "AND p.visibility='private' AND p.archived AND s.active "
            f"AND s.id={number} AND s.owner='{owner}' RETURNING s.id",
            env=env,
        ).stdout.strip()
        assert int(updated) == number
        # Keep the project archived through two passes of Forge's three-second worker.
        time.sleep(6.5)

    try:
        smoke.git(env, 'init', '-b', branch, work)
        (work / '.gitlab-ci.yml').write_text(json.dumps({
            'workflow': {'rules': [{'if': '$CI_PIPELINE_SOURCE == "schedule"'}]},
            'scheduled': {'tags': [label], 'script': [
                f'test "$GITLAB_USER_LOGIN" = "{owner}"', f'echo {MARKER.decode()}',
            ]},
        }))
        smoke.git(env, 'add', '.gitlab-ci.yml', cwd=work)
        smoke.git(env, '-c', 'user.name=Archive Schedule QA', '-c', 'user.email=ci@example.invalid',
                  'commit', '-m', 'Test a scheduled pipeline after unarchive', cwd=work)
        ref = f'refs/heads/{branch}'
        sha = git(work, 'rev-parse', 'HEAD')
        smoke.git(env, 'push', remote, 'HEAD:' + ref, cwd=work, credentials=smoke.auth(owner, token))
        entry = call(schedules, 'POST', {'description': 'Resume after archive', 'ref': ref,
                                         'cron': '0 9 15 1 *', 'cron_timezone': 'UTC'}, 201)
        number = int(entry['id'])
        path = schedules + f'/{number}'
        assert entry['active'] and datetime.fromisoformat(entry['next_run_at']) > datetime.now(timezone.utc)

        archived = call(scope + '/archive', 'POST', expected=201)['archived']
        assert archived is True
        seed_due(number)
        kept = call(path)
        report = {
            'archived_due_schedule_stays_active': kept['active'],
            'archived_due_occurrence_retained': datetime.fromisoformat(kept['next_run_at']) == datetime.fromisoformat(PAST),
            'archived_schedule_creates_no_pipeline': call(path + '/pipelines') == [],
            'unarchived_schedule_runs_once_as_owner': False,
            'unarchived_schedule_stays_active_and_advances': False,
        }
        archived = call(scope + '/unarchive', 'POST', expected=201)['archived']
        assert archived is False
        if report['archived_due_schedule_stays_active'] and report['archived_due_occurrence_retained']:
            if args.base:
                stock_worker(number, False)
            pipeline, = wait_for(lambda: call(path + '/pipelines'), 'unarchived schedule did not run')
            assert (pipeline['ref'], pipeline['sha'], pipeline['source']) == (branch, sha, 'schedule')
            run_job(root, env, base, token, project_id, branch, label, args.runner,
                    {'scheduled'}, trace_marker=MARKER, pipeline_source='schedule')
            report['unarchived_schedule_runs_once_as_owner'] = len(call(path + '/pipelines')) == 1
            resumed = call(path)
            report['unarchived_schedule_stays_active_and_advances'] = (
                resumed['active'] and datetime.fromisoformat(resumed['next_run_at']) > datetime.now(timezone.utc)
            )
        return report
    finally:
        if args.base:
            if archived:
                call(scope + '/unarchive', 'POST', expected=201)
            call(scope, 'DELETE', expected=202)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base')
    parser.add_argument('--ce-container')
    parser.add_argument('--upstream', type=Path, required=True)
    parser.add_argument('--runner', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.base and (urlsplit(args.base).hostname != '127.0.0.1' or not args.ce_container):
        parser.error('stock CE must be a local test instance with --ce-container')
    if git(args.upstream, 'rev-parse', 'HEAD') != PIN:
        raise SystemExit('Expected the pinned GitLab FOSS checkout')
    with disposable_server(args.base, prefix='ci-schedule-archive-') as (root, env, base, owner, token):
        report = exercise(root, env, base, owner, token, args)
    args.output.write_text(json.dumps(report, indent=2) + '\n')
    assert report == EXPECTED, report
    print('PASS: a due pipeline schedule pauses while archived and runs once after unarchive')
