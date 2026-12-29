"""One loopback-only Chromium checkpoint. Credentials are confined to stdin."""

import re
from pathlib import Path
import sys
import journey_browser_probe as web
import journey_keyboard as nav
import ledger

ui = web.ui


class NavigationError(Exception):
    """Fixed labels only. Never return HTML, raw URLs, credentials or tracebacks."""


def progress(label):
    # The observer creates this private directory for one lab only.
    ledger.token(label)
    with Path("navigation.log").open("a", encoding="ascii") as output:
        print(label, file=output)


def focus_state(link):
    return link.evaluate("""a=>{
      const r=a.getBoundingClientRect();
      const x=r.left+r.width/2,y=r.top+r.height/2;
      return {focused:document.activeElement===a,
        in_view:r.width>0 && r.height>0 && x>0 && x<innerWidth && y>0 && y<innerHeight &&
          a.contains(document.elementFromPoint(x,y))};
    }""")


def navigate(page, link, row, cfg):
    if link.count() != 1 or not link.is_visible():
        raise NavigationError("missing_reference")
    href = link.evaluate("a=>a.href")
    if not web.q.reference([href], cfg["base"], cfg["path"]["issue"]):
        raise NavigationError("wrong_reference")
    for tabs in range(1, nav.TAB_LIMIT + 1):
        page.keyboard.press("Tab")
        if link.evaluate("a=>a===document.activeElement"):
            break
    else:
        raise NavigationError("unreachable_by_tab")
    row.update(focus_state(link), tabs=tabs)
    if not row["focused"]:
        raise NavigationError("lost_focus")
    # Capture the actual final document instead of requesting the expected URL.
    try:
        progress("enter.press")
        with page.expect_response(
            lambda response: (
                response.request.is_navigation_request()
                and response.request.frame == page.main_frame
                and not 300 <= response.status < 400
            ),
            timeout=45000,
        ) as arrived:
            page.keyboard.press("Enter")
        response = arrived.value
        # The response event can precede document commit. Wait for the
        # destination actually reached, then verify it against the target.
        page.wait_for_url(response.url, wait_until="load", timeout=45000)
    except ui.TimeoutError as exc:
        raise NavigationError("missing_document_navigation") from exc
    row["enter"] = True
    return response


def actual(ctx, page, cfg):
    # Derive only an IID from the active URL. Never follow a URL from page content.
    iid = nav.issue_iid(page.url, cfg["base"], cfg["path"]["issue"])
    if iid is None:
        return dict(active_status=None, active_target=False)
    path = cfg["api"]["issue"].rsplit("/", 1)[0] + "/" + str(iid)
    res = ctx.request.get(cfg["base"] + "/api/v4" + path, max_redirects=0)
    if res.status != 200:
        return dict(active_status=res.status, active_target=False)
    item = res.json()
    ledger.require(item["iid"] == iid and item["web_url"] == page.url, "active route mismatch")
    return dict(active_status=res.status, active_target=nav.same_item(item, cfg["issue"]))


def history(ctx, page, cfg, link, start, errors):
    progress("back.index")
    before = page.evaluate("navigation.currentEntry.index")
    progress("back.navigate")
    target = cfg["base"] + cfg["path"]["mr"]
    documents = []

    def track(response):
        if response.request.is_navigation_request() and response.url == target:
            documents.append(response.status)

    page.on("response", track)
    try:
        # A previous document can be restored without any HTTP request. Observe
        # the URL and the visible MR instead of treating go_back(None) as ready.
        page.evaluate("window.history.back()")
        progress("back.wait")
        page.wait_for_url(target, wait_until="load", timeout=45000)
        page.get_by_test_id("description-content").first.wait_for()
    except ui.TimeoutError as exc:
        raise NavigationError("mr_not_restored") from exc
    finally:
        page.remove_listener("response", track)
    progress("back.read")
    info = page.evaluate(
        """([mr,issue])=>({
          index:navigation.currentEntry.index,
          entries:navigation.entries().map(e=>e.url===mr?'mr':e.url===issue?'issue':'other'),
          asset:document.body.dataset.page,
          scripts:document.scripts.length,
          anchors:[...document.querySelectorAll('main a[href]')].map(a=>[a.href,a.textContent])
       })""",
        [target, cfg["base"] + cfg["path"]["issue"]],
    )
    progress("back.api")
    status, identity = web.api(ctx, cfg, "mr", True)
    progress("back.dom")
    content = page.locator("main").inner_text() if page.locator("main").count() else ""
    visible = link.count() == 1 and link.is_visible()
    title = web.q.title_link(info["anchors"], target, cfg["title"])
    return dict(
        status=documents[-1] if documents else None,
        api=status,
        authorized=True,
        route=page.url == target,
        history_advanced=before > start,
        history_restored=info["index"] == start,
        history=[start, before, info["index"]],
        entries=info["entries"],
        body_focused=page.evaluate("document.activeElement===document.body"),
        errors=len(errors),
        asset=info["asset"] == cfg["pages"]["mr"] and info["scripts"] > 0,
        content=cfg["title"] in content and cfg["username"] in content and "Merged" in content,
        dom_reference=visible
        and web.q.reference([link.evaluate("a=>a.href")], cfg["base"], cfg["path"]["issue"]),
        identity=identity and title,
        rest_identity=identity,
        title_link=title,
        **(focus_state(link) if visible else dict(focused=False, in_view=False)),
    )


