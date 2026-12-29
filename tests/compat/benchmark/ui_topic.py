"""Anonymous project topic. Browser dependencies are supplied by the isolated visual lab."""

import subprocess
from urllib.parse import urlencode

import ce_sources as ce
import ledger

STATE = "explore/project topic"
DATASET = "topic-directory-v1"
OWNER = "topicowner"
TOPIC = "guide/rust+web"
PATH = "/explore/projects/topics/guide%252Frust%252Bweb"
PUBLIC = tuple(f"topic-{i:02}" for i in range(1, 22))
HIDDEN, OTHER = "topic-21-private", "topic-21-other"
CASES = dict(first="", next="", short="to", empty="absent", filtered="topic-21")
LABELS = {
    "en-US": (
        "Filter by name",
        "Projects with this topic",
        "Enter at least three characters to search",
    ),
    "ru-RU": (
        "Фильтр по имени",
        "Проекты с этой темой",
        "Введите не менее трёх символов для поиска",
    ),
}
CHECKS = (
    "route",
    "keyboard",
    "localized",
    "content",
    "destinations",
    "feedback",
    "readback",
    "client_settings",
    "private_absent",
    "input_value",
    "pagination",
    "browser_locale",
    "uncovered",
)


def sources(repo, route):
    ledger.require(
        route["role"] == "anonymous"
        and route["action"] == "explore/projects/topic"
        and route["entry"] == "-"
        and route["path"] == "/explore/projects/topics/:topic_name",
        "wrong topic route",
    )
    hashes = {}
    for path, phrase in (
        ("app/views/explore/projects/topic.html.haml", LABELS["en-US"][1]),
        ("app/views/explore/projects/_projects.html.haml", LABELS["en-US"][2]),
        ("app/views/shared/projects/_search_form.html.haml", LABELS["en-US"][0]),
        ("locale/ru/gitlab.po", 'msgid "Filter by name"'),
    ):
        raw = subprocess.check_output([*ce.git(repo), "show", ce.PIN + ":" + path])
        ledger.require(phrase.encode() in raw, "missing topic source anchor")
        hashes[path] = ledger.digest(raw)
    translations = raw.decode().splitlines()
    russian = []
    for label in LABELS["en-US"]:
        line = translations[translations.index(f'msgid "{label}"') + 1]
        ledger.require(
            line.startswith('msgstr "') and line.endswith('"'), "unknown topic translation"
        )
        russian.append(line[8:-1])
    return dict(sha256=hashes, ru=russian)


def seed(create):
    ids = {}
    for name in (*PUBLIC, HIDDEN, OTHER):
        visibility = "private" if name == HIDDEN else "public"
        topics = ["unrelated"] if name == OTHER else [TOPIC]
        row = create(
            dict(
                name=name,
                path=name,
                visibility=visibility,
                topics=topics,
                initialize_with_readme=False,
                auto_devops_enabled=False,
            )
        )
        pid = row.get("id")
        ledger.require(
            type(pid) is int
            and pid > 0
            and pid not in ids.values()
            and row.get("path_with_namespace") == OWNER + "/" + name
            and row.get("visibility") == visibility
            and row.get("topics") == topics,
            "unexpected topic fixture",
        )
        ids[name] = pid
    return ids


def names(case, *, api=False):
    if case == "short" and not api:
        return []
    matches = [name for name in reversed(PUBLIC) if CASES[case] in name]
    return matches[20:] if case == "next" else matches[:20]


def path(case):
    if case == "first":
        return PATH
    return PATH + ("?name=&page=2" if case == "next" else "?name=" + CASES[case])


def readback(rows, ids, case):
    expected = names(case, api=True)
    return (
        isinstance(rows, list)
        and len(rows) == len(expected)
        and all(
            isinstance(row, dict)
            and type(row.get("id")) is int
            and row["id"] == ids[name]
            and row.get("path_with_namespace") == OWNER + "/" + name
            and row.get("name") == name
            and row.get("visibility") == "public"
            and row.get("topics") == [TOPIC]
            for row, name in zip(rows, expected, strict=True)
        )
    )


def change_links(html):
    old, new = (f'href="/{OWNER}/{name}"'.encode() for name in ("topic-21", "topic-20"))
    ledger.require(old in html and new not in html, "unavailable topic control")
    return html.replace(old, new)


