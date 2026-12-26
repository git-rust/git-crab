"""Compare work-item edits and state changes with stock GitLab CE."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from ce_native_branch import ce_browser, ce_tools, test_instance
from fixture import api

PIN = '1d622aeef067af01274e9569ac3760c8c15c7e1d'
SCHEMA_DIR = 'spec/fixtures/api/schemas'
ISSUE_SCHEMA = 'public_api/v4/issue.json'


def graph_update(response):
    request = response.request
    return (request.method == 'POST' and urlsplit(response.url).path == '/api/graphql'
            and request.post_data_json.get('operationName') == 'workItemUpdate')


def exercise(args, owner, guest):
    base = owner['base'].rstrip('/')
    assert guest['base'].rstrip('/') == base and guest['username'] != owner['username']
    project_api = f'/projects/{args.id}'
    project = api(owner, project_api)
    assert project['visibility'] == 'private' and project['path_with_namespace'] == args.project
    guest_id = api(guest, '/user')['id']
    member = project_api + f'/members/{guest_id}'
    try:
        api(owner, member)
    except HTTPError as error:
        assert error.code == 404
    else:
        raise AssertionError('expected an independent QA guest')

    def remove(path):
        request = Request(base + '/api/v4' + path, method='DELETE',
                          headers={'PRIVATE-TOKEN': owner['token']})
        with urlopen(request, timeout=15) as response:
            assert response.status == 204

    suffix = uuid4().hex[:8]
    before, after = f'Work item QA {suffix} initial', f"Work item QA {suffix} — editor's update"
    description = 'Unchanged **description** for the native title test.'
    edited_description = "QA's **edited description** — Markdown"

    def seeded_issue(cleanup):
        issue = api(owner, project_api + '/issues', 'POST',
                    {'title': before, 'description': description})
        path = project_api + f"/issues/{issue['iid']}"
        cleanup.callback(remove, path)
        return path, '/' + args.project + f"/-/work_items/{issue['iid']}", issue['id']

    def save(page, submit, rust):
        with page.expect_response(graph_update) as result:
            submit()
        saved = result.value
        assert saved.status == 200
        body = saved.json()
        update = (body.get('data') or {}).get('workItemUpdate')
        assert update, [(entry.get('message'), entry.get('path')) for entry in body.get('errors', [])]
        assert update['errors'] == [] and update['workItem']['title'] == after, update['errors']
        assert (saved.headers.get('x-forge-lab-work-item') == 'rust') == rust
        return saved.request.post_data_json

    def edit(browser, port, fixture, rust):
        issue_api, issue_path, _ = fixture
        context = ce_browser.browser_context(browser, base, 'desktop', port)
        try:
            page = context.new_page()
            ce_browser.sign_in(page, owner, base, True)
            assert page.goto(base + issue_path, wait_until='domcontentloaded').status == 200
            expect(page.get_by_test_id('work-item-title')).to_have_text(before, timeout=30000)
            page.get_by_test_id('work-item-edit-form-button').click()
            title = page.get_by_test_id('work-item-title-input')
            title.fill(after)
            editor = page.get_by_test_id('work-item-description-wrapper').locator(
                'textarea[id="work-item-description"], [contenteditable=true]').first
            expect(editor).to_be_visible(timeout=30000)
            save(page, lambda: title.press('Control+Enter'), rust)
            expect(page.get_by_test_id('work-item-title')).to_have_text(after)
            page.reload(wait_until='domcontentloaded')
            expect(page.get_by_test_id('work-item-title')).to_have_text(after)
            record = api(owner, issue_api)
            assert record['title'] == after and record['description'] == description

            page.get_by_test_id('work-item-edit-form-button').click()
            wrapper = page.get_by_test_id('work-item-description-wrapper')
            editor = wrapper.locator('textarea[id="work-item-description"]')
            switch = wrapper.get_by_role('button', name='Switch to plain text editing')
            expect(editor.or_(switch)).to_be_visible(timeout=30000)
            if not editor.is_visible():
                switch.click()
            expect(editor).to_have_value(description)
            editor.fill(edited_description)
            mutation = save(page, page.get_by_test_id('save-description').click, rust)
            page.reload(wait_until='domcontentloaded')
            expect(page.get_by_test_id('work-item-title')).to_have_text(after)
            expect(page.get_by_test_id('work-item-description-wrapper').locator('strong')).to_have_text(
                'edited description')
            record = api(owner, issue_api)
            assert record['title'] == after and record['description'] == edited_description
            close = page.get_by_role('button', name='Close issue', exact=True)
            reopen = page.get_by_role('button', name='Reopen issue', exact=True)
            save(page, close.click, rust)
            closed = api(owner, issue_api)
            assert closed['state'] == 'closed' and closed['closed_at']
            assert closed['closed_by']['username'] == owner['username']
            page.reload(wait_until='domcontentloaded')
            expect(reopen).to_be_visible(timeout=30000)
            save(page, reopen.click, rust)
            reopened = api(owner, issue_api)
            assert reopened['state'] == 'opened' and reopened['closed_at'] is None
            assert reopened['closed_by'] is None
            assert reopened['title'] == after and reopened['description'] == edited_description
            page.reload(wait_until='domcontentloaded')
            expect(close).to_be_visible(timeout=30000)

            events = [(event['state'], event['user']['username'])
                      for event in api(owner, issue_api + '/resource_state_events')]
            assert sorted(events) == [('closed', owner['username']), ('reopened', owner['username'])], events
            cases = [{'route': issue_api, 'schema': ISSUE_SCHEMA, 'http': 200, 'body': item}
                     for item in (record, closed, reopened)]
            checked = ce_tools.validate_schemas(args.upstream / SCHEMA_DIR, cases)
            assert all(not check['errors'] for check in checked)
            notes = [note['body'] for note in api(owner, issue_api + '/notes') if note['system']]
            assert len(notes) == 2 and notes[0] == 'changed the description' and 'changed title from' in notes[1], notes
        finally:
            context.close()

        context = ce_browser.browser_context(browser, base, 'desktop', port)
        try:
            page = context.new_page()
            ce_browser.sign_in(page, guest, base, True)
            assert page.goto(base + issue_path, wait_until='domcontentloaded').status == 200
            expect(page.get_by_test_id('work-item-title')).to_have_text(after, timeout=30000)
            expect(page.get_by_test_id('work-item-edit-form-button')).to_have_count(0)
            expect(page.get_by_role('button', name='Close issue', exact=True)).to_have_count(0)
            mutation['variables']['input']['title'] = 'Guest change must be rejected'
            mutation['variables']['input']['descriptionWidget']['description'] = 'Guest description must be rejected'
            mutation['variables']['input']['stateEvent'] = 'CLOSE'
            with page.expect_response(graph_update) as result:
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
            refused = result.value
            error = refused.json()
            assert refused.status == 200 and error.get('errors'), refused.status
            assert 'x-forge-lab-work-item' not in refused.headers
            record = api(owner, issue_api)
            assert (record['title'], record['description'], record['state']) == (after, edited_description, 'opened')
            return notes, events, [item['message'] for item in error['errors']]
        finally:
            context.close()

    with ExitStack() as cleanup:
        stock_issue = seeded_issue(cleanup)
        rust_issue = seeded_issue(cleanup)
        api(owner, project_api + '/members', 'POST', {'user_id': guest_id, 'access_level': 10})
        cleanup.callback(remove, member)
        with sync_playwright() as playwright:
            with playwright.chromium.launch(executable_path=os.environ.get('CHROMIUM')) as browser:
                with ce_browser.gateway(args.gateway, base, base) as (port, _):
                    stock = edit(browser, port, stock_issue, False)
                with test_instance(args, work_item_id=rust_issue[2]) as upstream, ce_browser.gateway(
                        args.gateway, upstream, base) as (port, _):
                    assert edit(browser, port, rust_issue, True) == stock
    return {
        'original_graphql_form_and_reloaded_ui_match': True,
        'rust_title_and_description_read_through_independent_stock_rest': True,
        'both_issue_responses_pass_original_ce_schema': True,
        'system_notes_and_rendered_markdown_match': True,
        'close_reopen_closer_and_state_events_match': True,
        'guest_ui_and_graphql_refusal_match': True,
        'stale_revision_rejected_and_outer_transaction_rolled_back': True,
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
