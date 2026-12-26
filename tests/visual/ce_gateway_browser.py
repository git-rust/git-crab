"""Run stock GitLab CE browser and Git journeys through the Rust gateway."""
import argparse
import base64
import hashlib
from html.parser import HTMLParser
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote, urlencode, urljoin, urlsplit
from urllib.request import urlopen
import uuid

from PIL import Image
from playwright.sync_api import expect, sync_playwright

from capture import SIZES
from fixture import api, git

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ce_web_gateway import gateway, request


def declared_assets(markup, base):
    class Assets(HTMLParser):
        def __init__(self):
            super().__init__()
            self.sources = set()

        def handle_starttag(self, tag, attributes):
            attributes = dict(attributes)
            if tag == 'script':
                source = attributes.get('src')
            elif tag == 'link' and attributes.get('rel') == 'stylesheet':
                source = attributes.get('href')
            else:
                return
            if source:
                resolved = urljoin(base + '/', source)
                if resolved.startswith(base + '/assets/'):
                    self.sources.add(urlsplit(resolved).path)

    assets = Assets()
    assets.feed(markup)
    return sorted(assets.sources)


def asset_hash(base, url, gateway_port, local_assets=False):
    if gateway_port is None:
        with urlopen(base + url, timeout=15) as response:
            return hashlib.sha256(response.read()).hexdigest()
    status, headers, content = request(gateway_port, base, url)
    assert status == 200 and headers['X-Forge-Web'] == ('gitlab-ce-assets' if local_assets else 'gitlab-ce'), (status, url)
    return hashlib.sha256(content).hexdigest()


def sign_in(page, config, base, proxied):
    response = page.goto(base + '/users/sign_in', wait_until='domcontentloaded')
    assert (response.headers.get('x-forge-web') == 'gitlab-ce') == proxied
    page.locator('[name="user[login]"]').fill(config['username'])
    page.locator('[name="user[password]"]').fill(config['password'])
    with page.expect_response(lambda value: '/users/sign_in' in value.url and value.request.method == 'POST') as login:
        page.get_by_test_id('sign-in-button').click()
    assert login.value.status in (302, 303), login.value.status
    assert (login.value.headers.get('x-forge-web') == 'gitlab-ce') == proxied
    page.wait_for_url(lambda url: urlsplit(url).path != '/users/sign_in')
    identity = page.evaluate('''async () => {
        const response = await fetch('/api/v4/user');
        if (!response.ok) return { status: response.status };
        const { username } = await response.json();
        return { username, through_gateway: response.headers.get('x-forge-web') === 'gitlab-ce' };
    }''')
    assert identity == {'username': config['username'], 'through_gateway': proxied}, identity


def browser_context(browser, base, size, proxy_port=None):
    width, height = SIZES[size]
    proxy = {'server': f'http://127.0.0.1:{proxy_port}', 'bypass': '<-loopback>'} if proxy_port else None
    context = browser.new_context(proxy=proxy, viewport={'width': width, 'height': height}, locale='en-US',
                                  reduced_motion='reduce', color_scheme='light', is_mobile=size == 'mobile',
                                  has_touch=size == 'mobile')
    context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(base + '/') else route.abort())
    return context


def git_proxy_environment(config, port):
    identity = base64.b64encode(f"{config['username']}:{config['token']}".encode()).decode()
    return {'NO_PROXY': '', 'no_proxy': '', 'GIT_TERMINAL_PROMPT': '0', 'GIT_CONFIG_COUNT': '2',
            'GIT_CONFIG_KEY_0': 'http.proxy', 'GIT_CONFIG_VALUE_0': f'http://127.0.0.1:{port}',
            'GIT_CONFIG_KEY_1': 'http.extraHeader', 'GIT_CONFIG_VALUE_1': 'Authorization: Basic ' + identity}


