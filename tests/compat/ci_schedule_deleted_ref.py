"""Compare schedule lifecycle when a stored branch or tag is deleted."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
from urllib.parse import urlsplit
from uuid import uuid4

from ci_deployments import wait_for
from ci_rules import run_job
from run import PIN, api, git, disposable_server, smoke

MARKER = b'schedule-restored-exact-branch'
CRON = '0 9 15 1 *'
EXPECTED = {
    'qualified_missing_ref_creation': [201, 201],
    'metadata_edit_after_deletion': [200, 200],
    'metadata_edit_preserves_reference_and_next_occurrence': True,
    'manual_acknowledgement_and_rate_limit_after_deletion': [[201, 429], [201, 429]],
    'no_pipeline_for_missing_ref_despite_same_name_alternate': True,
    'automatic_occurrence_advances_and_preserves_active': True,
    'restored_branch_runs_as_owner_at_new_commit': True,
}


def exercise(root, env, base, owner, token, args):
    label = 'schedule-ref-' + uuid4().hex[:8]
    branch, tag = 'scheduled-branch', 'scheduled-tag'

    def request(path, method='GET', data=None):
        return api(base, token, path, method, data)

    def call(path, method='GET', data=None, expected=200):
        status, body = request(path, method, data)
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
    auth = smoke.auth(owner, token)

    def create(reference, active=True):
        return request(schedules, 'POST', {'description': reference, 'ref': reference,
                                           'cron': CRON, 'cron_timezone': 'UTC', 'active': active})

    def path(entry):
        return schedules + f"/{entry['id']}"

    def due(entries):
        numbers = sorted(int(entry['id']) for entry in entries)
        if args.base:
            script = f"""
project = Project.find({project_id})
owner = User.find_by!(username: {json.dumps(owner)})
abort 'unexpected project' unless project.private? && project.path == {json.dumps(label)}
entries = Ci::PipelineSchedule.where(project: project, owner: owner, id: {numbers}, active: true)
abort 'unexpected schedules' unless entries.count == {len(numbers)}
entries.each do |entry|
  entry.update_column(:next_run_at, 2.seconds.ago)
  RunPipelineScheduleWorker.new.perform(entry.id, entry.owner_id, {{'scheduling' => true}})
end
"""
            subprocess.run(['docker', 'exec', '-i', args.ce_container, '/opt/gitlab/bin/gitlab-rails', 'runner', '-'],
                           input=script, text=True, capture_output=True, check=True, timeout=90)
        else:
            updated = smoke.run(
                'psql', '-XqAt', '-v', 'ON_ERROR_STOP=1', env['DATABASE_URL'], '-c',
                "UPDATE ci_pipeline_schedules AS s SET next_run_at=now()-interval '2 seconds' "
                f"FROM forge_projects p WHERE s.project_id=p.id AND p.api_id={project_id} AND p.name='{label}' "
                "AND p.visibility='private' AND s.active "
                f"AND s.id IN ({','.join(map(str, numbers))}) AND s.owner='{owner}' RETURNING s.id",
                env=env,
            ).stdout.splitlines()
            assert sorted(map(int, updated)) == numbers

        def advanced(entry):
            row = call(path(entry))
            return row if datetime.fromisoformat(row['next_run_at']) > datetime.now(timezone.utc) else None

        return [wait_for(lambda: advanced(entry), 'due occurrence did not advance') for entry in entries]

    def commit(message):
        smoke.git(env, 'add', '.', cwd=work)
        smoke.git(env, '-c', 'user.name=Schedule QA', '-c', 'user.email=ci@example.invalid',
                  'commit', '-m', message, cwd=work)
        return git(work, 'rev-parse', 'HEAD')

    try:
        smoke.git(env, 'init', '-b', branch, work)
        (work / '.gitlab-ci.yml').write_text(json.dumps({
            'workflow': {'rules': [{'if': '$CI_PIPELINE_SOURCE == "schedule"'}]},
            'scheduled': {'tags': [label], 'script': [
                f'test "$CI_COMMIT_BRANCH" = "{branch}"', 'test -z "$CI_COMMIT_TAG"',
                f'test "$GITLAB_USER_LOGIN" = "{owner}"', f'echo {MARKER.decode()}',
            ]},
        }))
        original = commit('Seed colliding branch and tag names for schedules')
        branch_ref, tag_ref = f'refs/heads/{branch}', f'refs/tags/{tag}'
        smoke.git(env, 'push', remote, 'HEAD:' + branch_ref, 'HEAD:' + tag_ref,
                  f'HEAD:refs/tags/{branch}', f'HEAD:refs/heads/{tag}', cwd=work, credentials=auth)
        entries = []
        for reference in (branch_ref, tag_ref):
            status, entry = create(reference)
            assert status == 201 and entry['ref'] == reference and entry['active']
            entries.append(entry)

        smoke.git(env, 'push', remote, ':' + branch_ref, ':' + tag_ref, cwd=work, credentials=auth)
        call(scope + '/repository/branches/' + branch, expected=404)
        call(scope + '/repository/tags/' + tag, expected=404)
        call(scope + '/repository/tags/' + branch)
        call(scope + '/repository/branches/' + tag)
        creation = [create(entry['ref'], active=False)[0] for entry in entries]
        edits = []
        retained = True
        manual = []
        for entry in entries:
            description = 'Keep schedule through deletion ' + entry['ref']
            edited, _ = request(path(entry), 'PUT', {'description': description})
            edits.append(edited)
            row = call(path(entry))
            retained &= (row['ref'] == entry['ref'] and row['next_run_at'] == entry['next_run_at']
                         and row['description'] == description)
            play_path = path(entry) + '/play'
            manual.append([request(play_path, 'POST')[0], request(play_path, 'POST')[0]])
        advanced = due(entries)
        no_pipelines = all(call(path(entry) + '/pipelines') == [] for entry in entries)

        (work / 'restored.txt').write_text('new branch commit\n')
        restored = commit('Restore only the scheduled branch at a different commit')
        assert original != restored
        smoke.git(env, 'push', remote, 'HEAD:' + branch_ref, cwd=work, credentials=auth)
        due(entries[:1])
        pipeline, = wait_for(lambda: call(path(entries[0]) + '/pipelines'), 'restored branch did not run')
        assert pipeline['ref'] == branch and pipeline['sha'] == restored and pipeline['source'] == 'schedule'
        run_job(root, env, base, token, project_id, branch, label, args.runner,
                {'scheduled'}, trace_marker=MARKER, pipeline_source='schedule')
        return {
            'qualified_missing_ref_creation': creation,
            'metadata_edit_after_deletion': edits,
            'metadata_edit_preserves_reference_and_next_occurrence': retained,
            'manual_acknowledgement_and_rate_limit_after_deletion': manual,
            'no_pipeline_for_missing_ref_despite_same_name_alternate': no_pipelines,
            'automatic_occurrence_advances_and_preserves_active': all(row['active'] for row in advanced),
            'restored_branch_runs_as_owner_at_new_commit': call(path(entries[1]) + '/pipelines') == [],
        }
    finally:
        if args.base:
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
    with disposable_server(args.base, prefix='ci-schedule-deleted-ref-') as (root, env, base, owner, token):
        report = exercise(root, env, base, owner, token, args)
    args.output.write_text(json.dumps(report, indent=2) + '\n')
    assert report == EXPECTED, report
    print('PASS: schedules preserve deleted typed refs and resume after restoration')
