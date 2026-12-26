"""Capture public and authenticated GitLab UI routes with Chromium on a seeded fixture."""
import argparse
from contextlib import suppress
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image
from playwright.sync_api import Error, TimeoutError, sync_playwright

from contracts import Trace, origin
from controls import extract
from fixture import ISSUE, MERGE_REQUEST, WIKI, api, empty_profile


SIZES = {'desktop': (1440, 900), 'mobile': (390, 844)}
STOCK_REPOSITORY_ENTRIES = {
    'tree-root': ('projects:tree:show', 'pages.projects.tree.show'),
    'tree': ('projects:tree:show', 'pages.projects.tree.show'),
    'blob': ('projects:blob:show', 'pages.projects.blob.show'),
    'readme': ('projects:blob:show', 'pages.projects.blob.show'),
}
STOCK_PAGE_ENTRIES = {
    **STOCK_REPOSITORY_ENTRIES,
    'project': ('projects:show', 'pages.projects.show'),
    'issues': ('projects:work_items:index', 'pages.projects.work_items'),
    'issue': ('projects:work_items:show', 'pages.projects.work_items'),
    'merge-requests': ('projects:merge_requests:index', 'pages.projects.merge_requests.index'),
    'merge-request': ('projects:merge_requests:show', 'pages.projects.merge_requests.show'),
    'commits': ('projects:commits:show', 'pages.projects.commits.show'),
    'branches': ('projects:branches:index', 'pages.projects.branches.index'),
    'tags': ('projects:tags:index', 'pages.projects.tags.index'),
    'profile': ('user_settings:profiles:show', 'pages.user_settings.profiles.show'),
}
STOCK_ACCOUNT_ENTRIES = {
    'profile': STOCK_PAGE_ENTRIES['profile'],
    'emails': ('profiles:emails:index', 'pages.profiles'),
    'notifications': ('profiles:notifications:show', 'pages.profiles.notifications.show'),
    'ssh-keys': ('user_settings:ssh_keys:index', 'pages.user_settings.ssh_keys'),
    'personal-access-tokens': ('user_settings:personal_access_tokens:index', 'pages.user_settings.personal_access_tokens'),
    'active-sessions': ('user_settings:active_sessions:index', None),
}
VISIBLE_LOADERS = '''() => Array.from(document.querySelectorAll(
    '.gl-skeleton-loader, .gl-spinner, [aria-busy="true"], [data-testid*="skeleton"]'
)).filter(el => {
    const box = el.getBoundingClientRect();
    return el.checkVisibility() && box.width > 0 && box.height > 0 &&
        box.top < innerHeight && box.bottom > 0 && box.left < innerWidth && box.right > 0;
}).length'''


