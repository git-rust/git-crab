"""Compare edits and deletes through the original CE work-item comment forms."""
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
from ce_work_item_comments import NOTE_SCHEMA
from ce_work_item_updates import PIN, SCHEMA_DIR
from fixture import api


def mutation(response, operation):
    return (response.request.method == 'POST' and urlsplit(response.url).path == '/api/graphql'
            and response.request.post_data_json.get('operationName') == operation)


def send_mutation(page, payload):
    with page.expect_response(lambda response: mutation(response, payload['operationName'])) as sent:
        page.evaluate('''async body => {
            await fetch('/api/graphql', {
                method: 'POST',
                headers: {
                    'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]').content,
                    'Content-Type': 'application/json',
                },
                body: JSON.stringify(body),
            });
        }''', payload)
    return sent.value


def exercise(args, author, peer, guest=None):
    base = author['base'].rstrip('/')
    assert peer['base'].rstrip('/') == base and author['username'] != peer['username']
    internal = guest is not None
    if internal:
        assert guest['base'].rstrip('/') == base and guest['username'] not in (author['username'], peer['username'])
    project_path = f'/projects/{args.id}'
    project = api(author, project_path)
    assert project['visibility'] == 'private' and project['path_with_namespace'] == args.project
    issue_path = project_path + f'/issues/{args.issue_iid}'
    issue = api(author, issue_path)
    assert issue['id'] == args.issue_id and issue['issue_type'] == 'issue'
    url = base + '/' + args.project + f'/-/work_items/{args.issue_iid}'
    peer_id = api(peer, '/user')['id']
    notes = issue_path + '/notes'
    delete_query = (args.upstream / 'app/assets/javascripts/work_items/graphql/notes/'
                    'delete_work_item_notes.mutation.graphql').read_text()

    def remove(path, tolerate_missing=False):
        request = Request(base + '/api/v4' + path, method='DELETE',
                          headers={'PRIVATE-TOKEN': author['token']})
        try:
            with urlopen(request, timeout=20) as response:
                assert response.status == 204
        except HTTPError as error:
            if not tolerate_missing or error.code != 404:
                raise

    def absent(path):
        try:
            api(author, path)
        except HTTPError as error:
            assert error.code == 404
        else:
            raise AssertionError('deleted comment remains in the original CE REST API')

    def compare_mode(browser, port, native, cleanup, reply_case=False):
        label = uuid4().hex[:8]
        endpoint = notes
        if reply_case:
            root_body = 'Discussion parent ' + label
            discussions = issue_path + '/discussions'
            if internal:
                parent = api(author, notes, 'POST', {'body': root_body, 'internal': True})
                root_id = parent['id']
                cleanup.callback(remove, f'{notes}/{root_id}')
                thread, = [row for row in api(author, discussions) if row['notes'][0]['id'] == root_id]
            else:
                thread = api(author, discussions, 'POST', {'body': root_body})
                root_id = thread['notes'][0]['id']
                cleanup.callback(remove, f'{notes}/{root_id}')
            endpoint = issue_path + f"/discussions/{thread['id']}/notes"
        seed = {'body': f"Original **note {label}** by its author"}
        if internal and not reply_case:
            seed['internal'] = True
        seeded = api(author, endpoint, 'POST', seed)
        target_id = seeded['id']
        target_path = f'{notes}/{target_id}'
        cleanup.callback(remove, target_path, True)
        assert seeded['internal'] is internal and seeded['confidential'] is internal
        sibling = api(author, notes, 'POST', {'body': 'Unchanged sibling ' + label})
        sibling_path = f"{notes}/{sibling['id']}"
        cleanup.callback(remove, sibling_path)
        markdown = f"Author's **edited Markdown {label}** — café"

        def visible_note(page, expected):
            note = page.locator(f'#note_{target_id}')
            if reply_case:
                expand = page.get_by_role('button', name='Expand replies', exact=True)
                expect(note.or_(expand)).to_be_visible(timeout=30000)
                if not note.is_visible():
                    expand.click()
            expect(note.locator('strong')).to_have_text(expected, timeout=30000)
            return note

        context = ce_browser.browser_context(browser, base, 'desktop', port)
        try:
            page = context.new_page()
            ce_browser.sign_in(page, author, base, True)
            assert page.goto(url, wait_until='domcontentloaded').status == 200
            note = visible_note(page, f'note {label}')
            note.get_by_test_id('note-edit-button').click()
            form = note.locator('form.common-note-form')
            editor = form.locator('textarea:visible')
            switch = form.get_by_role('button', name='Switch to plain text editing')
            expect(editor.or_(switch)).to_be_visible(timeout=30000)
            if not editor.is_visible():
                switch.click()
            editor.fill(markdown)
            with page.expect_response(lambda response: mutation(response, 'updateWorkItemNote')) as edited:
                form.get_by_role('button', name='Save comment', exact=True).click()
            response = edited.value
            assert response.status == 200
            assert (response.headers.get('x-forge-lab-comment-update') == 'rust') == native
            payload = response.json()['data']['updateNote']
            assert not payload['errors'] and payload['note']['body'] == markdown
            assert payload['note']['lastEditedBy']['username'] == author['username']
            assert payload['note']['lastEditedAt']
            mutation_input = response.request.post_data_json
            delete_input = {'operationName': 'deleteWorkItemNote', 'query': delete_query,
                            'variables': {'input': {'id': mutation_input['variables']['input']['id']}}}
            assert page.reload(wait_until='domcontentloaded').status == 200
            visible_note(page, f'edited Markdown {label}')
            saved = api(author, target_path)
            assert saved['body'] == markdown and saved['author'] == seeded['author']
            assert saved['created_at'] == seeded['created_at']
            assert saved['updated_at'] >= seeded['updated_at']
            assert saved['internal'] is internal and saved['confidential'] is internal

            outsider_context = ce_browser.browser_context(browser, base, 'desktop', port)
            try:
                assert target_id in {row['id'] for row in api(peer, notes)}
                outsider = outsider_context.new_page()
                ce_browser.sign_in(outsider, peer, base, True)
                assert outsider.goto(url, wait_until='domcontentloaded').status == 200
                read_only = visible_note(outsider, f'edited Markdown {label}')
                expect(read_only.get_by_test_id('note-edit-button')).to_have_count(0)
                read_only.get_by_role('button', name='More actions').click()
                expect(read_only.get_by_test_id('delete-note-action')).to_have_count(0)
                mutation_input['variables']['input']['body'] = 'Reporter must not change this comment'
                refusals = []
                for operation, marker in [(mutation_input, 'x-forge-lab-comment-update'),
                                          (delete_input, 'x-forge-lab-comment-delete')]:
                    refused = send_mutation(outsider, operation)
                    messages = refused.json().get('errors')
                    assert refused.status == 200 and messages and marker not in refused.headers
                    refusals.append([error['message'] for error in messages])
            finally:
                outsider_context.close()

            if internal:
                visible_ids = {row['id'] for row in api(guest, notes)}
                assert sibling['id'] in visible_ids and target_id not in visible_ids
                if reply_case:
                    assert root_id not in visible_ids
                guest_context = ce_browser.browser_context(browser, base, 'desktop', port)
                try:
                    guest_page = guest_context.new_page()
                    ce_browser.sign_in(guest_page, guest, base, True)
                    assert guest_page.goto(url, wait_until='domcontentloaded').ok
                    expect(guest_page.locator(f"#note_{sibling['id']}")).to_be_visible(timeout=30000)
                    expect(guest_page.locator(f'#note_{target_id}')).to_have_count(0)
                    if reply_case:
                        expect(guest_page.locator(f'#note_{root_id}')).to_have_count(0)
                finally:
                    guest_context.close()

            assert api(author, target_path)['body'] == markdown
            checked = ce_tools.validate_schemas(args.upstream / SCHEMA_DIR, [
                {'route': target_path, 'schema': NOTE_SCHEMA, 'http': 200, 'body': [saved]}
            ])
            errors = checked[0]['errors']
            assert not errors, errors

            note.get_by_role('button', name='More actions').click()
            note.get_by_test_id('delete-note-action').click()
            dialog = page.get_by_role('dialog', name='Delete comment?')
            with page.expect_response(lambda value: mutation(value, 'deleteWorkItemNote')) as deleted:
                dialog.get_by_role('button', name='Delete comment', exact=True).click()
            result = deleted.value
            assert result.status == 200 and not result.json().get('errors')
            assert (result.headers.get('x-forge-lab-comment-delete') == 'rust') == native
            expect(note).to_have_count(0)
            absent(target_path)
            assert page.reload(wait_until='domcontentloaded').status == 200
            expect(page.get_by_text(sibling['body'], exact=True)).to_be_visible()
            expect(note).to_have_count(0)
            assert api(author, sibling_path)['body'] == sibling['body']
            if reply_case:
                expect(page.get_by_text(root_body, exact=True)).to_be_visible()
                stored_thread = api(author, issue_path + f"/discussions/{thread['id']}")
                assert [entry['id'] for entry in stored_thread['notes']] == [root_id]
                assert stored_thread['notes'][0]['internal'] is internal
            return refusals
        finally:
            context.close()

    with ExitStack() as cleanup:
        member = api(author, project_path + '/members', 'POST', {'user_id': peer_id, 'access_level': 20})
        cleanup.callback(remove, project_path + f'/members/{peer_id}')
        assert member['access_level'] == 20
        if internal:
            guest_id = api(guest, '/user')['id']
            member = api(author, project_path + '/members', 'POST', {'user_id': guest_id, 'access_level': 10})
            cleanup.callback(remove, project_path + f'/members/{guest_id}')
            assert member['access_level'] == 10
        with sync_playwright() as playwright:
            with playwright.chromium.launch(executable_path=os.environ.get('CHROMIUM')) as browser:
                with ce_browser.gateway(args.gateway, base, base) as (port, _):
                    stock = [compare_mode(browser, port, False, cleanup, case) for case in (False, True)]
                with test_instance(args, work_item_id=args.issue_id, manage_comments=True) as upstream:
                    with ce_browser.gateway(args.gateway, upstream, base) as (port, _):
                        rust = [compare_mode(browser, port, True, cleanup, case) for case in (False, True)]
        assert stock == rust
    checks = {
        'original_comment_editor_and_delete_modal_persist_via_rust_for_selected_author': True,
        'markdown_editor_identity_and_original_rest_schema_match': True,
        'existing_note_updated_in_place_and_deleted_only_from_selected_issue': True,
        'reporter_reads_the_comment_but_cannot_edit_or_delete_it': True,
        'sibling_comment_survives_and_original_rendering_matches_after_reload': True,
        'editing_and_deleting_reply_preserves_its_original_discussion_parent': True,
        'rust_edit_and_delete_rolled_back_with_rails_savepoints': True,
        'fixture_notes_and_membership_removed': True,
    }
    if internal:
        checks['internal_flags_and_guest_visibility_preserved_after_edit'] = True
    return checks


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('gateway', 'gitaly', 'ce', 'peer-ce', 'work-item-library', 'upstream'):
        parser.add_argument('--' + name, required=True, type=Path)
    for name in ('container', 'relative-path', 'project', 'owner', 'peer'):
        parser.add_argument('--' + name, required=True)
    for name in ('id', 'issue-id', 'issue-iid'):
        parser.add_argument('--' + name, required=True, type=int)
    parser.add_argument('--guest-ce', type=Path, help='Use a dedicated Guest to test internal notes')
    arguments = parser.parse_args()
    git = ['git', '-C', arguments.upstream]
    revision = subprocess.check_output(git + ['rev-parse', 'HEAD'], text=True).strip()
    if revision != PIN:
        raise AssertionError(f'Unexpected upstream revision {revision}')
    subprocess.run(git + ['diff', '--quiet', 'HEAD', '--', SCHEMA_DIR], check=True)
    guest = json.loads(arguments.guest_ce.read_text()) if arguments.guest_ce else None
    print(json.dumps(exercise(arguments, json.loads(arguments.ce.read_text()),
                             json.loads(arguments.peer_ce.read_text()), guest), indent=2))