def verify_pushed_pipeline(page, config, base, project, branch, head):
    scope = f"/projects/{project['id']}/pipelines"
    query = urlencode({'ref': branch, 'sha': head, 'source': 'push'})
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        pipelines = api(config, scope + '?' + query)
        assert len(pipelines) <= 1
        if pipelines and pipelines[0]['status'] == 'pending':
            pipeline, = pipelines
            break
        time.sleep(.25)
    else:
        raise AssertionError('Git push did not create an original pending pipeline')

    project_path = '/' + project['path_with_namespace']
    pipeline_path = project_path + f"/-/pipelines/{pipeline['id']}"
    index = base + project_path + '/-/pipelines?' + urlencode({'ref': branch})
    response = page.goto(index, wait_until='domcontentloaded')
    assert response.status == 200 and response.headers.get('x-forge-web') == 'gitlab-ce'
    link = page.get_by_test_id('pipeline-url-link').and_(page.locator(f'a[href="{pipeline_path}"]'))
    row = page.get_by_test_id('pipeline-table-row').filter(has=link)
    expect(row).to_contain_text('Pending', timeout=20000)
    expect(row).to_contain_text(head[:8])
    link.focus()
    with page.expect_navigation(wait_until='domcontentloaded') as opened:
        page.keyboard.press('Enter')
    assert opened.value.status == 200 and opened.value.headers.get('x-forge-web') == 'gitlab-ce'
    expect(page).to_have_url(base + pipeline_path)
    expect(page.locator('main')).to_contain_text('verify_gateway')

    page.goto(index, wait_until='domcontentloaded')
    row.get_by_test_id('pipelines-cancel-button').click()
    stop = page.get_by_test_id('pipeline-stop-modal').get_by_role('button', name='Stop pipeline')
    with page.expect_response(lambda item: urlsplit(item.url).path == '/api/graphql'
                              and 'cancelPipelineMutation' in (item.request.post_data or '')) as canceled:
        stop.click()
    assert canceled.value.status == 200 and canceled.value.headers.get('x-forge-web') == 'gitlab-ce'
    pipeline_api = scope + f"/{pipeline['id']}"
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        actual = api(config, pipeline_api)
        assert actual['sha'] == head
        if actual['status'] == 'canceled':
            break
        time.sleep(.25)
    else:
        raise AssertionError('original pipeline did not stop after the browser action')
    # The GraphQL mutation returns only errors. Reload the list to read fresh state.
    page.reload(wait_until='domcontentloaded')
    expect(row).to_contain_text('Canceled', timeout=20000)
    jobs = api(config, pipeline_api + '/jobs')
    assert [(job['name'], job['status']) for job in jobs] == [('verify_gateway', 'canceled')]
    return {'id': pipeline['id'], 'source': 'push', 'opened_by_keyboard': True,
            'stopped_in_original_web': True, 'canceled_status_after_reload': True}


def write_flow(browser, config, base, port, project_name):
    project_path = f"/{config['username']}/{project_name}"
    project = api(config, '/projects/' + quote(project_path[1:], safe=''))
    assert project['visibility'] == 'private' and project['path_with_namespace'] == project_path[1:]
    branch = 'ce-gateway-write-' + uuid.uuid4().hex[:8]
    scope = f"/api/v4/projects/{project['id']}/repository/branches"
    body = json.dumps({'branch': branch, 'ref': project['default_branch']}).encode()
    code, headers, response = request(port, base, scope, 'POST', body, {
        'Content-Type': 'application/json', 'PRIVATE-TOKEN': config['token'],
    })
    assert code == 201 and headers['X-Forge-Web'] == 'gitlab-ce', code
    assert json.loads(response)['name'] == branch
    with tempfile.TemporaryDirectory(prefix='ce-gateway-write-') as directory:
        work = Path(directory)
        remote = base + project_path + '.git'
        proxy = git_proxy_environment(config, port)
        git(work, 'clone', '--branch', branch, remote, 'source', env=proxy)
        root = work / 'source'
        (root / 'gateway-test.md').write_text('# Rust gateway write fixture\n')
        (root / '.gitlab-ci.yml').write_text(f'verify_gateway:\n  script: echo gateway\n  tags: [{branch}]\n')
        git(root, 'add', 'gateway-test.md', '.gitlab-ci.yml')
        git(root, '-c', 'user.name=Gateway QA', '-c', 'user.email=qa@example.test',
            'commit', '-m', 'Publish through the Rust gateway')
        head = git(root, 'rev-parse', 'HEAD')
        git(root, 'push', 'origin', f'HEAD:refs/heads/{branch}', env=proxy)
    latest = api(config, f"/projects/{project['id']}/repository/branches/{branch}")
    assert latest['commit']['id'] == head
    context = browser_context(browser, base, 'desktop', port)
    try:
        page = context.new_page()
        sign_in(page, config, base, True)
        shown = page.goto(base + project_path + '/-/commits/' + branch, wait_until='domcontentloaded')
        assert shown.status == 200 and shown.headers.get('x-forge-web') == 'gitlab-ce'
        expect(page.locator('main')).to_contain_text('Publish through the Rust gateway')
        pipeline = verify_pushed_pipeline(page, config, base, project, branch, head)
    finally:
        context.close()
    return {'project': project['path_with_namespace'], 'branch': branch, 'sha': head,
            'visible_in_original_commit_history': True, 'pipeline': pipeline}