def routes(fixture, suite="core", brand="GitLab", auto_devops=False):
    if 'empty_profile' in fixture:
        return [('home-empty', '/dashboard/home', ['Good job! All your to-do items are done.', 'No merge requests assigned to you.'], 'main'),
                ('projects-empty', '/dashboard/projects', [f'Welcome to {brand}, ' + fixture['empty_profile'] + '!',
                                                          'Create a project', 'Create a group'], 'main')]
    project = '/' + fixture['path']
    if suite == 'stock-repository':
        return [('tree-root', project + '/-/tree/main', ['README.md', 'src'], 'main')] + [
            row for row in routes(fixture, 'standalone') if row[0] in STOCK_REPOSITORY_ENTRIES
        ]
    if suite == 'standalone':
        core = routes(fixture)
        project_tools = routes(fixture, 'project-tools')
        return [row for row in core if row[0] in {
            'sign-in', 'project', 'tree', 'blob', 'issues', 'issue', 'merge-requests', 'merge-request',
        }] + [row for row in project_tools if row[0] in {'branches', 'tags', 'commits'}] + [
            ('readme', project + '/-/blob/main/README.md', ['Interface parity', 'A small repository'], 'main'),
            ('profile', '/-/user_settings/profile', ['Main settings'], 'main'),
            ('ssh-keys', '/-/user_settings/ssh_keys', ['SSH keys'], 'main'),
        ]
    if suite == 'frontend-contracts':
        names = {'sign-in', 'project', 'tree', 'blob', 'issues', 'issue', 'merge-requests', 'merge-request'}
        return [row for row in routes(fixture) if row[0] in names] + [
            row for row in routes(fixture, 'project-tools') if row[0] in {'branches', 'tags', 'commits'}
        ] + [
            ('readme', project + '/-/blob/main/README.md', ['Interface parity'], 'main'),
            ('profile', '/-/user_settings/profile', ['Main settings'], 'main'),
        ]
    if suite == 'account-settings':
        return [
            ('profile', '/-/user_settings/profile', ['Main settings'], 'main'),
            ('emails', '/-/profile/emails', ['Email addresses', 'Linked emails'], 'main'),
            ('notifications', '/-/profile/notifications', ['Notifications', 'Global notification level'], 'main'),
            ('ssh-keys', '/-/user_settings/ssh_keys', ['SSH keys', 'Your SSH keys'], 'main'),
            ('personal-access-tokens', '/-/user_settings/personal_access_tokens', ['Personal access tokens'], 'main'),
            ('active-sessions', '/-/user_settings/active_sessions', ['Active sessions', 'This is your current session'], 'main'),
        ]
    if suite == 'project-tools':
        # CE treats a repository with Auto DevOps as configured even without .gitlab-ci.yml.
        pipelines = (['There are currently no pipelines.'] if auto_devops
                     else [f'Get started with {brand} CI/CD', 'Try test template'])
        return [(name, project + suffix, words, 'main') for name, suffix, words in [
            ('branches', '/-/branches', ['docs-update', 'main']),
            ('tags', '/-/tags', ['Repository has no tags yet']),
            ('commits', '/-/commits/main', ['Add source files and README']),
            ('new-issue', '/-/issues/new', ['New issue', 'Title']),
            ('new-merge-request', '/-/merge_requests/new', ['Source branch', 'Target branch']),
            ('pipelines', '/-/pipelines', pipelines),
            ('new-pipeline', '/-/pipelines/new', ['Run new pipeline', 'Run for branch name or tag']),
            ('members', '/-/project_members', ['Project members', fixture['path'].split('/')[0]]),
            ('settings', '/edit', ['General Settings', 'Naming, description, topics']),
            ('labels', '/-/labels', ['Labels can be applied to issues and merge requests to categorize them']),
            ('milestones', '/-/milestones', ['Use milestones to track issues and merge requests over a fixed period of time']),
            ('wiki-pages', '/-/wikis/pages', ['Wiki pages', 'Home']),
        ]]
    return [
        ('sign-in', '/users/sign_in', [], '[name="user[password]"]'),
        ('home', '/dashboard/home', [], 'main'),
        ('projects', '/dashboard/projects', ['interface-parity'], 'main'),
        ('project', project, ['README.md', 'src'], 'main'),
        ('tree', project + '/-/tree/main/src', ['main.rs'], 'main'),
        ('blob', project + '/-/blob/main/src/main.rs', ['Hello, world!'], 'main'),
        ('issues', project + '/-/issues', [ISSUE], 'main'),
        ('issue', project + f'/-/issues/{fixture["issue"]}', [ISSUE, 'Add a setup example for local development.'], 'main'),
        ('merge-requests', project + '/-/merge_requests', [MERGE_REQUEST], 'main'),
        ('merge-request', project + f'/-/merge_requests/{fixture["merge_request"]}',
         [MERGE_REQUEST, 'Describe how to configure a local instance.'], 'main'),
        ('wiki', project + '/-/wikis/' + fixture['wiki'], [WIKI, 'Welcome to the project wiki.'], 'main'),
    ]


def relative(url):
    parts = urlsplit(url)
    return parts.path + ('?' + parts.query if parts.query else '')


def launch(driver, base, local_only):
    args = []
    if local_only:
        # Playwright routes only the first URL in a redirect chain. Force Chromium
        # through a closed proxy for every destination except the selected host:port.
        scheme, host, port = origin(base)
        if scheme not in ('http', 'https') or not host or any(c in host for c in '*;,<>'):
            raise ValueError('invalid local browser origin')
        address = f'[{host}]' if ':' in host else host
        args = ['--proxy-server=http://127.0.0.1:0', f'--proxy-bypass-list=<-loopback>;{address}:{port}']
    return driver.chromium.launch(executable_path=os.environ.get('CHROMIUM') or None, args=args)


