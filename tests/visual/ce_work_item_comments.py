"""Compare comments and replies from the original work-item forms on stock CE and Rust."""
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
from ce_work_item_updates import PIN, SCHEMA_DIR
from fixture import api

NOTE_SCHEMA = 'public_api/v4/notes.json'
ATTESTATION = 'x-forge-lab-work-item-comment'


def note_mutation(response):
    return (response.request.method == 'POST' and urlsplit(response.url).path == '/api/graphql'
            and response.request.post_data_json.get('operationName') == 'createWorkItemNote')


def exercise(args, owner, peer):
    base = owner['base'].rstrip('/')
    assert peer['base'].rstrip('/') == base and peer['username'] != owner['username']
    project_path = f'/projects/{args.id}'
    project = api(owner, project_path)
    assert project['visibility'] == 'private' and project['path_with_namespace'] == args.project
    issue_path = project_path + f'/issues/{args.issue_iid}'
    issue = api(owner, issue_path)
    assert issue['id'] == args.issue_id and issue['issue_type'] == 'issue'
    url = base + '/' + args.project + f'/-/work_items/{args.issue_iid}'
    peer_id = api(peer, '/user')['id']
    member = f'{project_path}/members/{peer_id}'
    note_path = issue_path + '/notes'

    def remove(path):
        request = Request(base + '/api/v4' + path, method='DELETE',
                          headers={'PRIVATE-TOKEN': owner['token']})
        with urlopen(request, timeout=20) as response:
            assert response.status == 204

    def read_as_outsider():
        try:
            api(peer, note_path)
        except HTTPError as error:
            assert error.code == 404
        else:
            raise AssertionError('private issue notes were readable by the outsider')

    def post(page, mutation):
        with page.expect_response(note_mutation) as submitted:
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

    def write(page, verb, markdown, cleanup, native):
        action = page.get_by_role('button', name=verb, exact=True)
        form = page.locator('form.common-note-form').filter(has=action)
        editor = form.locator('textarea:visible')
        switch = form.get_by_role('button', name='Switch to plain text editing')
        expect(editor.or_(switch)).to_be_visible(timeout=30000)
        if not editor.is_visible():
            switch.click()
        editor.fill(markdown)
        with page.expect_response(note_mutation, timeout=30000) as submitted:
            form.get_by_role('button', name=verb, exact=True).click()
        response = submitted.value
        result = (response.json().get('data') or {}).get('createNote')
        assert response.status == 200 and result and not result['errors'], result
        note = result['note']
        assert note
        note_id = int(note['id'].rsplit('/', 1)[-1])
        cleanup.callback(remove, f'{note_path}/{note_id}')
        assert (response.headers.get(ATTESTATION) == 'rust') == native
        return note_id, note['discussion'], response

    def compare_mode(browser, port, native, cleanup):
        label = uuid4().hex[:8]
        comment = f"Owner's **comment {label}** — Markdown"
        reply = f"Owner's **reply {label}** — Markdown"
        read_as_outsider()
        context = ce_browser.browser_context(browser, base, 'desktop', port)
        try:
            page = context.new_page()
            ce_browser.sign_in(page, owner, base, True)
            assert page.goto(url, wait_until='domcontentloaded').status == 200
            comment_id, discussion, response = write(page, 'Comment', comment, cleanup, native)
            first = page.locator(f'#note_{comment_id}')
            expect(first.locator('strong')).to_have_text(f'comment {label}')
            first.get_by_role('button', name='Reply to comment').click()
            reply_id, updated, _ = write(page, 'Reply', reply, cleanup, native)
            assert updated['id'] == discussion['id']
            assert [row['body'] for row in updated['notes']['nodes']] == [comment, reply]
            expect(page.locator(f'#note_{reply_id} strong')).to_have_text(f'reply {label}')
            assert page.reload(wait_until='domcontentloaded').status == 200
            expect(first.locator('strong')).to_have_text(f'comment {label}')
            reply_rendered = page.locator(f'#note_{reply_id} strong')
            expand = page.get_by_role('button', name='Expand replies', exact=True)
            expect(reply_rendered.or_(expand)).to_be_visible(timeout=30000)
            if not reply_rendered.is_visible():
                expand.click()
            expect(reply_rendered).to_have_text(f'reply {label}')

            mutation = response.request.post_data_json
            mutation['variables']['input']['body'] = ' '
            invalid = post(page, mutation)
            invalid_body = invalid.json()
            rejected = (invalid_body.get('data') or {}).get('createNote')
            assert invalid.status == 200 and rejected and not rejected['note']
            invalid_errors = rejected['errors'] or (rejected.get('quickActionsStatus') or {}).get('errorMessages')
            assert invalid_errors and ATTESTATION not in invalid.headers, invalid_body
        finally:
            context.close()

        path = issue_path + '/discussions/' + discussion['id'].rsplit('/', 1)[-1]
        restored = api(owner, path)
        assert not restored['individual_note']
        assert [entry['id'] for entry in restored['notes']] == [comment_id, reply_id]
        assert [entry['body'] for entry in restored['notes']] == [comment, reply]
        assert all(entry['author']['username'] == owner['username'] and not entry['system']
                   and not entry['internal'] for entry in restored['notes'])
        notes = [entry for entry in api(owner, note_path) if entry['id'] in (comment_id, reply_id)]
        assert len(notes) == 2
        checked = ce_tools.validate_schemas(args.upstream / SCHEMA_DIR, [
            {'route': note_path, 'schema': NOTE_SCHEMA, 'http': 200, 'body': notes}
        ])
        errors = checked[0]['errors']
        assert not errors, errors

        context = ce_browser.browser_context(browser, base, 'desktop', port)
        try:
            page = context.new_page()
            ce_browser.sign_in(page, peer, base, True)
            assert page.goto(url, wait_until='domcontentloaded').status == 404
            assert page.goto(base + '/-/user_settings/profile', wait_until='domcontentloaded').status == 200
            mutation['variables']['input']['body'] = 'This outsider must not comment.'
            refused = post(page, mutation)
            outsider_errors = refused.json().get('errors')
            assert refused.status == 200 and outsider_errors and ATTESTATION not in refused.headers
            names = [entry['message'] for entry in outsider_errors]

            membership = api(owner, project_path + '/members', 'POST', {'user_id': peer_id, 'access_level': 10})
            assert membership['access_level'] == 10
            try:
                assert page.goto(url, wait_until='domcontentloaded').status == 200
                guest_id, _, _ = write(page, 'Comment', 'Guest **comment** ' + label, cleanup, False)
                value = api(owner, f'{note_path}/{guest_id}')
                assert value['author']['username'] == peer['username']
            finally:
                remove(member)
            read_as_outsider()
        finally:
            context.close()
        return invalid_errors, names

    with ExitStack() as cleanup:
        with sync_playwright() as playwright:
            with playwright.chromium.launch(executable_path=os.environ.get('CHROMIUM')) as browser:
                with ce_browser.gateway(args.gateway, base, base) as (port, _):
                    stock_errors = compare_mode(browser, port, False, cleanup)
                with test_instance(args, work_item_id=args.issue_id, create_comments=True) as upstream, ce_browser.gateway(
                        args.gateway, upstream, base) as (port, _):
                    rust_errors = compare_mode(browser, port, True, cleanup)
        assert stock_errors == rust_errors
    return {
        'original_comment_and_reply_forms_write_through_rust_for_selected_actor': True,
        'comment_and_reply_keep_their_discussion_after_reload': True,
        'rest_note_list_passes_original_ce_schema': True,
        'guest_comments_and_outsider_refusal_match_ce': True,
        'blank_body_refusal_matches_ce': True,
        'rust_insert_rolled_back_with_outer_rails_transaction': True,
        'fixture_notes_and_membership_removed': True,
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('gateway', 'gitaly', 'ce', 'peer-ce', 'work-item-library', 'upstream'):
        parser.add_argument('--' + name, required=True, type=Path)
    for name in ('container', 'relative-path', 'project', 'owner', 'peer'):
        parser.add_argument('--' + name, required=True)
    for name in ('id', 'issue-id', 'issue-iid'):
        parser.add_argument('--' + name, required=True, type=int)
    arguments = parser.parse_args()
    git = ['git', '-C', arguments.upstream]
    revision = subprocess.check_output(git + ['rev-parse', 'HEAD'], text=True).strip()
    if revision != PIN:
        raise AssertionError(f'Unexpected upstream revision {revision}')
    subprocess.run(git + ['diff', '--quiet', 'HEAD', '--', SCHEMA_DIR], check=True)
    print(json.dumps(exercise(arguments, json.loads(arguments.ce.read_text()),
                             json.loads(arguments.peer_ce.read_text())), indent=2))