def update_profile(browser, config, base, port):
    settings = '/-/user_settings/profile'
    before = api(config, '/user')['name']
    updated = 'Web profile check ' + uuid.uuid4().hex[:8]
    context = browser_context(browser, base, 'desktop', port)
    page = context.new_page()

    def save(name):
        response = page.goto(base + settings, wait_until='domcontentloaded')
        assert response.status == 200 and response.headers.get('x-forge-web') == 'gitlab-ce'
        page.locator('input[name="user[name]"], [data-testid="full-name-group"] input').filter(visible=True).fill(name)
        button = page.get_by_role('button', name='Update profile settings')
        button.focus()
        with page.expect_response(lambda value: urlsplit(value.url).path == settings
                                  and value.request.method in ('POST', 'PUT')) as saved:
            page.keyboard.press('Enter')
        assert (saved.value.ok or saved.value.status in (302, 303)) and saved.value.headers.get('x-forge-web') == 'gitlab-ce', saved.value.status
        assert api(config, '/user')['name'] == name, 'original CE did not persist the name'

    try:
        sign_in(page, config, base, True)
        try:
            save(updated)
            profile = page.goto(base + '/' + config['username'], wait_until='domcontentloaded')
            assert profile.status == 200 and profile.headers.get('x-forge-web') == 'gitlab-ce'
            expect(page.locator('main')).to_contain_text(updated)
        finally:
            if api(config, '/user')['name'] == updated:
                save(before)
            assert api(config, '/user')['name'] == before, 'test profile changed during verification'
    finally:
        context.close()
    return {'original_settings_saved_by_keyboard': True, 'name_visible_on_original_profile': True,
            'verified_by_direct_ce_and_restored': True}


def exercise_commit_list(page, base, project, fixture, proxied):
    route = project + '/-/commits/docs-update'
    response = page.goto(base + route + '?page_size=1', wait_until='domcontentloaded')
    assert response.status == 200
    assert (response.headers.get('x-forge-web') == 'gitlab-ce') == proxied
    rows = page.get_by_test_id('commit-row')
    link = rows.get_by_test_id('commit-title-link')
    expect(rows).to_have_count(1)
    first = project + '/-/commit/' + fixture['source']
    second = project + '/-/commit/' + fixture['head']
    expect(link).to_have_attribute('href', first)
    pagination = page.get_by_test_id('commits-pagination')
    next_page = pagination.get_by_role('button', name=re.compile('next', re.I))
    previous_page = pagination.get_by_role('button', name=re.compile('prev', re.I))
    expect(next_page).to_be_enabled()
    next_page.focus()
    page.keyboard.press('Enter')
    expect(link).to_have_attribute('href', second)
    expect(rows).to_have_count(1)
    expect(previous_page).to_be_enabled()
    previous_page.focus()
    page.keyboard.press('Enter')
    expect(link).to_have_attribute('href', first)

    response = page.goto(base + route + '?page_size=1&message=no-match-for-gateway-check',
                         wait_until='domcontentloaded')
    assert response.status == 200
    assert (response.headers.get('x-forge-web') == 'gitlab-ce') == proxied
    expect(page.get_by_test_id('commits-filtered-empty-state')).to_contain_text('No results found')
    clear = page.get_by_test_id('clear-filters-button')
    clear.focus()
    page.keyboard.press('Enter')
    expect(link).to_have_attribute('href', first)
    return {'first': first, 'second': second, 'keyboard_navigation': True, 'empty_search_and_clear': True}