def context(browser, size, local_only=False, locale='en-US'):
    width, height = SIZES[size]
    return browser.new_context(viewport={'width': width, 'height': height}, screen={'width': width, 'height': height},
                               locale=locale, timezone_id='UTC', reduced_motion='reduce', device_scale_factor=1,
                               color_scheme='light', is_mobile=size == 'mobile', has_touch=size == 'mobile',
                               service_workers='block' if local_only else 'allow')


def restrict_network(ctx, base, blocked):
    allowed = origin(base)

    def http(route):
        requested = origin(route.request.url)
        if requested == allowed:
            route.continue_()
        else:
            blocked.add(requested)
            route.abort()

    def websocket(route):
        requested = origin(route.url)
        if requested == allowed:
            route.connect_to_server()
        else:
            # Playwright mocks routed WebSockets until explicitly connected.
            blocked.add(requested)

    def observe(request):
        requested = origin(request.url)
        if requested != allowed:
            blocked.add(requested)

    ctx.on('request', observe)
    ctx.route('**/*', http)
    ctx.route_web_socket('**/*', websocket)


def authenticate(ctx, cfg):
    page = ctx.new_page()
    try:
        page.goto(cfg['base'] + '/users/sign_in', wait_until='domcontentloaded')
        page.locator('[name="user[login]"]').fill(cfg['username'])
        page.locator('[name="user[password]"]').fill(cfg['password'])
        page.get_by_test_id('sign-in-button').click()
        page.wait_for_url(lambda url: urlsplit(url).path != '/users/sign_in')
        # This API request uses only the browser cookie jar, never the seeding token.
        response = ctx.request.get(cfg['base'] + '/api/v4/user', max_redirects=0)
        if response.status != 200 or response.json().get('username') != cfg['username']:
            raise RuntimeError(f'Browser session did not authenticate the fixture account (HTTP {response.status})')
    finally:
        page.close()


def record_image(page, out, row):
    image = Image.open(BytesIO(page.screenshot(animations='disabled', caret='hide'))).convert('RGB')
    filename = row['viewport'] + '-' + row['page'] + '.webp'
    image.save(out / filename, lossless=True, method=3)
    row.update(image=filename, rgb_sha256=sha256(image.tobytes()).hexdigest())


