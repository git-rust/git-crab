"""Exercise user-visible links on the same paired, read-only GitLab fixture."""
import argparse
import json
from pathlib import Path
from urllib.parse import quote, urlsplit
from playwright.sync_api import Error, TimeoutError, sync_playwright

from capture import SIZES, authenticate, context, launch, relative, restrict_network
from fixture import ISSUE, MERGE_REQUEST


def project_issue_id(ctx, base, fixture):
    # The CE drawer identifies the issue by its instance ID as well as its IID.
    # Read the ID independently of the browser URL, using this actor's session.
    project = quote(fixture['path'], safe='')
    response = ctx.request.get(f"{base}/api/v4/projects/{project}/issues/{fixture['issue']}", max_redirects=0)
    if response.status != 200:
        return None
    issue = response.json()
    if issue.get('title') != ISSUE or type(issue.get('iid')) is not int or issue['iid'] != fixture['issue']:
        return None
    issue_id = issue.get('id')
    return issue_id if type(issue_id) is int and issue_id > 0 else None


def flow(ctx, base, project, name, path, labels, expected, *, timeout=30000):
    page = ctx.new_page()
    page.set_default_timeout(timeout)
    row = {'flow': name, 'entry': project + path, 'clicks': [], 'result': 'passed'}
    step = 'open-entry'
    try:
        response = page.goto(base + project + path, wait_until='domcontentloaded')
        if response.status >= 400:
            row.update(result='http-error', status=response.status)
            return row
        for label in labels:
            step = 'click ' + label
            link = page.get_by_role('link', name=label, exact=True).first
            link.wait_for(state='visible')
            link.click()
            row['clicks'].append(label)
        step = 'read destination content'
        page.wait_for_function('(text) => document.body?.innerText.includes(text)', arg=expected)
        row['destination'] = relative(page.url)
        # A deep link copied from this view must work in a fresh tab with the same session.
        step = 'reopen copied URL'
        target = ctx.new_page()
        try:
            navigated = target.goto(page.url, wait_until='domcontentloaded')
            if navigated.status >= 400:
                row.update(result='deep-link-http-error', status=navigated.status)
            else:
                target.wait_for_function('(text) => document.body?.innerText.includes(text)', arg=expected, timeout=timeout)
                row['deep_link_destination'] = relative(target.url)
        finally:
            target.close()
    except TimeoutError:
        row.update(result='missing-link-or-content', failed_step=step, destination=relative(page.url))
    except Error as exc:
        if 'ERR_HTTP_RESPONSE_CODE_FAILURE' not in str(exc):
            raise
        probe = ctx.request.get(base + project + path, fail_on_status_code=False, max_redirects=0)
        row.update(result='no-browser-document', status=probe.status)
    finally:
        page.close()
    return row


def stock_navigation(ctx, base, project):
    page = ctx.new_page()
    step = 'open project'
    row = {'flow': 'stock-navigation', 'result': 'passed'}
    try:
        response = page.goto(base + project, wait_until='domcontentloaded')
        if response.status != 200:
            row.update(result='http-error', status=response.status)
            return row
        page.get_by_test_id('user-menu-toggle').wait_for()
        row['entry'] = relative(page.url)
        step = 'open project notification settings'
        page.get_by_test_id('notification-dropdown').get_by_role('combobox').press('Enter')
        mention = page.get_by_role('option').filter(has_text='On mention')
        mention.wait_for()
        step = 'close project notification settings'
        page.keyboard.press('Escape')
        mention.wait_for(state='hidden')
        step = 'open Code menu'
        toggle = page.get_by_test_id('super-sidebar-toggle-button')
        if toggle.is_visible():
            toggle.click()
        menu = page.get_by_test_id('super-sidebar')
        menu.locator('[data-testid="menu-section-button"][aria-label="Code"]').click()
        step = 'open Repository from Code'
        menu.get_by_role('link', name='Repository', exact=True).first.click()
        page.wait_for_url(lambda url: urlsplit(url).path == project + '/-/tree/main')
        page.get_by_role('link', name='README.md', exact=True).first.wait_for()
        row['repository_destination'] = relative(page.url)
        step = 'sign out from original user menu'
        page.get_by_test_id('user-menu-toggle').click()
        page.get_by_test_id('sign-out-link').click()
        page.wait_for_url(lambda url: urlsplit(url).path == '/users/sign_in')
        page.locator('[name="user[password]"]').wait_for()
        row['destination'] = relative(page.url)
        row['session_status'] = ctx.request.get(base + '/api/v4/user', max_redirects=0).status
        if row['session_status'] != 401:
            row.update(result='session-active-after-sign-out', failed_step=step)
    except TimeoutError:
        row.update(result='missing-link-or-content', failed_step=step, destination=relative(page.url))
    finally:
        page.close()
    return row


def run(cfg, fixture, side, local_only=False, stock_shell=False):
    project = '/' + fixture['path']
    checks = [('browse-source', '', ['src', 'main.rs'], 'Hello, world!'),
              ('open-issue', '/-/issues', [ISSUE], 'Add a setup example for local development.'),
              ('open-merge-request', '/-/merge_requests', [MERGE_REQUEST], 'Describe how to configure a local instance.')]
    result = []
    blocked = set()
    with sync_playwright() as driver:
        browser = launch(driver, cfg['base'], local_only)
        version = browser.version
        for size in SIZES:
            ctx = context(browser, size, local_only)
            if local_only:
                restrict_network(ctx, cfg['base'], blocked)
            authenticate(ctx, cfg)
            for name, path, labels, expected in checks:
                item = flow(ctx, cfg['base'], project, name, path, labels, expected)
                if local_only and stock_shell and name == 'open-issue':
                    item['issue_api_id'] = project_issue_id(ctx, cfg['base'], fixture)
                result.append({'viewport': size, **item})
                print(size, name, item['result'], flush=True)
            if stock_shell:
                item = stock_navigation(ctx, cfg['base'], project)
                result.append({'viewport': size, **item})
                print(size, item['flow'], item['result'], flush=True)
            ctx.close()
        browser.close()
    report = {'side': side, 'chromium': version, 'fixture': fixture, 'results': result}
    if local_only:
        report['blocked_origins'] = sorted(blocked, key=str)
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--side', choices=['ce', 'forge'], required=True)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--fixture', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--require-pass', action='store_true')
    parser.add_argument('--local-origin-only', action='store_true')
    parser.add_argument('--stock-shell', action='store_true')
    args = parser.parse_args()
    report = run(json.loads(args.config.read_text()), json.loads(args.fixture.read_text())[args.side],
                 args.side, args.local_origin_only, args.stock_shell)
    args.output.write_text(json.dumps(report, indent=2) + '\n')
    if report.get('blocked_origins'):
        raise SystemExit('Chromium requested another origin: see ' + str(args.output))
    if args.require_pass and any(row['result'] != 'passed' for row in report['results']):
        raise SystemExit(1)