def verify_project_permissions(browser, owner, reader, base, port, fixture):
    reader = reader | {'base': base}
    project = api(owner, '/projects/' + quote(fixture['path'], safe=''))
    target = base + '/' + fixture['path']
    identity = api(reader, '/user')
    assert project['visibility'] == 'private' and identity['username'] != owner['username']
    members = f"/api/v4/projects/{project['id']}/members"
    member = members + f"/{identity['id']}"
    headers = {'PRIVATE-TOKEN': owner['token'], 'Content-Type': 'application/json'}
    assert request(port, base, member, headers=headers)[0] == 404, 'reader already has a direct role'

    guest = browser_context(browser, base, 'desktop', port)
    try:
        response = guest.new_page().goto(target, wait_until='domcontentloaded')
        assert urlsplit(response.url).path == '/users/sign_in'
        assert response.headers.get('x-forge-web') == 'gitlab-ce'
    finally:
        guest.close()

    context = browser_context(browser, base, 'desktop', port)
    added = False
    try:
        page = context.new_page()
        sign_in(page, reader, base, True)
        assert page.goto(target, wait_until='domcontentloaded').status == 404
        payload = json.dumps({'user_id': identity['id'], 'access_level': 20}).encode()
        response = request(port, base, members, 'POST', payload, headers)
        assert response[0] == 201 and response[1]['X-Forge-Web'] == 'gitlab-ce'
        added = True
        assert json.loads(response[2])['access_level'] == 20
        page.goto(target + '/-/pipelines', wait_until='domcontentloaded')
        expect(page.locator('main')).to_contain_text('There are currently no pipelines.')
        expect(page.get_by_test_id('run-pipeline-button')).to_have_count(0)

        with tempfile.TemporaryDirectory(prefix='ce-gateway-reporter-') as directory:
            root = Path(directory)
            proxy = git_proxy_environment(reader, port)
            git(root, 'clone', target + '.git', 'repository', env=proxy)
            working = root / 'repository'
            assert git(working, 'rev-parse', 'HEAD') == fixture['head']
            ref = 'refs/heads/reporter-write-probe-' + uuid.uuid4().hex[:8]
            denied = subprocess.run(['git', '-C', str(working), 'push', 'origin', f'HEAD:{ref}'],
                                    env=os.environ | proxy, capture_output=True, text=True)
            assert denied.returncode != 0 and 'not allowed to push' in denied.stderr.lower()
            assert not git(working, 'ls-remote', 'origin', ref, env=proxy)

        assert request(port, base, member, 'DELETE', headers=headers)[0] == 204
        added = False
        assert page.goto(target, wait_until='domcontentloaded').status == 404
    finally:
        if added:
            assert request(port, base, member, 'DELETE', headers=headers)[0] == 204
        context.close()
    return {'anonymous_sign_in_redirect': True, 'non_member_denied': True, 'reporter_clone': True,
            'reporter_push_denied': True, 'reporter_pipeline_create_hidden': True, 'revocation_denied': True}