def capture_page(ctx, base, route, out, size, controls_only, trace=None):
    name, path, required, selector = route
    page = ctx.new_page()
    page.set_default_timeout(12000)
    row = {'page': name, 'viewport': size, 'entry': path}
    if trace:
        page.on('request', trace.observe)
        page.on('response', trace.receive)
    try:
        try:
            response = page.goto(base + path, wait_until='domcontentloaded', timeout=45000)
        except Error as exc:
            # For example, Chromium abandons an empty 404 without committing a DOM.
            if 'ERR_HTTP_RESPONSE_CODE_FAILURE' not in str(exc):
                raise
            probe = ctx.request.get(base + path, fail_on_status_code=False, max_redirects=0)
            row.update(status=probe.status, destination=relative(probe.url), result='no-browser-document')
            if trace:
                row['contract'] = trace.report(page, None)
            return row
        row['status'] = response.status
        if response.status < 400:
            try:
                page.locator(selector).first.wait_for(state='visible')
                if required:
                    page.wait_for_function('''({selector, words}) => {
                        const target = document.querySelector(selector);
                        return target && words.every(word => target.innerText.includes(word));
                    }''', arg={'selector': selector, 'words': required})
            except TimeoutError:
                pass  # Record which individual controls/content markers were missing below.
        try:
            page.wait_for_load_state('networkidle', timeout=5000)
        except TimeoutError:
            pass  # Authenticated CE can keep fetching updates while the document is ready.
        # Report any loaders that remain visible after the wait.
        with suppress(TimeoutError):
            page.wait_for_function('() => (' + VISIBLE_LOADERS + ')() === 0', timeout=20000)
        loaders = page.evaluate(VISIBLE_LOADERS)
        page.evaluate('document.fonts.ready')
        rendered = page.evaluate(r'''(selector) => ({
            title: document.title,
            page_id: document.body.dataset.page || null,
            page_scripts: [...new Set(Array.from(document.scripts, s => s.src).filter(Boolean)
                .map(src => new URL(src).pathname.split('/').pop().match(/^(pages(?:\.[\w-]+)+)\.[0-9a-f]{8,}\.chunk\.js$/)?.[1])
                .filter(Boolean))].sort(),
            headings: Array.from(document.querySelectorAll('h1, h2')).filter(h => h.checkVisibility()).slice(0, 10).map(h => h.innerText),
            stock_shell: {
                sidebar: Boolean(document.querySelector('[data-testid="super-sidebar"]')),
                topbar: Boolean(document.querySelector('[data-testid="user-menu-toggle"]')),
                breadcrumbs: Boolean(document.querySelector('[data-testid="breadcrumb-links"] a')),
            },
            width: innerWidth, height: innerHeight, scroll_width: document.documentElement.scrollWidth,
            text: document.querySelector(selector)?.innerText || ''
        })''', selector)
        body = rendered.pop('text')
        has_target = page.locator(selector).first.is_visible()
        missing = [word for word in required if word not in body]
        destination = relative(page.url)
        row.update(rendered, destination=destination, missing=missing, target_visible=has_target, visible_loaders=loaders)
        if response.status >= 400:
            result = 'http-error'
        elif name != 'sign-in' and urlsplit(page.url).path == '/users/sign_in':
            result = 'login-redirect'
        elif loaders:
            result = 'incomplete-render'
        elif missing or not has_target:
            result = 'content-mismatch'
        else:
            result = 'observed'
        row['result'] = result
        if trace:
            row['contract'] = trace.report(page, response)
        if controls_only:
            row['controls'] = extract(page)
            return row
        record_image(page, out, row)
    finally:
        page.close()
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--side', choices=['ce', 'forge'], required=True)
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--fixture', required=True, type=Path)
    parser.add_argument('--revision', required=True, help='Running CE tag or GitCrab source revision, supplied by operator')
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--suite', choices=['core', 'project-tools', 'standalone', 'stock-repository', 'frontend-contracts', 'account-settings'], default='core')
    parser.add_argument('--pages', nargs='+', help='Subset of named pages')
    parser.add_argument('--controls-only', action='store_true', help='Save actionable accessibility nodes in place of screenshots')
    parser.add_argument('--local-origin-only', action='store_true', help='Block requests to other origins and fail if the browser attempted one')
    parser.add_argument('--require-pass', action='store_true', help='Fail if any page does not finish rendering its expected content')
    parser.add_argument('--stock-project', action='store_true', help='Require the original CE project overview entrypoint and visible fixture content')
    parser.add_argument('--stock-shell', action='store_true', help='Require mounted native project navigation with successful asset and GraphQL responses')
    parser.add_argument('--locale', default='en-US', help='Chromium locale and Accept-Language')
    args = parser.parse_args()
    cfg = json.loads(args.config.read_text())
    cfg['base'] = cfg['base'].rstrip('/')
    if args.local_origin_only:
        cfg['no_redirects'] = True
    fixture = json.loads(args.fixture.read_text())[args.side]
    trace_fixture = None
    auto_devops = False
    if 'empty_profile' in fixture:
        if empty_profile(cfg) != fixture:
            raise RuntimeError('unexpected empty dashboard account')
    else:
        scope = '/projects/' + fixture['path'].replace('/', '%2F')
        trace = args.suite == 'frontend-contracts' or args.stock_project or args.stock_shell
        if trace or args.suite == 'project-tools':
            project = api(cfg, scope)
            auto_devops = project.get('auto_devops_enabled', False)
        if trace:
            trace_fixture = fixture['path'], cfg['username'], project['id']
        for branch, key in [('main', 'head'), ('docs-update', 'source')]:
            if api(cfg, scope + '/repository/branches/' + branch)['commit']['id'] != fixture[key]:
                raise RuntimeError('unexpected fixture commit on ' + branch)
    account = api(cfg, '/user')
    if 'empty_profile' in fixture and args.suite != 'core':
        parser.error('project tools need a seeded project')
    available = routes(fixture, args.suite, 'GitLab' if args.side == 'ce' else 'GitCrab', auto_devops)
    selected = [item for item in available if not args.pages or item[0] in args.pages]
    if args.pages and set(args.pages) != {item[0] for item in selected}:
        parser.error('unknown page name')
    if args.stock_project and 'project' not in {item[0] for item in selected}:
        parser.error('--stock-project requires the project page')
    args.output.mkdir(parents=True, exist_ok=True)
    report = {'side': args.side, 'revision': args.revision, 'fixture': fixture, 'captured_at': datetime.now(timezone.utc).isoformat(),
              'account': {key: account[key] for key in ('username', 'name')},
              'settings': {'locale': args.locale, 'time_zone': 'UTC', 'color_scheme': 'light', 'device_scale_factor': 1,
                           'viewports': SIZES, 'mobile_emulation': True, 'reduced_motion': True, 'masked_regions': []}, 'results': []}
    blocked = set()
    with sync_playwright() as driver:
        browser = launch(driver, cfg['base'], args.local_origin_only)
        report['chromium'] = browser.version
        for size in SIZES:
            ctx = context(browser, size, args.local_origin_only or trace_fixture is not None, args.locale)
            if args.side == 'forge' and args.locale.startswith('ru'):
                ctx.add_cookies([{'name':'preferred_language', 'value':'ru', 'url':cfg['base']}])
            if args.local_origin_only:
                restrict_network(ctx, cfg['base'], blocked)
            elif trace_fixture:
                # Routing disables Chromium's shared HTTP cache for each trace.
                ctx.route('**/*', lambda route: route.continue_())
            if any(route[0] == 'sign-in' for route in selected):
                trace = Trace(cfg['base'], trace_fixture) if trace_fixture else None
                report['results'].append(capture_page(ctx, cfg['base'], available[0], args.output, size, args.controls_only, trace))
            authenticated = [route for route in selected if route[0] != 'sign-in']
            if authenticated:
                authenticate(ctx, cfg)
            for route in authenticated:
                trace = Trace(cfg['base'], trace_fixture) if trace_fixture else None
                row = capture_page(ctx, cfg['base'], route, args.output, size, args.controls_only, trace)
                if args.stock_project and row['page'] == 'project' and row['result'] == 'observed':
                    scripts = row['page_scripts']
                    assets = row['contract']['assets']
                    if row['page_id'] != 'projects:show' or 'pages.projects.show' not in scripts or any(
                        code >= 400 or path.startswith('/assets/gitlab-ui/') for path, code, _, _ in assets
                    ):
                        row['result'] = 'stock-project-mismatch'
                if args.suite == 'stock-repository' and row['result'] == 'observed':
                    page_id, script = STOCK_REPOSITORY_ENTRIES[row['page']]
                    if row['page_id'] != page_id or script not in row['page_scripts']:
                        row['result'] = 'stock-entry-mismatch'
                stock_entries = STOCK_ACCOUNT_ENTRIES if args.suite == 'account-settings' else STOCK_PAGE_ENTRIES
                if args.stock_shell and row['page'] in stock_entries and row['result'] == 'observed':
                    page_id, script = stock_entries[row['page']]
                    contract = row['contract']
                    if (row['page_id'] != page_id or (script is not None and script not in row['page_scripts'])
                            or not all(row['stock_shell'].values()) or contract['graphql_errors']
                            or any(code >= 400 for _, code, _, _ in contract['assets'])):
                        row['result'] = 'stock-shell-mismatch'
                report['results'].append(row)
                print(size, row['page'], row['result'], flush=True)
            ctx.close()
        browser.close()
    if args.local_origin_only:
        report['blocked_origins'] = sorted(blocked)
    manifest = 'controls.json' if args.controls_only else 'capture.json'
    (args.output / manifest).write_text(json.dumps(report, indent=2, ensure_ascii=False) + '\n')
    project_mismatch = args.stock_project and any(
        row['page'] == 'project' and row['result'] != 'observed' for row in report['results']
    )
    shell_mismatch = any(row['result'] == 'stock-shell-mismatch' for row in report['results'])
    if blocked or project_mismatch or shell_mismatch:
        raise SystemExit('Frontend requirement failed: see ' + str(args.output / manifest))
    if (args.require_pass or args.suite == 'stock-repository') and any(
        row['result'] != 'observed' for row in report['results']
    ):
        raise SystemExit('Expected content did not render: see ' + str(args.output / manifest))


if __name__ == '__main__':
    main()