def inspect(ctx, cfg, actor, size, rows):
    base = cfg["base"]
    progress(cfg["step"] + "." + actor + "." + size)
    ui.capture.authenticate(ctx, dict(base=base, **cfg["credentials"][actor]))
    user = ctx.request.get(base + "/api/v4/user", max_redirects=0)
    ledger.require(user.status == 200 and user.json()["id"] == cfg["actors"][actor], "wrong actor")
    page = ctx.new_page()
    page.set_default_timeout(12000)
    errors = []
    page.on("pageerror", lambda _error: errors.append(1))

    def observe(response, action):
        progress(action + ".read")
        key = "mr" if action == "mr" else "issue"
        if response is None:
            raise NavigationError("missing_document_response")
        row = web.snapshot(page, response, cfg, key, True, web.api(ctx, cfg, key, True), errors)
        row.update(selector=f"{cfg['step']}.{actor}.{action}", role=actor, viewport=size)
        if key == "issue":
            row.update(actual(ctx, page, cfg))
        errors.clear()
        return row

    try:
        progress("mr.navigate")
        response = page.goto(base + cfg["path"]["mr"], wait_until="load", timeout=45000)
        first = observe(response, "mr")
        link = page.get_by_test_id("description-content").get_by_role(
            "link", name=cfg["ref"], exact=True
        )
        start = page.evaluate("navigation.currentEntry.index")
        progress("mr.keyboard")
        response = navigate(page, link, first, cfg)
        rows.extend([first, observe(response, "enter")])
        progress("issue.reload")
        rows.append(observe(page.reload(wait_until="load", timeout=45000), "reload"))
        back = history(ctx, page, cfg, link, start, errors)
        back.update(selector=f"{cfg['step']}.{actor}.back", role=actor, viewport=size)
        errors.clear()
        rows.append(back)
        progress("back.complete")
        if cfg["step"] == "reloaded" and actor == "developer":
            # A separate, genuine work item returns HTTP 200 on both channels.
            wrong = observe(
                page.goto(base + cfg["decoy"], wait_until="load", timeout=45000), "enter"
            )
            ledger.require("Other work item" in page.locator("main").inner_text(), "wrong decoy")
            return wrong
        return None
    except ui.Error as exc:
        reason = (
            "changed_document"
            if "Execution context was destroyed" in str(exc)
            else type(exc).__name__
        )
        progress("playwright." + reason)
        raise
    finally:
        # The owner closes the entire context, including pending asset routes.
        progress("page.complete")


def run(cfg):
    origin = cfg["base"]
    ledger.require(re.fullmatch(r"http://127\.0\.0\.1:[1-9]\d{0,4}", origin), "nonlocal origin")
    rows = []
    blocked = set()
    control = None
    progress("launch")
    with ui.sync_playwright() as pw:
        browser = ui.capture.launch(pw, origin, True)
        version = browser.version
        try:
            for actor, size in nav.PLAN[cfg["step"]]:
                ctx = ui.capture.context(browser, size, True, "en-US")
                ui.capture.restrict_network(ctx, origin, blocked)
                try:
                    wrong = inspect(ctx, cfg, actor, size, rows)
                    if wrong:
                        control = wrong
                except NavigationError as exc:
                    return dict(failure=str(exc), role=actor, viewport=size, steps=rows)
                finally:
                    progress("context.close")
                    ctx.close()
                    progress("context.closed")
        finally:
            progress("browser.close")
            browser.close()
    progress("finish")
    ledger.require(not blocked, "unexpected origin")
    return dict(chromium=version, steps=rows, control=control)


if __name__ == "__main__":
    sys.stdout.buffer.write(ledger.encode(run(ledger.decode(sys.stdin.buffer.read()))))