def exercise(binary, config, fixture, output, assets_root, write_project, write_profile, peer=None):
    base = config['base'].rstrip('/')
    version = api(config, '/version')
    assert version['version'] == '19.6.2' and not version['enterprise']
    assert version['revision'].startswith('1d622aeef06'), version['revision']
    project = '/' + fixture['path']
    account = '/' + config['username']
    pages = {
        'profile': (account, [config['username']]),
        'profile-settings': ('/-/user_settings/profile', ['Update profile settings']),
        'ssh-key-settings': ('/-/user_settings/ssh_keys', ['SSH keys']),
        'project': (project, ['README.md']),
        'commits': (project + '/-/commits/main', ['Add source files and README']),
        'commit': (project + '/-/commit/' + fixture['head'], ['Add source files and README']),
        'branches': (project + '/-/branches', ['docs-update']),
        'pipelines': (project + '/-/pipelines', ['There are currently no pipelines.']),
        'work-items': (project + '/-/issues', ['Improve the installation guide']),
        'merge-requests': (project + '/-/merge_requests', ['Document the configuration file']),
        'merge-request-diff': (project + f"/-/merge_requests/{fixture['merge_request']}/diffs", ['CONFIG.md']),
        'wiki': (project + '/-/wikis/' + fixture['wiki'], ['Project handbook']),
    }
    captures = []
    history_actions = {}
    with gateway(binary, base, base, assets_root) as (port, _), sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=os.environ.get('CHROMIUM'),
                                         args=['--proxy-bypass-list=<-loopback>'])
        for size in SIZES:
            pair = {}
            actions = {}
            for side, candidate in [('ce', None), ('gateway', port)]:
                # All fixture content lives on the reference instance. Ignore external image services.
                context = browser_context(browser, base, size, candidate)
                page = context.new_page()
                sign_in(page, config, base, bool(candidate))
                observed = {}
                for name, (path, required) in pages.items():
                    response = page.goto(base + path, wait_until='domcontentloaded', timeout=45000)
                    assert response.status == 200 and page.url.startswith(base + '/'), (name, response.status, page.url)
                    assert (response.headers.get('x-forge-web') == 'gitlab-ce') == bool(candidate), (name, side)
                    for text in required:
                        expect(page.locator('main')).to_contain_text(text, timeout=20000)
                    body = page.locator('body')
                    marker = body.get_attribute('data-page')
                    assert marker, (name, side)
                    # Deferred chunks can arrive before or after the content assertion.
                    assets = declared_assets(response.text(), base)
                    assert assets and not any('/gitlab-ui/' in url for url in assets), (name, side)
                    observed[name] = {'marker': marker, 'title': page.title(), 'url': urlsplit(page.url).path, 'assets': assets}
                    if name in ('profile', 'commits'):
                        page.evaluate('document.fonts.ready')
                        image = Image.open(BytesIO(page.screenshot(animations='disabled', caret='hide'))).convert('RGB')
                        image.save(output / f'{size}-{name}-{side}.webp', lossless=True, method=3)
                pair[side] = observed
                actions[side] = exercise_commit_list(page, base, project, fixture, bool(candidate))
                context.close()
            differences = {name: {key: (stock[key], pair['gateway'][name][key])
                                 for key in stock if stock[key] != pair['gateway'][name][key]}
                           for name, stock in pair['ce'].items() if stock != pair['gateway'][name]}
            assert not differences, (size, differences)
            assert actions['ce'] == actions['gateway'], (size, actions)
            history_actions[size] = actions['gateway']
            for name, data in pair['gateway'].items():
                captures.append({'viewport': size, 'page': name, **{key: value for key, value in data.items() if key != 'assets'},
                                 'asset_count': len(data['assets'])})

        declared = pair['ce']['commits']['assets']
        sample_assets = [next(asset for asset in declared if asset.endswith(extension)) for extension in ('.css', '.js')]
        for asset in sample_assets:
            assert asset_hash(base, asset, port, assets_root is not None) == asset_hash(base, asset, None), asset
        with tempfile.TemporaryDirectory(prefix='ce-web-clone-') as directory:
            root = Path(directory)
            git(root, 'clone', base + project + '.git', 'client', env=git_proxy_environment(config, port))
            assert git(root / 'client', 'rev-parse', 'HEAD') == fixture['head']
        wrote = write_flow(browser, config, base, port, write_project) if write_project else None
        profile_write = update_profile(browser, config, base, port) if write_profile else None
        permissions = verify_project_permissions(browser, config, peer, base, port, fixture) if peer else None
        browser.close()

    (output / 'report.json').write_text(json.dumps({
        'version': version, 'project': fixture['path'], 'head': fixture['head'], 'browser': browser.version,
        'observed': captures, 'identical_original_assets': sample_assets, 'git_clone_sha_matches': True,
        'assets_from_local_ce_build': assets_root is not None,
        'commit_history_actions': history_actions,
        'write_flow': wrote,
        'profile_write': profile_write,
        'project_permissions': permissions,
    }, indent=2) + '\n')
    print(f'PASS: {len(captures)} routes and viewports, stock login, original assets and Git clone through Rust')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', required=True, type=Path)
    parser.add_argument('--ce', required=True, type=Path)
    parser.add_argument('--fixture', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--assets', type=Path)
    parser.add_argument('--write-project', help='Create a branch and push a fixture commit to this separate private test project')
    parser.add_argument('--write-profile', action='store_true', help='Update and restore the disposable QA account display name')
    parser.add_argument('--peer', type=Path, help='Separate non-member QA account for reversible Reporter access checks')
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    exercise(args.binary.resolve(strict=True), json.loads(args.ce.read_text()),
             json.loads(args.fixture.read_text())['ce'], args.output, args.assets, args.write_project, args.write_profile,
             json.loads(args.peer.read_text()) if args.peer else None)
