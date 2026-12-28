"""Private Chromium contexts and controlled navigation for wiki_follow_local."""

from html.parser import HTMLParser
import json
from urllib.parse import quote, urljoin, urlsplit

import ledger
import ui
import ui_browser as browser
import wiki_follow as wiki


class Bootstrap(HTMLParser):
    """Read the actual document response before Vue replaces the mount point."""

    def __init__(self):
        super().__init__()
        self.documents = []

    def handle_starttag(self, tag, attrs):
        node = dict(attrs)
        if node.get("id") == "js-vue-wiki-app":
            self.documents.append(json.loads(node.get("data-page-info", "{}")))


def chain(response):
    redirects = []
    previous = response.request.redirected_from
    while previous:
        hop = previous.response()
        redirects.append((hop.url, hop.status, urljoin(hop.url, hop.headers["location"])))
        previous = previous.redirected_from
    return redirects[::-1]


def inspect(page, response, base, path, errors):
    row = dict(
        status=response.status,
        active=page.url,
        response=response.url,
        redirects=chain(response),
        errors=len(errors),
    )
    if response.status != 200:
        return row
    slug = urlsplit(page.url).path.removeprefix(wiki.PREFIX)
    if slug not in (wiki.HOME, wiki.OLD, wiki.NEW, wiki.OTHER):
        return row
    # Deliberately use the visited page's slug, never the expected destination.
    endpoint = base + "/api/v4" + path + "/" + quote(slug, safe="")
    api = page.context.request.get(endpoint, max_redirects=0)
    parser = Bootstrap()
    parser.feed(response.text())
    info = parser.documents[0] if len(parser.documents) == 1 else {}
    content = page.get_by_test_id("wiki-page-content")
    content.wait_for()
    label = content.get_by_role("link", name=wiki.LINK, exact=True)
    visible = content.inner_text()
    notice = f"The page at {wiki.OLD} has been moved to {wiki.NEW}."
    row.update(
        page=page.locator("body").get_attribute("data-page"),
        size=page.evaluate("() => [innerWidth, innerHeight]"),
        entry=page.evaluate(r"""() => [...document.scripts].some(s =>
          /\/pages\.projects\.wikis\.show\.[0-9a-f]{8,}\.chunk\.js$/.test(s.src))"""),
        visible=visible,
        link=label.evaluate("e => e.href") if label.count() == 1 else None,
        notice=notice in " ".join(page.locator("body").inner_text().split()),
        info=info,
        api_status=api.status,
        api=api.json() if api.status == 200 else {},
        active=page.url,
        errors=len(errors),
    )
    return row


def navigate(page, base, step):
    if step == "reload":
        return page.reload(wait_until="load")
    if step != "follow":
        slug = {"home": wiki.HOME, "legacy": wiki.OLD, "decoy": wiki.OTHER}[step]
        return page.goto(base + wiki.PREFIX + slug, wait_until="load")
    link = page.get_by_test_id("wiki-page-content").get_by_role("link", name=wiki.LINK, exact=True)
    with page.expect_response(
        lambda r: (
            r.request.is_navigation_request()
            and r.request.frame == page.main_frame
            and not 300 <= r.status < 400
        )
    ) as target:
        link.click()
    response = target.value
    page.wait_for_url(response.url, wait_until="load")
    return response


def check(page, base, path, ids, phase, size, step, errors):
    result = dict(selector=f"{phase}.{size}.{step}")
    response = navigate(page, base, step)
    row = inspect(page, response, base, path, errors)
    if step == "legacy":
        endpoint = base + "/api/v4" + path + "/" + quote(wiki.OLD, safe="")
        row["old_api_status"] = page.context.request.get(endpoint, max_redirects=0).status
        result["old_api_status"] = row["old_api_status"]
    failures = wiki.failures(row, base, ids, size, step, phase != "original")
    ident = row.get("api", {}).get("wiki_page_meta_id")
    if step == "decoy":
        valid = wiki.rejected_decoy(row, failures, base, ids)
        result["rejected"] = failures
        failures = [] if valid else ["negative-control"]
    # Leave credentials, account names, HTML, and arbitrary remote values out of the report.
    result.update(
        status=row["status"],
        api_status=row.get("api_status"),
        redirect_statuses=[hop[1] for hop in row["redirects"]],
        page_id=ident if type(ident) is int else None,
        failures=failures,
    )
    return result


def probe(out, reader, path, ids, phase):
    base = reader["base"]
    with browser.sync_playwright() as pw:
        chromium = browser.capture.launch(pw, base, True)
        ledger.require(
            out.setdefault("chromium", chromium.version) == chromium.version, "changed client"
        )
        try:
            for size in ui.SIZES:
                blocked = set()
                ctx = browser.capture.context(chromium, size, True, "en-US")
                browser.capture.restrict_network(ctx, base, blocked)
                try:
                    browser.capture.authenticate(ctx, reader)
                    page = ctx.new_page()
                    page.set_default_timeout(12000)
                    page.set_default_navigation_timeout(35000)
                    errors = []
                    page.on("pageerror", lambda _error, log=errors: log.append(True))
                    for step in wiki.steps(phase):
                        out["stage"] = f"{phase}.{size}.{step}"
                        item = check(page, base, path, ids, phase, size, step, errors)
                        out["steps"].append(item)
                    ledger.require(not blocked, "unexpected external request")
                finally:
                    ctx.close()
        finally:
            chromium.close()
