"""Private Chromium child. Read a single synthetic checkpoint over stdin."""

import base64
import re
import sys

import journey_browser as q
import ledger
import ui_browser as ui


def api(ctx, cfg, case, authorized):
    path = cfg["api"][case]
    res = ctx.request.get(cfg["base"] + "/api/v4" + path, max_redirects=0)
    if not authorized or res.status != 200:
        return res.status, False
    body = res.json()
    if case == "file":
        content = base64.b64decode(body["content"], validate=True)
        return res.status, ledger.digest(content) == cfg["digest"] and body["commit_id"] == cfg[
            "merged"
        ]
    return res.status, (
        all(body.get(k) == v for k, v in cfg[case].items())
        and body.get("author", {}).get("id") == cfg["author"]
        and body["web_url"] == cfg["base"] + cfg["path"][case]
    )


def snapshot(page, response, cfg, case, allowed, rest, errors):
    base = cfg["base"]
    path = cfg["path"][case]
    title = cfg["title"]
    api_status, identity = rest
    row = dict(
        status=response.status, api=api_status, authorized=allowed, route=page.url == base + path
    )
    if allowed and response.status == 200:
        try:
            if case == "mr":
                page.get_by_test_id("description-content").first.wait_for()
            elif case == "issue":
                page.get_by_test_id("work-item-title").first.wait_for()
            else:
                page.wait_for_function(
                    "s=>document.querySelector('main')?.innerText.includes(s)", arg=cfg["line"]
                )
        except ui.TimeoutError:
            row["loader_timeout"] = True
    main = page.locator("main")
    text = main.inner_text() if main.count() else page.locator("body").inner_text()
    row["errors"] = len(errors)
    if not allowed:
        row["private_content"] = title in text or cfg["line"] in text
        return row
    state, scripts = page.evaluate(
        "()=>[document.body.dataset.page||null,[...document.scripts].filter(x=>x.src).length]"
    )
    row.update(
        asset=state == cfg["pages"][case] and scripts > 0,
        content=False,
        identity=False,
        scripts=scripts,
    )
    if row["status"] != 200 or not main.count():
        return row
    if case == "file":
        links = main.locator("a[href]").evaluate_all("aa=>aa.map(a=>a.href)")
        row["content"] = cfg["line"] in text and "Getting started" in text
        row["identity"] = identity and base + cfg["commit_path"] in links
        return row
    links = main.locator("a[href]").evaluate_all("aa=>aa.map(a=>[a.href,a.textContent])")
    row["content"] = title in text and cfg["username"] in text
    row["rest_identity"] = identity
    row["title_link"] = q.title_link(links, base + path, title)
    row["identity"] = identity and row["title_link"]
    if case == "mr":
        ref = cfg["ref"]
        description = page.get_by_test_id("description-content").first
        hrefs = description.locator("a[href]").evaluate_all(
            "(aa,ref)=>aa.filter(a=>a.innerText.trim()===ref).map(a=>a.href)", ref
        )
        present, source = q.description(response.body().decode(), ref, base)
        row["content"] &= (
            present
            and description.count() > 0
            and "Related to " + ref in description.inner_text()
            and "Merged" in text
        )
        row.update(
            ssr_reference=q.reference(source, base, cfg["path"]["issue"]),
            dom_reference=q.reference(hrefs, base, cfg["path"]["issue"]),
            ssr_links=len(source),
            dom_links=len(hrefs),
        )
    return row


def inspect(ctx, cfg, actor, size, rows):
    base = cfg["base"]
    role = cfg["credentials"][actor]
    ui.capture.authenticate(ctx, dict(base=base, **role))
    user = ctx.request.get(base + "/api/v4/user", max_redirects=0)
    ledger.require(user.status == 200 and user.json()["id"] == cfg["actors"][actor], "wrong actor")
    step = cfg["step"]
    allowed = not (step.startswith("after_") and actor == "developer")
    page = ctx.new_page()
    page.set_default_timeout(12000)
    errors = []
    page.on("pageerror", lambda _error: errors.append(1))
    try:
        for case in q.STATES:
            for view in q.views(step, actor, case):
                errors.clear()
                response = (
                    page.goto(base + cfg["path"][case], wait_until="load", timeout=45000)
                    if view == "open"
                    else page.reload(wait_until="load", timeout=45000)
                )
                rest = api(ctx, cfg, case, allowed)
                row = snapshot(page, response, cfg, case, allowed, rest, errors)
                row.update(
                    selector=f"{step}.{actor}.{case}.{view}",
                    role=actor,
                    viewport=size,
                    state=q.STATES[case],
                    differences=q.differences(row),
                )
                rows.append(row)
        if step == "reloaded":
            # The unrelated work item is also a real HTTP 200. It must not satisfy the target.
            response = page.goto(base + cfg["decoy"], wait_until="load", timeout=45000)
            page.get_by_test_id("work-item-title").first.wait_for()
            row = snapshot(page, response, cfg, "issue", True, api(ctx, cfg, "issue", True), [])
            ledger.require(
                row["status"] == row["api"] == 200
                and "Other work item" in page.locator("main").inner_text()
                and {"identity", "route"} <= set(q.differences(row)),
                "wrong work item went undetected",
            )
            return dict(status=200, api=200, detected=q.differences(row))
        return None
    finally:
        page.close()


def run(cfg):
    origin = cfg["base"]
    ledger.require(re.fullmatch(r"http://127\.0\.0\.1:[1-9]\d{0,4}", origin), "nonlocal origin")
    rows = []
    blocked = set()
    control = None
    with ui.sync_playwright() as pw:
        browser = ui.capture.launch(pw, origin, True)
        version = browser.version
        try:
            for actor, size in q.SCHEDULE[cfg["step"]]:
                ctx = ui.capture.context(browser, size, True, "en-US")
                ui.capture.restrict_network(ctx, origin, blocked)
                try:
                    control = inspect(ctx, cfg, actor, size, rows)
                finally:
                    ctx.close()
        finally:
            browser.close()
    ledger.require(not blocked, "unexpected origin")
    return dict(chromium=version, steps=rows, control=control)


if __name__ == "__main__":
    sys.stdout.buffer.write(ledger.encode(run(ledger.decode(sys.stdin.buffer.read()))))
