"""Compare immediate Developer membership revocation on CE and its preview gateway."""
import argparse
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from ce_conditional_pipeline_browser import ce_browser, forge, git, PIN, project, smoke
from ce_pipeline_inputs_gateway import DOCUMENT, OPERATION, request_preview
from ci_deployments import wait_for


def without_typenames(value):
    if isinstance(value, dict):
        return {key: without_typenames(item) for key, item in value.items() if key != '__typename'}
    if isinstance(value, list):
        return [without_typenames(item) for item in value]
    return value


def ready_stock_query(page, query):
    def read():
        response = request_preview(page, query)
        assert response['status'] == 200 and not response['body'].get('errors'), response
        if response['body']['data']['project']['ciPipelineCreationInputs'] is not None:
            return response
        return None

    return wait_for(read, 'stock CE input reactive cache did not populate')


def exercise(browser, binary, binding, owner, developer, stock, unrelated, document):
    origin = developer['base']
    query = {'query': document, 'operationName': OPERATION,
             'variables': {'fullPath': stock['path'], 'ref': 'main'}}
    other_query = query | {'variables': query['variables'] | {'fullPath': unrelated['path']}}
    with ce_browser.gateway(binary, origin, origin, pipeline_inputs_binding=binding) as (port, _):
        native = ce_browser.browser_context(browser, origin, 'desktop')
        proxied = ce_browser.browser_context(browser, origin, 'desktop', port)
        try:
            native_page = native.new_page()
            gateway_page = proxied.new_page()
            url = origin + '/' + stock['path'] + '/-/pipelines/new'
            for page, via_gateway in ((native_page, False), (gateway_page, True)):
                ce_browser.sign_in(page, developer, origin, proxied=via_gateway)
                assert page.goto(url, wait_until='domcontentloaded').ok
                size = page.get_by_test_id('input-row').filter(has=page.get_by_text('size', exact=True))
                expect(size.get_by_test_id('base-dropdown-toggle')).to_have_text('small', timeout=30000)

            direct = ready_stock_query(native_page, query)
            routed = request_preview(gateway_page, query)
            assert direct['status'] == routed['status'] == 200, (direct, routed)
            assert direct['route'] is None and routed['route'] == 'forge-pipeline-inputs'
            assert direct['body'] == without_typenames(routed['body']), (direct, routed)
            row = direct['body']['data']['project']
            assert row['id'] == f"gid://gitlab/Project/{stock['id']}" and row['ciPipelineCreationInputs']

            members = stock['scope'] + '/members/' + str(developer['user_id'])
            assert owner['username'] != developer['username']
            assert stock['call'](members)['access_level'] == 30
            stock['call'](members, 'DELETE', expected=204)

            # Read in the same browser sessions immediately after DELETE returns.
            direct = request_preview(native_page, query)
            routed = request_preview(gateway_page, query)
            assert direct == {'status': 200, 'route': None,
                              'body': {'data': {'project': None}}}, direct
            assert routed['status'] == 403 and routed['route'] is None, routed
            assert 'data' not in routed['body'] and routed['body']['errors'], routed

            url = origin + '/' + unrelated['path'] + '/-/pipelines/new'
            assert gateway_page.goto(url, wait_until='domcontentloaded').ok
            size = gateway_page.get_by_test_id('input-row').filter(
                has=gateway_page.get_by_text('size', exact=True))
            expect(size.get_by_test_id('base-dropdown-toggle')).to_have_text('small', timeout=30000)
            native_other = ready_stock_query(native_page, other_query)
            gateway_other = request_preview(gateway_page, other_query)
            assert native_other['status'] == gateway_other['status'] == 200
            assert native_other['route'] is None and gateway_other['route'] == 'gitlab-ce'
            assert native_other['body'] == gateway_other['body']
            other_project = gateway_other['body']['data']['project']
            assert other_project['id'] == f"gid://gitlab/Project/{unrelated['id']}"
            assert other_project['ciPipelineCreationInputs'], other_project
        finally:
            proxied.close()
            native.close()
    return {'original_conditional_input_data_matches_for_developer': True,
            'first_stock_request_after_revocation_returns_null_project': True,
            'first_gateway_request_after_revocation_returns_403_without_fallback': True,
            'unchanged_query_to_other_private_project_remains_on_ce': True}


def run(args, owner, developer):
    assert developer['base'] == owner['base'] and urlsplit(owner['base']).hostname == '127.0.0.1'
    nonce = uuid4().hex[:8]
    label, other = 'gateway-member-bound-' + nonce, 'gateway-member-other-' + nonce
    ce_env, rust_env = os.environ.copy(), os.environ.copy()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        ce_root, other_root, forge_root = (root / name for name in ('ce', 'other', 'forge'))
        for place in ce_root, other_root, forge_root:
            place.mkdir()
        with (
            project(ce_root, ce_env, owner['base'], owner, label) as stock,
            project(other_root, ce_env, owner['base'], owner, other) as unrelated,
            forge(forge_root, rust_env, owner['username']) as (base, forge_owner),
            project(forge_root, rust_env, base, forge_owner, label) as rust,
        ):
            assert stock['path'] == rust['path'] and stock['sha'] == rust['sha']
            for fixture in stock, unrelated:
                fixture['call'](fixture['scope'] + '/members', 'POST', {
                    'user_id': developer['user_id'], 'access_level': 30,
                }, 201)
            token = smoke.run(smoke.BINARY, 'create-user', developer['username'],
                              env=rust_env).stdout.decode().strip()
            status, data = smoke.api(base, '/api/v4/user', 'Bearer ' + token)
            assert status == 200
            forge_developer = json.loads(data)['id']
            rust['call'](rust['scope'] + '/members', 'POST', {
                'user_id': forge_developer, 'access_level': 30,
            }, 201)

            binding = root / 'pilot.json'
            with os.fdopen(os.open(binding, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'w') as file:
                json.dump({'forge_origin': base, 'project_path': stock['path'],
                           'username': developer['username'], 'ce_user_id': developer['user_id'],
                           'ce_project_id': stock['id'], 'forge_project_id': rust['id'],
                           'forge_token': token}, file)
            with sync_playwright() as driver, driver.chromium.launch(executable_path=os.environ.get('CHROMIUM')) as browser:
                observed = exercise(browser, args.gateway, binding, owner, developer, stock,
                                    unrelated, (args.upstream / DOCUMENT).read_text())
            permission = rust['call'](rust['scope'] + f'/members/{forge_developer}')
            assert permission['access_level'] == 30
            return observed | {'forge_developer_membership_retained_during_ce_revocation': True}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('gateway', 'ce', 'upstream', 'output'):
        parser.add_argument('--' + name, required=True, type=Path)
    args = parser.parse_args()
    assert git(args.upstream, 'rev-parse', 'HEAD') == PIN
    assert git(args.upstream, 'diff', 'HEAD', '--', str(DOCUMENT)) == ''
    credentials = json.loads(args.ce.read_text().splitlines()[-1])
    result = run(args, credentials['owner'], credentials['developer'])
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')