def copy_differences(case, observed, reference):
    return [
        key
        for key, actual, expected in zip(
            ("filter", "heading", "prompt"), observed, reference, strict=True
        )
        if (key != "prompt" or case == "short") and actual != expected
    ]


def evaluate(data, clients, plan):
    failed = False
    for group, variants, views in (
        ("observations", CASES, ("opened", "refreshed")),
        ("controls", ("filtered",), ("changed",)),
    ):
        required = {(c["viewport"], c["locale"], case): c for c in clients for case in variants}
        for row in data[group]:
            key = row["viewport"], row["locale"], row["variant"]
            ledger.require(
                key in required and row["role"] == "anonymous" and row["id"] == STATE,
                "wrong topic client",
            )
            client = required.pop(key)
            row.update(
                kind="web_state",
                leg="A",
                side="candidate",
                plan_sha256=plan,
                page_entry=None,
                state="diagnostic",
                baseline="missing",
                masks=[],
                client="chromium",
                dataset=DATASET,
                issues=[],
            )
            expected = dict(
                status=200,
                api_status=200,
                actor_status=401,
                private_status=404,
                failed=0,
                errors=0,
                blocked=0,
                visible_loaders=0,
                width=client["width"],
                height=client["height"],
                scroll_width=client["width"],
                page_id="explore:projects:topic",
            ) | dict.fromkeys(CHECKS, True)
            for view in views:
                snapshot = row[view]
                filename = (
                    "-".join((row["viewport"], row["locale"], "topic", row["variant"], view))
                    + ".webp"
                )
                ledger.require(snapshot.get("image") == filename, "wrong topic image")
                ledger.hexadecimal(snapshot.get("rgb_sha256"))
                row["issues"] += [
                    view + ":" + k
                    for k, v in expected.items()
                    if ledger.encode(snapshot.get(k)) != ledger.encode(v)
                ]
            failed |= row["issues"] != (["changed:destinations"] if group == "controls" else [])
        ledger.require(not required, "missing topic clients")
    return failed


def inspect(page, response, base, ids, client, case, counts, blocked, capture, source):
    locale = client["locale"]
    search, heading, prompt = LABELS[locale]
    field = page.locator("#project-filter-form-field")
    field.wait_for(state="visible")
    field.focus()
    page.evaluate("document.fonts.ready")
    result = page.evaluate("""() => {
        const input = document.getElementById('project-filter-form-field');
        const b = input.getBoundingClientRect();
        const projects = [...document.querySelectorAll('[data-testid="projects-list"] .project-row')];
        return {
            page_id: document.body.dataset.page || null,
            width: innerWidth, height: innerHeight, scroll_width: document.documentElement.scrollWidth,
            keyboard: document.activeElement === input,
            uncovered: b.left >= 0 && b.right <= innerWidth && b.top >= 0 && b.bottom <= innerHeight &&
                document.elementFromPoint((b.left+b.right)/2, (b.top+b.bottom)/2) === input,
            language: navigator.language,
            client_settings: devicePixelRatio === 1 && matchMedia('(prefers-reduced-motion: reduce)').matches &&
                matchMedia('(prefers-color-scheme: light)').matches && Intl.DateTimeFormat().resolvedOptions().timeZone === "UTC",
            projects: projects.map(row => {
                const name = row.querySelector('.project-name');
                return [name?.checkVisibility() && name.innerText.trim(), name?.closest('a')?.getAttribute('href')];
            }),
            pager: [...document.querySelectorAll('[data-testid="projects-list"] nav a')].map(a=>a.getAttribute('href'))
        }
    }""")
    expected = names(case)
    items = result.pop("projects")
    links = ["/" + OWNER + "/" + name for name in expected]
    pages = {"first": [path("next")], "next": [PATH + "?name=&page=1"]}
    message = page.locator("main .nothing-here-block")
    if case == "short":
        feedback = message.is_visible() and message.inner_text().strip() == prompt
    elif case == "empty":
        feedback = message.is_visible() and bool(message.inner_text().strip())
    else:
        feedback = message.count() == 0
    query = urlencode(
        dict(
            topic=TOPIC,
            search=CASES[case],
            page=2 if case == "next" else 1,
            per_page=20,
            order_by="id",
            sort="desc",
        )
    )
    get = page.context.request.get
    api = get(base + "/api/v4/projects?" + query, max_redirects=0)
    actor = get(base + "/api/v4/user", max_redirects=0)
    private = get(base + f"/api/v4/projects/{ids[HIDDEN]}", max_redirects=0)
    result.update(
        counts,
        status=response.status,
        api_status=api.status,
        actor_status=actor.status,
        private_status=private.status,
        blocked=len(blocked),
        visible_loaders=page.evaluate(capture.VISIBLE_LOADERS),
        route=page.url == base + path(case),
        browser_locale=result.pop("language") == locale,
        localized=page.get_by_role("searchbox", name=search, exact=True).is_visible()
        and page.get_by_role("heading", name=heading, exact=True).is_visible(),
        input_value=field.input_value() == CASES[case],
        content=TOPIC in page.get_by_test_id("page-heading").inner_text()
        and [item[0] for item in items] == expected,
        destinations=[item[1] for item in items] == links,
        pagination=result.pop("pager") == pages.get(case, []),
        feedback=feedback,
        private_absent=HIDDEN not in page.content(),
        readback=api.status == 200 and readback(api.json(), ids, case),
        projects_seen=len(items),
    )
    if locale == "ru-RU":
        title = page.locator("main .top-area:has(#project-filter-form) + div h2")
        observed = (
            field.get_attribute("aria-label"),
            title.inner_text().strip() if title.is_visible() else None,
            message.inner_text().strip() if case == "short" and message.is_visible() else None,
        )
        result["ce_copy_differences"] = copy_differences(case, observed, source["ru"])
    return result


