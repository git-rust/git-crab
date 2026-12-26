"""Exercise the original GitLab CE forms against Rust Gitaly."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socketserver
import subprocess
import sys
import tempfile
from threading import Thread
import time
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from fixture import api

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ce_tools

import ce_gateway_browser as ce_browser


def graphql(page, payload, writer='x-forge-lab-work-item'):
    return page.evaluate('''async ({body, writer}) => {
        const response = await fetch('/api/graphql', {
            method: 'POST',
            headers: {
                'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]').content,
                'Content-Type': 'application/json',
            },
            body: JSON.stringify(body),
        });
        return [response.status, response.headers.get(writer), await response.json()];
    }''', {'body': payload, 'writer': writer})


def graphql_operation(response, name):
    request = response.request
    if request.method != 'POST' or urlsplit(response.url).path != '/api/graphql':
        return None
    payload = request.post_data_json
    operations = enumerate(payload) if isinstance(payload, list) else [(None, payload)]
    return next(((index, operation) for index, operation in operations
                 if isinstance(operation, dict) and operation.get('operationName') == name), None)


@contextmanager
def test_instance(args, merge_id=None, profile_id=None, work_item_id=None, create_issues=False,
                  create_comments=False, manage_comments=False, merge_request_id=None,
                  manage_merge_request_comments=False, resolve_merge_request_discussions=False,
                  diff_discussion_probe=None, create_merge_request_diff_comments=False,
                  manage_merge_request_diff_comments=False, manage_merge_request_drafts=False,
                  profile_status_id=None, manage_merge_request_metadata=False, merge_request_create_probe=None,
                  manage_merge_request_state=False, merge_request_target_id=None,
                  source_deletion=None, stock_gitaly=False, profile_ssh_key_id=None):
    lab = ce_tools.require('gitaly/gitaly_branch_lab.sh')
    env = os.environ | {'GITALY_BIN': str(args.gitaly), 'GITALY_TEST_BROWSER': '1',
                        'GITALY_TEST_OWNER': args.owner, 'GITALY_TEST_PEER': args.peer}
    if merge_id is not None:
        env['GITALY_TEST_MERGE_ID'] = str(merge_id)
    if source_deletion:
        env['GITALY_TEST_SOURCE_DELETE'] = source_deletion
    if stock_gitaly:
        env['GITALY_TEST_STOCK_GITALY'] = '1'
    if getattr(args, 'merge_commit', False) or getattr(args, 'squash', False):
        env['GITALY_TEST_UNSIGNED_MERGE'] = '1'
    if profile_id is not None:
        env.update(GITALY_TEST_PROFILE_ID=str(profile_id), FORGE_CE_PROFILE_BIN=str(args.profile_writer))
    if profile_status_id is not None:
        env.update(GITALY_TEST_PROFILE_STATUS_ID=str(profile_status_id),
                   FORGE_CE_PROFILE_STATUS_LIB=str(args.status_library))
    if profile_ssh_key_id is not None:
        env.update(GITALY_TEST_PROFILE_SSH_KEY_ID=str(profile_ssh_key_id),
                   FORGE_CE_PROFILE_SSH_KEY_LIB=str(args.profile_library))
    if work_item_id is not None:
        env['GITALY_TEST_WORK_ITEM_ID'] = str(work_item_id)
    if create_issues:
        env['GITALY_TEST_WORK_ITEM_CREATE'] = '1'
    if create_comments:
        env['GITALY_TEST_WORK_ITEM_COMMENT'] = '1'
    if manage_comments:
        env['GITALY_TEST_WORK_ITEM_COMMENT_MANAGE'] = '1'
    if merge_request_id is not None:
        env['GITALY_TEST_MERGE_REQUEST_COMMENT_ID'] = str(merge_request_id)
    if manage_merge_request_comments:
        env['GITALY_TEST_MERGE_REQUEST_COMMENT_MANAGE'] = '1'
    if resolve_merge_request_discussions:
        env['GITALY_TEST_MERGE_REQUEST_DISCUSSION_RESOLUTION'] = '1'
    if diff_discussion_probe is not None:
        env['GITALY_TEST_DIFF_DISCUSSION_PROBE'] = str(diff_discussion_probe)
    if create_merge_request_diff_comments:
        env['GITALY_TEST_MERGE_REQUEST_DIFF_COMMENT'] = '1'
    if manage_merge_request_diff_comments:
        env['GITALY_TEST_MERGE_REQUEST_DIFF_COMMENT_MANAGE'] = '1'
    if manage_merge_request_drafts:
        env['GITALY_TEST_MERGE_REQUEST_DRAFTS'] = '1'
    if manage_merge_request_metadata:
        env['GITALY_TEST_MERGE_REQUEST_METADATA'] = '1'
    if manage_merge_request_state:
        env['GITALY_TEST_MERGE_REQUEST_STATE'] = '1'
    if merge_request_create_probe is not None:
        env['GITALY_TEST_MERGE_REQUEST_CREATE_PROBE'] = merge_request_create_probe
    if merge_request_target_id is not None:
        env['GITALY_TEST_MERGE_REQUEST_TARGET_ID'] = str(merge_request_target_id)
    if (work_item_id is not None or create_issues or create_comments or manage_comments
            or merge_request_id is not None or merge_request_create_probe is not None):
        env['FORGE_CE_WORK_ITEM_LIB'] = str(args.work_item_library)
    with tempfile.TemporaryFile(mode='w+') as log:
        command = ['bash', str(lab), args.container,
                   args.relative_path, args.project, str(args.id)]
        with subprocess.Popen(command, text=True, env=env, stdin=subprocess.PIPE,
                              stdout=log, stderr=subprocess.STDOUT) as process:
            try:
                deadline = time.monotonic() + 90
                while time.monotonic() < deadline:
                    log.seek(0)
                    for line in log.read().splitlines():
                        if line.startswith('CE_WEB_ADDRESS='):
                            port = urlsplit(line.split('=', 1)[1]).port
                            with relay(args.container, port) as address:
                                yield address
                            return
                    assert process.poll() is None, 'isolated CE failed before starting'
                    time.sleep(.3)
                raise TimeoutError('isolated CE web process did not start')
            finally:
                process.stdin.close()
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    process.wait(timeout=10)
                if process.returncode:
                    log.seek(0)
                    print(log.read())


@contextmanager
def relay(container, port):
    # The isolated Puma listener stays on the container's own loopback.
    command = ['docker', 'exec', '-i', '-u', 'git', container, '/opt/gitlab/embedded/bin/ruby', '-rsocket', '-e',
               's=TCPSocket.new("127.0.0.1", Integer(ARGV[0])); ' +
               't=Thread.new { IO.copy_stream(STDIN, s); s.close_write }; ' +
               'IO.copy_stream(s, STDOUT); t.kill', str(port)]

    class Connection(socketserver.BaseRequestHandler):
        def handle(self):
            subprocess.run(command, stdin=self.request, stdout=self.request, timeout=60, check=True)

    with socketserver.ThreadingTCPServer(('127.0.0.1', 0), Connection) as server:
        server.daemon_threads = True
        serving = Thread(target=server.serve_forever)
        serving.start()
        try:
            yield f'http://127.0.0.1:{server.server_address[1]}'
        finally:
            server.shutdown()
            serving.join()


def exercise(args, config):
    base = config['base'].rstrip('/')
    path = '/' + args.project
    project_api = '/projects/' + quote(args.project, safe='')
    project = api(config, project_api)
    assert project['visibility'] == 'private' and project['id'] == args.id
    branch = 'forge-ui-' + uuid4().hex[:12]
    ref = project['default_branch']
    endpoint = project_api + '/repository/branches/'
    head = api(config, endpoint + quote(ref, safe=''))['commit']['id']

    try:
        with test_instance(args) as upstream, ce_browser.gateway(args.gateway, upstream, base) as (port, _):
            status, headers, _ = ce_browser.request(port, base, '/users/sign_in')
            assert (status, headers.get('x-forge-web')) == (200, 'gitlab-ce'), status
            with sync_playwright() as driver:
                with driver.chromium.launch(executable_path=os.environ.get('CHROMIUM')) as browser:
                    context = ce_browser.browser_context(browser, base, 'desktop', port)
                    page = context.new_page()
                    ce_browser.sign_in(page, config, base, True)
                    assert page.goto(base + path + '/-/branches/new').status == 200
                    form = page.locator('#new-branch-form')
                    expect(form.locator('input[name=ref]')).to_have_value(ref, timeout=20000)
                    page.get_by_label('Branch name').fill(branch)
                    with page.expect_response(lambda response: response.request.method == 'POST' and
                                              urlsplit(response.url).path == path + '/-/branches') as submitted:
                        page.get_by_role('button', name='Create branch', exact=True).click()
                    response = submitted.value
                    assert response.status == 302, response.status
                    assert 'UserCreateBranch' in response.headers.get('x-forge-lab-gitaly', '').split(',')
                    page.wait_for_url(base + path + '/-/tree/' + branch)

                    def commit_list(response):
                        return urlsplit(response.url).path == '/api/graphql' and 'ListCommits' in (
                            response.headers.get('x-forge-lab-gitaly', '').split(','))
                    with page.expect_response(commit_list, timeout=20000) as listed:
                        assert page.goto(base + path + '/-/commits/' + branch).status == 200
                    data = listed.value.json()['data']['project']['repository']['commits']['nodes']
                    assert data[0]['sha'] == head
                    assert api(config, endpoint + branch)['commit']['id'] == head

                    assert page.goto(base + path + '/-/branches/all?search=' + branch).status == 200
                    row = page.locator(f'[data-testid="branch-container"][data-name="{branch}"]')
                    row.get_by_test_id('branch-more-actions').get_by_role('button').click()
                    row.get_by_test_id('delete-branch-button').click()
                    with page.expect_response(lambda response: response.request.method == 'POST' and
                                              urlsplit(response.url).path == path + '/-/branches/' + branch) as deleted:
                        page.get_by_test_id('delete-branch-confirmation-button').click()
                    response = deleted.value
                    assert response.status == 303, response.status
                    assert 'UserDeleteBranch' in response.headers.get('x-forge-lab-gitaly', '').split(',')
                    try:
                        api(config, endpoint + branch)
                    except HTTPError as error:
                        assert error.code == 404, error.code
                    else:
                        raise AssertionError('deleted branch still visible through stock REST')
                    return {'project': args.project, 'head': head, 'original_ce_form': True,
                            'native_gitaly_write': True, 'native_gitaly_history': True,
                            'same_ref_through_stock_rest': True, 'native_delete_from_original_ce': True,
                            'deleted_ref_absent_in_stock_rest': True}
    finally:
        # Only our unique fixture may be removed, and only if it still has the expected SHA.
        try:
            if api(config, endpoint + branch)['commit']['id'] == head:
                request = Request(base + '/api/v4' + endpoint + branch, method='DELETE',
                                  headers={'PRIVATE-TOKEN': config['token']})
                with urlopen(request, timeout=15) as response:
                    assert response.status == 204
        except HTTPError as error:
            if error.code != 404:
                raise


def merge_request(args, config):
    base = config['base'].rstrip('/')
    path = '/' + args.project
    project_api = '/projects/' + quote(args.project, safe='')
    project = api(config, project_api)
    assert project['visibility'] == 'private' and project['id'] == args.id
    previous_method = project['merge_method']
    method = 'merge' if args.merge_commit else 'ff'
    native_rpc = 'UserMergeBranch' if args.merge_commit else 'UserFFBranch'
    prefix = 'forge-ui-' + uuid4().hex[:12]
    source, target = prefix + '-source', prefix + '-target'
    branches = project_api + '/repository/branches'
    default_sha = api(config, branches + '/' + quote(project['default_branch'], safe=''))['commit']['id']
    changes = {}
    review_path = None

    def delete(endpoint):
        request = Request(base + '/api/v4' + endpoint, method='DELETE', headers={'PRIVATE-TOKEN': config['token']})
        with urlopen(request, timeout=15) as response:
            assert response.status == 204

    try:
        if previous_method != method:
            assert api(config, project_api, 'PUT', {'merge_method': method})['merge_method'] == method
        for branch in (source, target):
            assert api(config, branches, 'POST', {'branch': branch, 'ref': default_sha})['commit']['id'] == default_sha
            changes[branch] = {default_sha}
        api(config, project_api + '/repository/files/' + prefix + '.txt', 'POST',
            {'branch': source, 'content': 'Fast-forward fixture\n', 'commit_message': 'Fast-forward fixture [ci skip]'})
        head = api(config, branches + '/' + source)['commit']['id']
        assert head != default_sha
        changes[source].add(head)
        target_head = default_sha
        if args.merge_commit:
            api(config, project_api + '/repository/files/' + prefix + '-target.txt', 'POST',
                {'branch': target, 'content': 'Independent target change\n', 'commit_message': 'Merge target [ci skip]'})
            target_head = api(config, branches + '/' + target)['commit']['id']
            assert target_head not in (head, default_sha)
            changes[target].add(target_head)
        else:
            changes[target].add(head)
        review = api(config, project_api + '/merge_requests', 'POST',
                     {'source_branch': source, 'target_branch': target, 'title': prefix,
                      'remove_source_branch': False, 'squash': False})
        review_path = project_api + f"/merge_requests/{review['iid']}"
        deadline = time.monotonic() + 40
        while api(config, review_path)['detailed_merge_status'] != 'mergeable':
            assert time.monotonic() < deadline, 'stock GitLab could not prepare the fixture merge'
            time.sleep(.5)

        with test_instance(args, review['id']) as upstream, ce_browser.gateway(args.gateway, upstream, base) as (port, _):
            with sync_playwright() as driver:
                with driver.chromium.launch(executable_path=os.environ.get('CHROMIUM')) as browser:
                    context = ce_browser.browser_context(browser, base, 'desktop', port)
                    page = context.new_page()
                    ce_browser.sign_in(page, config, base, True)
                    route = path + f"/-/merge_requests/{review['iid']}"
                    assert page.goto(base + route).status == 200
                    button = page.get_by_test_id('merge-button')
                    expect(button).to_be_enabled(timeout=20000)
                    with page.expect_response(lambda response: response.request.method == 'POST' and
                                              urlsplit(response.url).path == route + '/merge') as submitted:
                        button.click()
                    response = submitted.value
                    assert response.status == 200
                    assert native_rpc in response.headers.get('x-forge-lab-gitaly', '').split(','), response.json()
                    page.reload()
                    expect(page.get_by_test_id('merged-status-content')).to_be_visible(timeout=20000)
        deadline = time.monotonic() + 15
        while True:
            stored = api(config, review_path)
            if stored['state'] == 'merged':
                break
            assert time.monotonic() < deadline, stored['state']
            time.sleep(.25)
        tip = api(config, branches + '/' + target)['commit']
        if args.merge_commit:
            assert tip['parent_ids'] == [target_head, head], tip
            changes[target].add(tip['id'])
            assert stored['merge_commit_sha'] == tip['id']
            for name in (prefix + '.txt', prefix + '-target.txt'):
                assert api(config, project_api + f'/repository/files/{name}?ref={tip["id"]}')['commit_id'] == tip['id']
        else:
            assert stored['merge_commit_sha'] in (None, head), stored['merge_commit_sha']
            assert tip['id'] == head
        result = {'project': args.project, 'original_ce_merge_button': True, 'native_gitaly_rpc': native_rpc,
                  'merge_worker_in_process': True, 'same_target_through_stock_rest': True,
                  'rest_merge_commit_sha': stored['merge_commit_sha'], 'parent_ids': tip['parent_ids'],
                  'old': target_head, 'new': tip['id']}
        if not args.merge_commit:
            result['native_gitaly_fast_forward'] = True
        return result
    finally:
        try:
            if review_path:
                delete(review_path)
            for branch, expected in changes.items():
                endpoint = branches + '/' + branch
                try:
                    if api(config, endpoint)['commit']['id'] in expected:
                        delete(endpoint)
                except HTTPError as error:
                    if error.code != 404:
                        raise
        finally:
            if previous_method != method and api(config, project_api)['merge_method'] == method:
                api(config, project_api, 'PUT', {'merge_method': previous_method})


def tag_lifecycle(args, config):
    base = config['base'].rstrip('/')
    path = '/' + args.project + '/-/tags'
    project_api = '/projects/' + quote(args.project, safe='')
    project = api(config, project_api)
    assert project['visibility'] == 'private' and project['id'] == args.id
    branch = project['default_branch']
    expected = api(config, project_api + '/repository/branches/' + quote(branch, safe=''))['commit']['id']
    prefix = 'forge-tag-ui-' + uuid4().hex[:12]
    tags = {prefix + '-light': '', prefix + '-annotated': 'Scoped annotated tag fixture'}
    try:
        with test_instance(args) as upstream, ce_browser.gateway(args.gateway, upstream, base) as (port, _):
            with sync_playwright() as driver:
                with driver.chromium.launch(executable_path=os.environ.get('CHROMIUM')) as browser:
                    context = ce_browser.browser_context(browser, base, 'desktop', port)
                    page = context.new_page()
                    ce_browser.sign_in(page, config, base, True)
                    for name, message in tags.items():
                        assert page.goto(base + path + '/new').status == 200
                        form = page.locator('#new-tag-form')
                        expect(form.locator('input[name=ref]')).to_have_value(branch, timeout=20000)
                        form.get_by_test_id('tag-name-field').fill(name)
                        if message:
                            form.get_by_test_id('tag-message-field').fill(message)
                        with page.expect_response(lambda response: response.request.method == 'POST' and
                                                  urlsplit(response.url).path == path) as submitted:
                            form.get_by_test_id('create-tag-button').click()
                        response = submitted.value
                        assert response.status == 302, response.status
                        native = 'UserCreateTag' in response.headers.get('x-forge-lab-gitaly', '').split(',')
                        assert native, response.headers.get('x-forge-lab-gitaly')
                        page.wait_for_url(base + path + '/' + name)
                        stored = api(config, project_api + '/repository/tags/' + name)
                        assert stored['commit']['id'] == expected and stored['name'] == name
                        if message:
                            assert stored['message'].strip() == message and stored['target'] != expected
                        else:
                            assert not stored['message'] and stored['target'] == expected
                        page.wait_for_load_state('load')
                        page.get_by_role('button', name='Delete tag', exact=True).click()
                        with page.expect_response(lambda response: response.request.method == 'POST' and
                                                  urlsplit(response.url).path == path + '/' + name) as removed:
                            page.get_by_test_id('delete-tag-confirmation-button').click()
                        response = removed.value
                        assert response.status == 303, response.status
                        assert 'UserDeleteTag' in response.headers.get('x-forge-lab-gitaly', '').split(',')
                        page.wait_for_url(base + path)
                        try:
                            api(config, project_api + '/repository/tags/' + name)
                        except HTTPError as error:
                            assert error.code == 404, error.code
                        else:
                            raise AssertionError('stock REST returned the deleted tag')
        return {'project': args.project, 'original_ce_tag_form': True, 'lightweight_written_by_rust': True,
                'annotated_written_by_rust': True, 'stock_rest_confirms_both_targets': True,
                'both_tags_deleted_by_rust': True, 'stock_rest_confirms_both_deletions': True}
    finally:
        for name, message in tags.items():
            endpoint = project_api + '/repository/tags/' + name
            try:
                tag = api(config, endpoint)
                if tag['commit']['id'] == expected and (tag['message'] or '').strip() == message:
                    request = Request(base + '/api/v4' + endpoint, method='DELETE',
                                      headers={'PRIVATE-TOKEN': config['token']})
                    with urlopen(request, timeout=15) as response:
                        assert response.status == 204
            except HTTPError as error:
                if error.code != 404:
                    raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('gateway', 'gitaly', 'ce'):
        parser.add_argument('--' + name, required=True, type=Path)
    for name in ('container', 'relative-path', 'project', 'owner', 'peer'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--id', required=True, type=int)
    scenarios = parser.add_mutually_exclusive_group()
    scenarios.add_argument('--merge', action='store_true', help='Merge a disposable fast-forward MR through the original CE')
    scenarios.add_argument('--merge-commit', action='store_true', help='Create a two-parent merge commit through the original CE')
    scenarios.add_argument('--tag', action='store_true', help='Create and delete lightweight and annotated tags from the original forms')
    arguments = parser.parse_args()
    scenario = tag_lifecycle if arguments.tag else merge_request if arguments.merge or arguments.merge_commit else exercise
    print(json.dumps(scenario(arguments, json.loads(arguments.ce.read_text())), indent=2))
