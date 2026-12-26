"""Capture a drained two-stage native Runner pipeline and its authorization snapshot from CE."""
import argparse
from contextlib import contextmanager
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import time
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

from run import HERE, smoke

WIRE = build_opener(ProxyHandler({}))
PACKAGE = '/packages/generic/migration-drain/1.0.0/proof.txt'
PAYLOAD = b'GitLab CI migration allowlist fixture\n'


def wire(base, token, path, method='GET', payload=None, expected=200, raw=False):
    body = payload if payload is None or isinstance(payload, bytes) else json.dumps(payload).encode()
    content_type = 'application/octet-stream' if isinstance(payload, bytes) else 'application/json'
    request = Request(base + '/api/v4' + path, data=body, method=method,
                      headers={'PRIVATE-TOKEN': token, 'Content-Type': content_type})
    try:
        result = WIRE.open(request, timeout=30)
    except HTTPError as error:
        result = error
    with result:
        assert result.status == expected, (method, path, result.status, expected)
        content = result.read()
        return content if raw else json.loads(content) if content else None


def wait_for(test, description, timeout=90, interval=.25):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := test():
            return result
        time.sleep(interval)
    raise AssertionError(description)


@contextmanager
def running_runner(base, api, target_id, tag, runner, directory, restored=False):
    registration = api('/user/runners', 'POST', {
        'runner_type': 'project_type', 'project_id': target_id,
        'tag_list': [tag], 'run_untagged': False,
    }, 201)
    env = {
        'HOME': str(directory), 'PATH': os.environ['PATH'], 'LANG': 'C.UTF-8',
        'CONFIG_FILE': str(directory / 'runner.toml'), 'CI_SERVER_URL': base,
        'RUNNER_BUILDS_DIR': str(directory / 'builds'), 'RUNNER_CACHE_DIR': str(directory / 'cache'),
    }
    process = None
    try:
        arguments = [runner, 'register', '--non-interactive', '--executor', 'shell',
                     '--name', 'ce-migration-drain']
        if restored:
            arguments += ['--env', 'MIGRATION_RESTORED=1']
        registered = subprocess.run(arguments, env=env | {'CI_SERVER_TOKEN': registration['token']},
                                    cwd=directory, capture_output=True, timeout=40)
        assert registered.returncode == 0, 'Runner registration failed'
        process = subprocess.Popen([runner, 'run-single', '-r', 'ce-migration-drain', '--max-builds', '2',
                                    '--wait-timeout', '30'], env=env, cwd=directory,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        yield process
        assert process.wait(timeout=100) == 0, 'Runner did not finish the two-job pipeline'
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            process.wait(timeout=20)
        api(f'/runners/{registration["id"]}', 'DELETE', expected=204)
        (directory / 'runner.toml').unlink(missing_ok=True)


def pipeline_jobs(api, prefix, pipeline):
    return api(f'{prefix}/pipelines/{pipeline}/jobs?include_retried=true')


def make_config(tag, sink):
    probe = 'status=$(curl --silent --show-error --output proof.txt --write-out "%{http_code}" ' \
        '--header "JOB-TOKEN: $CI_JOB_TOKEN" ' \
        f'"$CI_API_V4_URL/projects/{sink}{PACKAGE}") || exit 1'
    return {
        'workflow': {'rules': [{'if': '$CI_PIPELINE_SOURCE == "api"'}]},
        'default': {'tags': [tag]},
        'stages': ['drain', 'finish'],
        'drain_first': {
            'stage': 'drain',
            'script': [probe,
                       'if [ "${MIGRATION_RESTORED:-0}" = "1" ]; then test "$status" = 200; ' +
                       'else test "$status" = 404 || test "$status" = 403; fi',
                       'echo "fixture-first-access=$status"',
                       'sleep 10',
                       'echo fixture-first-done'],
        },
        'drain_second': {
            'stage': 'finish',
            'script': [probe, 'test "$status" = 200',
                       'grep -Fx "GitLab CI migration allowlist fixture" proof.txt',
                       'printf \'<testsuite name="Import"><testcase classname="Probe" ' +
                       'name="drained" time="0.125"/></testsuite>\\n\' > junit.xml',
                       'echo fixture-second-done'],
            'artifacts': {'paths': ['proof.txt'], 'reports': {'junit': 'junit.xml'}, 'expire_in': '3 days'},
        },
    }


def snapshot(container, project, pipeline):
    query = HERE.parent.parent / 'scripts/export-project-ci-history.sql'
    exported = subprocess.run(['docker', 'exec', '-i', container, 'gitlab-psql', '-XqAt', '-d',
                               'gitlabhq_production', '-v', f'project_id={project}', '-v',
                               f'pipeline_id={pipeline}'], input=query.read_bytes(), capture_output=True, check=True)
    record, = (json.loads(row) for row in exported.stdout.splitlines() if row.strip())
    return record


def capture_package(api, directory, sink_id, owner_id):
    prefix = f'/projects/{sink_id}'
    package, = api(prefix + '/packages?package_type=generic&package_name=migration-drain')
    assert package['name'] == 'migration-drain' and package['version'] == '1.0.0'
    file, = api(prefix + f"/packages/{package['id']}/package_files")
    data = api(prefix + PACKAGE, raw=True)
    assert data == PAYLOAD and sha256(data).hexdigest() == file['file_sha256']
    file = {key: file[key] for key in ('id', 'file_name', 'created_at', 'size',
                                       'file_sha256', 'file_sha1', 'file_md5')}
    file.update(package_id=package['id'], path=file['file_name'])
    package = {key: package[key] for key in ('id', 'name', 'version', 'package_type',
                                             'status', 'created_at', 'last_downloaded_at')}
    package.update(project_id=sink_id, creator_id=owner_id, files=[file])
    folder = directory / 'package-files'
    folder.mkdir(exist_ok=True)
    (folder / f"{file['id']}.bin").write_bytes(data)
    (directory / 'sink-packages.ndjson').write_text(json.dumps(package, separators=(',', ':')) + '\n')


def source(args):
    source = json.loads(args.source.read_text())
    assert args.credentials.stat().st_mode & 0o077 == 0, 'Use a private source credential file'
    creds = json.loads(args.credentials.read_text())
    owner, token = (creds['owner'][key] for key in ('username', 'token'))
    base, project = source['ce'], source['projects']['ci']
    project_id, ref = project['id'], project['default_branch']
    prefix = f'/projects/{project_id}'
    directory = args.output_dir
    directory.mkdir(mode=0o700)

    def api(path, method='GET', payload=None, expected=200, raw=False):
        return wire(base, token, path, method, payload, expected, raw)

    version = api('/version')
    assert (version['version'], version['revision']) == ('19.6.2', source['revision'])
    sink = api('/projects', 'POST', {
        'namespace_id': source['group']['id'], 'name': 'ci-allowlist', 'visibility': 'private',
        'initialize_with_readme': True, 'auto_devops_enabled': False,
    }, 201)
    sink_id = sink['id']
    sink_prefix = f'/projects/{sink_id}'
    (directory / 'sink.json').write_text(json.dumps(sink, indent=2) + '\n')
    api(sink_prefix + PACKAGE, 'PUT', PAYLOAD, 201)
    (directory / 'package-proof.txt').write_bytes(PAYLOAD)
    allowlist = sink_prefix + '/job_token_scope/allowlist'
    assert api(sink_prefix + '/job_token_scope')['inbound_enabled']
    assert project_id not in {record['id'] for record in api(allowlist)}
    assert api(prefix + '/pipelines') == []

    tag = 'migration-drain-' + uuid4().hex[:8]
    checkout = directory / 'ci-repo'
    env = os.environ.copy()
    auth = smoke.auth(owner, token)
    git_url = base + '/' + project['path_with_namespace'] + '.git'
    smoke.git(env, 'clone', git_url, checkout, credentials=auth)
    (checkout / '.gitlab-ci.yml').write_text(json.dumps(make_config(tag, sink_id), indent=2) + '\n')
    smoke.git(env, 'add', '.gitlab-ci.yml', cwd=checkout)
    smoke.git(env, '-c', 'user.name=Migration fixture', '-c', 'user.email=fixture@example.invalid',
              'commit', '-m', 'Run the cutover drain fixture', cwd=checkout)
    smoke.git(env, 'push', 'origin', f'HEAD:refs/heads/{ref}', cwd=checkout, credentials=auth)
    commit = smoke.git(env, 'rev-parse', 'HEAD', cwd=checkout).stdout.decode().strip()
    smoke.git(env, 'bundle', 'create', directory / 'ci.bundle', '--branches', '--tags', cwd=checkout)
    sink_repo = directory / 'sink-repo'
    smoke.git(env, 'clone', base + '/' + sink['path_with_namespace'] + '.git', sink_repo, credentials=auth)
    smoke.git(env, 'bundle', 'create', directory / 'sink.bundle', '--branches', '--tags', cwd=sink_repo)
    launched = api(prefix + '/pipeline', 'POST', {'ref': ref}, 201)
    pipeline_id = launched['id']
    assert launched['sha'] == commit and launched['source'] == 'api'

    def before_drain():
        jobs = {job['name']: job for job in pipeline_jobs(api, prefix, pipeline_id)}
        if set(jobs) == {'drain_first', 'drain_second'} and jobs['drain_first']['status'] == 'running':
            assert jobs['drain_second']['status'] in {'created', 'pending'}
            trace = api(f"{prefix}/jobs/{jobs['drain_first']['id']}/trace", raw=True)
            if b'fixture-first-access=40' in trace:
                return jobs
        return None

    with running_runner(base, api, project_id, tag, args.runner, directory):
        before = wait_for(before_drain, 'The fixture never showed a running job and a waiting job before cutover')
        api(allowlist, 'POST', {'target_project_id': project_id}, 201)
    final = pipeline_jobs(api, prefix, pipeline_id)
    assert {(row['id'], row['name']) for row in final} == {(row['id'], row['name']) for row in before.values()}
    assert len(final) == 2 and all(row['status'] == 'success' for row in final)
    assert [row['id'] for row in api(prefix + '/pipelines')] == [pipeline_id]
    assert api(f'{prefix}/pipelines/{pipeline_id}')['status'] == 'success'

    def archived():
        row = snapshot(args.ce_container, project_id, pipeline_id)
        return row if all(any(file['type'] == 3 for file in job['artifacts']) for job in row['jobs']) else None

    history = wait_for(archived, 'Source GitLab did not archive both Runner traces', timeout=200, interval=3)
    assert history['sha'] == commit and len(history['jobs']) == 2
    (directory / 'history.ndjson').write_text(json.dumps(history, separators=(',', ':')) + '\n')
    files = directory / 'files'
    files.mkdir()
    for job in history['jobs']:
        job_api = f"{prefix}/jobs/{job['id']}"
        for file in job['artifacts']:
            suffix = {1: '/artifacts', 3: '/trace', 4: '/artifacts?file_type=junit'}.get(file['type'])
            if suffix is not None:
                payload = api(job_api + suffix, raw=True)
                assert len(payload) == file['size'] and sha256(payload).hexdigest() == file['sha256']
                (files / f"{file['id']}.bin").write_bytes(payload)
    suite = api(f'{prefix}/pipelines/{pipeline_id}/test_report')
    assert suite['success_count'] == 1 and suite['test_suites'][0]['test_cases'][0]['name'] == 'drained'
    (directory / 'test-report.json').write_text(json.dumps(suite, indent=2) + '\n')
    projects = api(allowlist)
    assert project_id in {record['id'] for record in projects}
    capture_package(api, directory, sink_id, creds['owner']['id'])
    evidence = {'ce': version['version'], 'revision': version['revision'], 'project_id': project_id,
                'sink_id': sink_id, 'sink_path': sink['path_with_namespace'], 'pipeline_id': pipeline_id,
                'project_path': project['path_with_namespace'], 'ref': ref, 'tag': tag, 'sha': commit,
                'source_allowlist_project_ids': sorted(record['id'] for record in projects),
                'source_allowlist_group_ids': sorted(record['id'] for record in api(sink_prefix + '/job_token_scope/groups_allowlist')),
                'pipeline_iid': history['iid'], 'source_jobs_before': {name: job['status'] for name, job in before.items()},
                'source_jobs_after': {job['name']: job['status'] for job in final}, 'source_job_count_including_retries': len(final),
                'package_sha256': sha256(PAYLOAD).hexdigest()}
    (directory / 'source-evidence.json').write_text(json.dumps(evidence, indent=2) + '\n')
    print(json.dumps(evidence, indent=2))


def target(args):
    directory = args.output_dir
    details = json.loads((directory / 'source-evidence.json').read_text())
    history = json.loads((directory / 'history.ndjson').read_text())
    assert args.target_credentials.stat().st_mode & 0o077 == 0, 'Use a private target credential file'
    creds = json.loads(args.target_credentials.read_text())
    token = creds['owner']['token']
    project_id, sink_id = (details[key] for key in ('project_id', 'sink_id'))
    prefix = f'/projects/{project_id}'
    sink_prefix = f'/projects/{sink_id}'

    def api(path, method='GET', payload=None, expected=200, raw=False):
        return wire(args.target, token, path, method, payload, expected, raw)

    assert api(prefix)['path_with_namespace'] == details['project_path']
    assert api(sink_prefix)['path_with_namespace'] == details['sink_path']
    assert sha256(api(sink_prefix + PACKAGE, raw=True)).hexdigest() == details['package_sha256']
    assert api(sink_prefix + '/job_token_scope')['inbound_enabled']
    for suffix, key, field in (
        ('allowlist', 'source_allowlist_project_ids', 'target_project_id'),
        ('groups_allowlist', 'source_allowlist_group_ids', 'target_group_id'),
    ):
        route = f'{sink_prefix}/job_token_scope/{suffix}'
        current = {row['id'] for row in api(route)}
        expected = set(details[key])
        assert current <= expected
        if not args.verify_only:
            for id in sorted(expected - current):
                api(route, 'POST', {field: id}, 201)
        assert {row['id'] for row in api(route)} == expected

    available = api(prefix + '/pipelines')
    old_id = details['pipeline_id']
    imported, = (pipeline for pipeline in available if pipeline['id'] == old_id)
    if not args.verify_only:
        assert len(available) == 1, 'Target CI continuation was already started'
    assert imported['status'] == 'success' and imported['sha'] == details['sha']
    assert imported['iid'] == details['pipeline_iid']
    jobs = pipeline_jobs(api, prefix, old_id)
    assert len(jobs) == 2 and all(job['status'] == 'success' for job in jobs)
    by_name = {row['name']: row for row in jobs}
    verified = {'archive': 0, 'trace': 0, 'junit': 0}
    reporter = creds['reporter']['token']
    browser_auth = smoke.auth(creds['reporter']['username'], reporter)
    original_web_paths = [f"/{details['project_path']}/-/pipelines/{old_id}"]
    for source_job in history['jobs']:
        imported_job = by_name[source_job['name']]
        assert imported_job['id'] == source_job['id']
        original_web_paths.append(f"/{details['project_path']}/-/jobs/{source_job['id']}")
        api_job = f"{prefix}/jobs/{imported_job['id']}"
        source_expiry = source_job['artifacts_expire_at']
        imported_expiry = imported_job['artifacts_expire_at']
        if source_expiry is None:
            assert imported_expiry is None
        else:
            difference = datetime.fromisoformat(imported_expiry) - datetime.fromisoformat(source_expiry)
            assert abs(difference.total_seconds()) < .001
        for file in source_job['artifacts']:
            proof = {1: ('archive', '/artifacts'), 3: ('trace', '/trace'),
                     4: ('junit', '/artifacts?file_type=junit')}.get(file['type'])
            if proof is not None:
                kind, path = proof
                data = wire(args.target, reporter, api_job + path, raw=True)
                assert sha256(data).hexdigest() == file['sha256']
                wire(args.target, creds['outsider']['token'], api_job + path, expected=404, raw=True)
                verified[kind] += 1
    assert verified == {'archive': 1, 'trace': 2, 'junit': 1}
    for path in original_web_paths:
        page = Request(args.target + path, headers={'Authorization': browser_auth})
        with WIRE.open(page, timeout=30) as response:
            assert response.status == 200 and response.geturl() == args.target + path
    old_report = api(f'{prefix}/pipelines/{old_id}/test_report')
    assert old_report == json.loads((directory / 'test-report.json').read_text())

    if args.verify_only:
        launched, = (pipeline for pipeline in available if pipeline['id'] != old_id)
    else:
        launched = api(prefix + '/pipeline', 'POST', {'ref': details['ref']}, 201)
        run_directory = directory / 'target-runner'
        run_directory.mkdir(mode=0o700, exist_ok=True)
        with running_runner(args.target, api, project_id, details['tag'], args.runner, run_directory, restored=True):
            pass
    new_id = launched['id']
    assert new_id != old_id and launched['iid'] == details['pipeline_iid'] + 1
    assert launched['sha'] == details['sha'] and launched['ref'] == details['ref']
    result = pipeline_jobs(api, prefix, new_id)
    assert len(result) == 2 and all(job['status'] == 'success' for job in result)
    assert {job['id'] for job in result}.isdisjoint(job['id'] for job in jobs)
    by_stage = {job['name']: job for job in result}
    for name in ('drain_first', 'drain_second'):
        api_job = f"{prefix}/jobs/{by_stage[name]['id']}"
        trace = api(api_job + '/trace', raw=True)
        assert b'fixture-' + name.split('_')[1].encode() + b'-done' in trace
        if name == 'drain_first':
            assert b'fixture-first-access=200' in trace
    assert pipeline_jobs(api, prefix, old_id) == jobs
    assert {row['id'] for row in api(prefix + '/pipelines')} == {old_id, new_id}
    new_suite = api(f'{prefix}/pipelines/{new_id}/test_report')
    assert new_suite['success_count'] == 1
    evidence = {'source': details, 'imported_pipeline_id': old_id, 'imported_bytes_verified': verified,
                'original_numeric_pipeline_and_job_urls': True,
                'source_test_report_matches': True, 'new_pipeline_id': new_id, 'new_pipeline_iid': launched['iid'],
                'fresh_runner_job_ids': sorted(job['id'] for job in result),
                'fresh_runner_jobs': {job['name']: job['status'] for job in result},
                'history_unchanged': True, 'restored_allowlist_matches': True}
    name = 'target-verification.json' if args.verify_only else 'target-evidence.json'
    (directory / name).write_text(json.dumps(evidence, indent=2) + '\n')
    print(json.dumps(evidence, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path)
    parser.add_argument('--credentials', type=Path)
    parser.add_argument('--ce-container')
    parser.add_argument('--target')
    parser.add_argument('--target-credentials', type=Path)
    parser.add_argument('--verify-only', action='store_true', help='Recheck an already completed cutover')
    parser.add_argument('--runner', type=Path)
    parser.add_argument('--output-dir', required=True, type=Path)
    args = parser.parse_args()
    if not args.verify_only and args.runner is None:
        parser.error('source capture and live target continuation require --runner')
    if args.target:
        if not args.target_credentials:
            parser.error('--target requires --target-credentials')
        target(args)
    else:
        if args.verify_only or not (args.source and args.credentials and args.ce_container):
            parser.error('source capture requires --source, --credentials and --ce-container')
        source(args)