def probe(ctx, base, ids, client, blocked, capture, out, source):
    size, locale = client["viewport"], client["locale"]
    ctx.add_cookies([dict(name="preferred_language", value=locale[:2], url=base)])
    page = ctx.new_page()
    page.set_default_timeout(12000)
    counts = dict(failed=0, errors=0)

    def count_failure(_):
        counts["failed"] += 1

    def count_error(_):
        counts["errors"] += 1

    page.on("response", lambda r: count_failure(r) if r.status >= 400 else None)
    page.on("requestfailed", count_failure)
    page.on("pageerror", count_error)
    page.on("console", lambda msg: count_error(msg) if msg.type == "error" else None)
    common = dict(id=STATE, role="anonymous", viewport=size, locale=locale)
    rows = []

    def observe(case, view, response):
        result = inspect(page, response, base, ids, client, case, counts, blocked, capture, source)
        picture = dict(page="-".join((locale, "topic", case, view)), viewport=size)
        capture.record_image(page, out, picture)
        result.update(image=picture["image"], rgb_sha256=picture["rgb_sha256"])
        return result

    for case, query in CASES.items():
        counts.update(failed=0, errors=0)
        if case == "first":
            response = page.goto(base + PATH, wait_until="load", timeout=45000)
        else:
            if case == "next":
                control = page.get_by_test_id("projects-list").locator("nav a")
            else:
                control = page.locator("#project-filter-form-field")
                control.focus()
                page.keyboard.press("Control+a")
                page.keyboard.type(query)
            control.focus()
            ledger.require(
                control.evaluate("el => el === document.activeElement"), "lost topic focus"
            )
            with page.expect_navigation(wait_until="load") as navigation:
                page.keyboard.press("Enter")
            response = navigation.value
        opened = observe(case, "opened", response)
        refreshed = observe(case, "refreshed", page.reload(wait_until="load"))
        rows.append(dict(common, variant=case, opened=opened, refreshed=refreshed))

    changed = []

    def alter(route):
        reply = route.fetch(max_redirects=0)
        ledger.require(reply.status == 200, "unexpected control status")
        body = change_links(reply.body())
        headers = {
            k: v
            for k, v in reply.headers.items()
            if k not in ("content-length", "content-encoding", "transfer-encoding")
        }
        route.fulfill(status=200, headers=headers, body=body)
        changed.append(True)

    counts.update(failed=0, errors=0)
    page.route(lambda url: url == base + path("filtered"), alter, times=1)
    response = page.reload(wait_until="load")
    ledger.require(changed == [True], "unchanged topic control")
    control = observe("filtered", "changed", response)
    page.close()
    return rows, dict(common, variant="filtered", changed=control)
