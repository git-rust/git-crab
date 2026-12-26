"""Compare job archive selection by branch or tag against stock GitLab CE."""
import argparse
from contextlib import ExitStack
from hashlib import sha256
import io
import json
from pathlib import Path
import time
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
from uuid import uuid4
from zipfile import ZipFile

from ci_rules import run_job
from run import api, disposable_server, smoke


def definition(name, runner_tag, marker, failed=False):
    script_exit = '    - exit 19\n' if failed else ''
    return f'''
{name}:
  stage: build
  tags: [{runner_tag}]
  script:
    - mkdir -p nested
    - echo {marker} > nested/value.txt
    - echo {marker}
{script_exit}  artifacts:
    paths: [nested/value.txt]
'''


def artifact_ref_path(ref, job, entry=None, recent=False):
    suffix = '/download' if entry is None else '/raw/' + quote(entry, safe='/')
    query = urlencode({'job': job, 'search_recent_successful_pipelines': str(recent).lower()})
    return '/jobs/artifacts/' + quote(ref, safe='/') + suffix + '?' + query


def exercise(root, env, base, username, token, args):
    label = 'ci-artifact-ref-' + uuid4().hex[:8]
    branch, hierarchy, tag = label + '/feature', label + '/child', label + '-tag'

    def call(path, method='GET', data=None, expected=200):
        status, body = api(base, token, path, method, data)
        assert status == expected, (method, path, status, expected)
        return body

    project = (call('/projects/' + quote(args.project, safe='')) if args.project else
               call('/projects', 'POST', {'name': label, 'visibility': 'private',
                                          'initialize_with_readme': True}, 201))
    assert project['visibility'] == 'private'
    scope = f"/projects/{project['id']}"
    remote = base + '/' + project['path_with_namespace'] + '.git'
    work = root / 'client'
    smoke.git(env, 'init', '-b', 'main', work)

    def wait(check, reason):
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            if result := check():
                return result
            time.sleep(.25)
        raise AssertionError(reason)

    def fetch(ref, job, entry=None, recent=False, etag=None, credential=token):
        url = base + '/api/v4' + scope + artifact_ref_path(ref, job, entry, recent)
        headers = {'PRIVATE-TOKEN': credential} if credential else {}
        if etag is not None:
            headers['If-None-Match'] = etag
        try:
            with urlopen(Request(url, headers=headers), timeout=15) as result:
                return result.status, result.headers.get('ETag'), result.read()
        except HTTPError as error:
            return error.code, error.headers.get('ETag'), error.read()

    def check(ref, job, content, recent=False):
        status, tag, data = fetch(ref, job, recent=recent)
        assert status == 200, (ref, job, recent, status)
        digest = sha256(data).hexdigest()
        assert tag == '"' + digest + '"'
        with ZipFile(io.BytesIO(data)) as archive:
            assert archive.read('nested/value.txt') == content
        assert fetch(ref, job, recent=recent, etag=tag) == (304, tag, b'')
        entry_tag = '"' + sha256((digest + ':nested/value.txt').encode()).hexdigest() + '"'
        assert fetch(ref, job, 'nested/value.txt', recent) == (200, entry_tag, content)
        assert fetch(ref, job, 'nested/value.txt', recent, entry_tag) == (304, entry_tag, b'')
        return tag

    with ExitStack() as cleanup:
        refs = set()

        def push(case, ref, job, fail=False, children=False, is_tag=False):
            runner_tag = label + '-' + case
            marker = 'ref-artifact-' + case
            yaml = 'stages: [build, trigger]\n' + definition(job, runner_tag, marker, fail)
            if children:
                yaml += '''
launch:
  stage: trigger
  trigger:
    include: child.yml
    strategy: mirror
'''
                child_name = runner_tag + '-child'
                (work / 'child.yml').write_text(
                    definition('produce', child_name, marker + '-child') +
                    definition('child_only', child_name, marker + '-child'))
            (work / '.gitlab-ci.yml').write_text(yaml)
            smoke.git(env, 'add', '.', cwd=work)
            smoke.git(env, '-c', 'user.name=Artifact Ref QA', '-c', 'user.email=ci@example.invalid',
                      'commit', '-m', 'Artifact selection fixture ' + case, cwd=work)
            sha = smoke.git(env, 'rev-parse', 'HEAD', cwd=work).stdout.decode().strip()
            family = 'tags' if is_tag else 'heads'
            smoke.git(env, 'push', remote, f'HEAD:refs/{family}/' + ref, cwd=work,
                      credentials=smoke.auth(username, token))
            if ref not in refs:
                refs.add(ref)
                route = 'tags' if is_tag else 'branches'
                cleanup.callback(call, scope + f'/repository/{route}/' + quote(ref, safe=''),
                                 'DELETE', expected=204)
            status = 'failed' if fail else 'success'
            assert run_job(root, env, base, token, project['id'], ref, runner_tag, args.runner,
                           {job}, trace_marker=marker.encode(), expected_status=status)
            query = urlencode({'ref': ref, 'sha': sha, 'source': 'push'})
            pipeline, = wait(lambda: call(scope + '/pipelines?' + query), 'pushed pipeline did not appear')
            pipe = scope + f"/pipelines/{pipeline['id']}"
            if children:
                def child():
                    bridges = call(pipe + '/bridges')
                    return bridges[0].get('downstream_pipeline') if bridges else None
                downstream = wait(child, 'child pipeline did not appear')
                assert run_job(root, env, base, token, project['id'], ref, child_name, args.runner,
                               {'produce', 'child_only'}, trace_marker=(marker + '-child').encode(),
                               pipeline_source='parent_pipeline')
                child_path = scope + f"/pipelines/{downstream['id']}"
                for row in call(child_path + '/jobs'):
                    cleanup.callback(call, scope + f"/jobs/{row['id']}/artifacts", 'DELETE', expected=204)
            wait(lambda: call(pipe)['status'] == status, 'pipeline did not reach ' + status)
            for row in call(pipe + '/jobs'):
                cleanup.callback(call, scope + f"/jobs/{row['id']}/artifacts", 'DELETE', expected=204)
            return marker.encode() + b'\n'

        old = push('first', branch, 'produce')
        original_etag = check(branch, 'produce', old)
        assert fetch(branch, 'produce', etag=original_etag, credential=None)[0] == 404
        assert fetch(branch, 'produce', 'nested/value.txt', credential=None)[0] == 404
        assert fetch(branch, 'produce', 'nested/missing.txt')[0] == 404
        push('failed', branch, 'produce', fail=True)
        check(branch, 'produce', old)

        latest = push('latest', branch, 'unrelated')
        check(branch, 'unrelated', latest)
        assert fetch(branch, 'produce')[0] == 404
        assert fetch(branch, 'produce', 'nested/value.txt')[0] == 404
        check(branch, 'produce', old, recent=True)

        parent = push('parent', hierarchy, 'produce', children=True)
        child_data = parent.rstrip(b'\n') + b'-child\n'
        check(hierarchy, 'produce', parent)
        check(hierarchy, 'child_only', child_data)
        check(hierarchy, 'produce', child_data, recent=True)

        tagged = push('tag', tag, 'produce', is_tag=True)
        check(tag, 'produce', tagged)

        mr_branch = label + '/mr'
        mr_runner = label + '-mr'
        merge_fixture = f'''produce:
  tags: [{mr_runner}]
  rules:
    - if: '$CI_PIPELINE_SOURCE == "push" || $CI_PIPELINE_SOURCE == "merge_request_event"'
  script:
    - mkdir -p nested
    - echo "artifact-${{CI_PIPELINE_SOURCE}}" > nested/value.txt
    - cat nested/value.txt
  artifacts:
    paths: [nested/value.txt]
'''
        commit = call(scope + '/repository/commits', 'POST', {
            'branch': mr_branch, 'start_branch': project['default_branch'], 'commit_message': 'Artifact lookup by CI ref',
            'actions': [{'action': 'create', 'file_path': '.gitlab-ci.yml', 'content': merge_fixture}],
        }, 201)
        cleanup.callback(call, scope + '/repository/branches/' + quote(mr_branch, safe=''), 'DELETE', expected=204)
        pushed = wait(lambda: call(scope + '/pipelines?' + urlencode({'ref': mr_branch, 'sha': commit['id']})),
                      'branch pipeline for MR fixture not found')[0]
        assert run_job(root, env, base, token, project['id'], mr_branch, mr_runner, args.runner,
                       {'produce'}, trace_marker=b'artifact-push', pipeline_source='push', settle_timeout=30)
        review = call(scope + '/merge_requests', 'POST', {
            'source_branch': mr_branch, 'target_branch': project['default_branch'], 'title': 'Artifact lookup by CI ref',
        }, 201)
        review_path = scope + f'/merge_requests/{review["iid"]}'
        review_ref = f'refs/merge-requests/{review["iid"]}/head'
        reviewed = wait(lambda: next((row for row in call(review_path + '/pipelines')
                                      if row['source'] == 'merge_request_event'), None), 'MR pipeline did not appear')
        assert run_job(root, env, base, token, project['id'], review_ref, mr_runner, args.runner,
                       {'produce'}, trace_marker=b'artifact-merge_request_event', pipeline_source='merge_request_event',
                       settle_timeout=30)
        for item in (pushed, reviewed):
            route = scope + f'/pipelines/{item["id"]}'
            wait(lambda: call(route)['status'] == 'success', 'pipeline with a distinct CI ref did not finish')
            for row in call(route + '/jobs'):
                cleanup.callback(call, scope + f'/jobs/{row["id"]}/artifacts', 'DELETE', expected=204)
        check(mr_branch, 'produce', b'artifact-push\n')
        check(review_ref, 'produce', b'artifact-merge_request_event\n')
        check(review_ref, 'produce', b'artifact-merge_request_event\n', recent=True)

        assert fetch('HEAD', 'produce')[0] == 404
        assert fetch('0' * 40, 'produce')[0] == 404
        assert fetch(branch + '-missing', 'produce')[0] == 404
        return {
            'slash_branch_and_tag_support_archive_raw_and_etags': True,
            'latest_failed_pipeline_is_ignored': True,
            'latest_successful_pipeline_does_not_fall_back_without_opt_in': True,
            'recent_option_finds_archive_in_older_successful_pipeline': True,
            'default_parent_job_precedes_child_with_same_name': True,
            'default_lookup_finds_child_only_job': True,
            'recent_option_prefers_newer_successful_child': True,
            'branch_and_merge_request_lookup_use_distinct_ci_refs': True,
            'missing_files_refs_and_unauthenticated_private_requests_are_hidden': True,
        }


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base')
    parser.add_argument('--project', help='Disposable private CE project')
    parser.add_argument('--runner', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.base and not args.project:
        parser.error('provide a disposable private CE project')
    with disposable_server(args.base, prefix='forge-artifact-refs-') as (root, env, base, owner, token):
        report = exercise(root, env, base, owner, token, args)
    args.output.write_text(json.dumps(report, indent=2) + '\n')
    print('PASS: ref archives, raw files, latest successful hierarchy, recent search and ETags')
