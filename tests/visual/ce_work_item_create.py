"""Compare stock and Rust-backed creation through the original work-item form."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from ce_native_branch import ce_browser, ce_tools, test_instance
from ce_work_item_updates import ISSUE_SCHEMA, PIN, SCHEMA_DIR
from fixture import api


def graph_create(response):
    request = response.request
    return (request.method == 'POST' and urlsplit(response.url).path == '/api/graphql'
            and request.post_data_json.get('operationName') == 'createWorkItem')


def exercise(args, owner, outsider):
    base = owner['base'].rstrip('/')
    assert outsider['base'].rstrip('/') == base and owner['username'] != outsider['username']
    project_api = f'/projects/{args.id}'
    project = api(owner, project_api)
    assert project['visibility'] == 'private' and project['path_with_namespace'] == args.project
    project_path = '/' + args.project
    form = base + project_path + '/-/work_items/new'
    suffix = uuid4().hex[:8]
    markdown = "Owner's **creation fixture** — Markdown"

    def remove_issue(iid):
        path = f'/api/v4{project_api}/issues/{iid}'
        request = Request(base + path, method='DELETE', headers={'PRIVATE-TOKEN': owner['token']})
        with urlopen(request, timeout=15) as response:
            assert response.status == 204

    def post(page, mutation):
        with page.expect_response(graph_create) as submitted:
            page.evaluate('''async body => {
                await fetch('/api/graphql', {
                    method: 'POST',
                    headers: {
                        'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]').content,
                        'Content-Type': 'application/json',
                    },
                    body: JSON.stringify(body),
                });
            }''', mutation)
        return submitted.value

    def compare_mode(browser, port, native, cleanup):
        context = ce_browser.browser_context(browser, base, 'desktop', port)
        records = []
        try:
            page = context.new_page()
            ce_browser.sign_in(page, owner, base, True)
            for index in range(2):
                title = f"Issue creation QA {suffix} — owner's issue {index + 1}"
                assert page.goto(form, wait_until='domcontentloaded').status == 200
                page.get_by_test_id('work-item-title-input').fill(title)
                wrapper = page.get_by_test_id('work-item-description-wrapper')
                editor = wrapper.locator('textarea[id="work-item-description"]')
                switch = wrapper.get_by_role('button', name='Switch to plain text editing')
                expect(editor.or_(switch)).to_be_visible(timeout=30000)
                if not editor.is_visible():
                    switch.click()
                editor.fill(markdown)
                with page.expect_response(graph_create) as submitted:
                    page.get_by_test_id('create-button').click()
                response = submitted.value
                body = response.json()
                result = (body.get('data') or {}).get('workItemCreate')
                assert response.status == 200 and result, body.get('errors')
                issue = result['workItem']
                if issue:
                    cleanup.callback(remove_issue, int(issue['iid']))
                assert issue and result['errors'] == [], result['errors']
                assert (response.headers.get('x-forge-lab-work-item-create') == 'rust') == native
                path = project_api + f"/issues/{issue['iid']}"
                stored = api(owner, path)
                assert stored['title'] == title and stored['description'] == markdown
                assert stored['author']['username'] == owner['username'] and stored['state'] == 'opened'
                assert stored['issue_type'] == 'issue'
                assert issue['id'].endswith('/' + str(stored['id']))
                read = base + project_path + f"/-/work_items/{issue['iid']}"
                assert page.goto(read, wait_until='domcontentloaded').status == 200
                expect(page.get_by_test_id('work-item-title')).to_have_text(title)
                expect(page.get_by_test_id('work-item-description-wrapper').locator('strong')).to_have_text(
                    'creation fixture')
                records.append((path, stored))

            mutation = response.request.post_data_json
            mutation['variables']['input']['title'] = ' '
            rejected = post(page, mutation)
            rejected_result = rejected.json()['data']['workItemCreate']
            assert rejected_result['workItem'] is None and rejected_result['errors']
            assert 'x-forge-lab-work-item-create' not in rejected.headers

            cases = [{'route': path, 'schema': ISSUE_SCHEMA, 'http': 200, 'body': record}
                     for path, record in records]
            checked = ce_tools.validate_schemas(args.upstream / SCHEMA_DIR, cases)
            assert all(not row['errors'] for row in checked)
        finally:
            context.close()

        context = ce_browser.browser_context(browser, base, 'desktop', port)
        try:
            page = context.new_page()
            ce_browser.sign_in(page, outsider, base, True)
            assert page.goto(form, wait_until='domcontentloaded').status == 404
            assert page.goto(base + '/-/user_settings/profile', wait_until='domcontentloaded').status == 200
            mutation['variables']['input']['title'] = f'Private creation must be denied {suffix}'
            refused = post(page, mutation)
            error = refused.json().get('errors')
            assert refused.status == 200 and error and 'x-forge-lab-work-item-create' not in refused.headers
            names = [entry['message'] for entry in error]
        finally:
            context.close()

        iids = [record['iid'] for _, record in records]
        assert iids[0] < iids[1]
        return iids, rejected_result['errors'], names

    with ExitStack() as cleanup:
        with sync_playwright() as playwright:
            with playwright.chromium.launch(executable_path=os.environ.get('CHROMIUM')) as browser:
                with ce_browser.gateway(args.gateway, base, base) as (port, _):
                    stock_iids, *stock_errors = compare_mode(browser, port, False, cleanup)
                with test_instance(args, create_issues=True) as upstream, ce_browser.gateway(
                        args.gateway, upstream, base) as (port, _):
                    rust_iids, *rust_errors = compare_mode(browser, port, True, cleanup)
        assert max(stock_iids) < min(rust_iids) and stock_errors == rust_errors
    return {
        'original_form_creates_two_plain_project_issues': True,
        'generated_ids_and_project_iids_continue_stock_numbering': True,
        'independent_rest_read_and_original_schema_match': True,
        'markdown_rendering_and_author_match': True,
        'invalid_title_and_private_project_denials_match': True,
        'rust_insert_rolled_back_with_outer_rails_transaction': True,
        'fixtures_removed': True,
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('gateway', 'gitaly', 'ce', 'peer-ce', 'work-item-library', 'upstream'):
        parser.add_argument('--' + name, required=True, type=Path)
    for name in ('container', 'relative-path', 'project', 'owner', 'peer'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--id', required=True, type=int)
    arguments = parser.parse_args()
    git = ['git', '-C', arguments.upstream]
    revision = subprocess.check_output(git + ['rev-parse', 'HEAD'], text=True).strip()
    if revision != PIN:
        raise AssertionError(f'Unexpected upstream revision {revision}')
    subprocess.run(git + ['diff', '--quiet', 'HEAD', '--', SCHEMA_DIR], check=True)
    print(json.dumps(exercise(arguments, json.loads(arguments.ce.read_text()),
                              json.loads(arguments.peer_ce.read_text())), indent=2))
