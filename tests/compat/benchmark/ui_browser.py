"""Private, local-only T04 observations through the project's visual driver."""

import base64
from contextlib import suppress
import hashlib
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

import ui_topic as topic

TESTS = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(TESTS / "visual"), str(TESTS)]

import capture
import fixture
import smoke
from playwright.sync_api import Error, TimeoutError, sync_playwright


def digest(path):
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def create(root, env):
    people = {}
    for role in ("owner", "guest", "reporter"):
        name = "uitest" + role
        token = smoke.run(smoke.BINARY, "create-user", name, env=env).stdout.decode().strip()
        password = secrets.token_urlsafe(32)
        subprocess.run(
            [smoke.BINARY, "set-password", name],
            input=password + "\n",
            env=env,
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
        people[role] = dict(username=name, password=password, token=token, no_redirects=True)
    repo = root / "repo"
    repo.mkdir()
    fixture.prepare(repo)
    fixture.git(repo, "checkout", "main")
    body = "\n\n".join(
        f"## Section {n}\n\n" + "\n\n".join(f"Example {n} paragraph {p}." for p in range(10))
        for n in range(1, 10)
    )
    files = {"README.md": "Interface parity", "README.ru.md": "Интерфейс проекта"}
    for name, title in files.items():
        (repo / name).write_text(f"# {title}\n\n[Jump](#section-5)\n\n{body}\n")
    fixture.git(repo, "add", ".")
    fixture.git(
        repo,
        "-c",
        "user.name=UI",
        "-c",
        "user.email=ui@example.test",
        "commit",
        "-m",
        "Add both guides",
        env={
            "GIT_AUTHOR_DATE": "2026-01-15T12:00:00Z",
            "GIT_COMMITTER_DATE": "2026-01-15T12:00:00Z",
        },
    )
    return people, repo, body, files


def seed(data, base):
    people, repo, body, files = data
    for person in people.values():
        person["base"] = base
    owner = people["owner"]
    meta = fixture.seed(repo, owner)
    project = fixture.api(owner, "/projects")[0]
    scope = "/projects/" + str(project["id"])
    wiki = "# Project handbook\n\nWelcome to the project wiki.\n\n" + body
    fixture.api(owner, scope + "/wikis/home", "PUT", dict(content=wiki))
    for role, level in (("guest", 10), ("reporter", 20)):
        person = fixture.api(people[role], "/user")
        member = fixture.api(
            owner, scope + "/members", "POST", dict(user_id=person["id"], access_level=level)
        )
        if member["access_level"] != level:
            raise ValueError("unexpected fixture role")
    prefix = "/" + meta["path"] + "/-/"
    cases = [
        ("sign-in/form", "anonymous", "form", capture.routes(meta)[0][1], None, None),
        *(
            ("wiki/page", role, "wiki", prefix + "wikis/home", scope + "/wikis/home", wiki)
            for role in ("guest", "owner")
        ),
        *(
            (
                "repository/text",
                "reporter",
                name,
                prefix + "blob/main/" + name,
                scope + "/repository/files/" + name + "?ref=main",
                (repo / name).read_text(),
            )
            for name in files
        ),
    ]
    return people, cases


def readback(ctx, base, path, expected):
    api = ctx.request.get(base + "/api/v4/" + path.lstrip("/"), max_redirects=0)
    if api.status != 200:
        return False
    value = api.json().get("content")
    if "/repository/files/" in path:
        value = base64.b64decode(value).decode()
    return value == expected


def anchor(page, wiki):
    target = page.locator("main h2#user-content-section-5").first
    target.wait_for()
    link = page.get_by_role("link", name="Section 5" if wiki else "Jump", exact=True).first
    if wiki and not link.is_visible():
        button = page.locator('[data-testid="wiki-sidebar-toggle"]:visible').first
        button.focus()
        page.keyboard.press("Enter")
    link.wait_for()
    # Trial actionability check catches overlays without moving keyboard focus.
    link.click(trial=True)
    link.focus()
    focused = link.evaluate("e=>document.activeElement===e")
    page.keyboard.press("Enter")
    return focused


def observe(page, expected):
    if expected is not None:
        target = page.locator("main h2#user-content-section-5").first
        target.wait_for()
    page.evaluate("document.fonts.ready")
    if expected is not None:
        # The Markdown and browser fragment handlers can finish in either order.
        # Keep the actual failure geometry after the deadline instead of a timeout.
        with suppress(TimeoutError):
            page.wait_for_function(
                """() => {
                const e=document.querySelector("main h2#user-content-section-5");
                if (!e || location.hash !== "#section-5") return false;
                const {left,right,top,bottom}=e.getBoundingClientRect();
                return top>=0 && bottom<=innerHeight &&
                  e.contains(document.elementFromPoint((left+right)/2,(top+bottom)/2));
            }""",
                timeout=4000,
            )
    row = page.evaluate(r"""()=>({
        page_id:document.body.dataset.page || null,
        scripts:[...document.scripts].map(x=>x.src).filter(Boolean)
        .map(x=>new URL(x).pathname.split('/').pop().match(/^(pages(?:\.[\w-]+)+)\.[0-9a-f]{8,}\.chunk\.js$/)?.[1]).filter(Boolean),
        width:innerWidth,height:innerHeight,scroll_width:document.documentElement.scrollWidth
    })""")
    row["visible_loaders"] = page.evaluate(capture.VISIBLE_LOADERS)
    if expected is not None:
        row["target_visible"] = target.is_visible()
        row["fragment"] = urlsplit(page.url).fragment == "section-5"
        row["content"] = (
            expected.splitlines()[0][2:] in page.locator("main").inner_text()
            and "Section 5" in target.inner_text()
        )
        row["anchor"] = target.evaluate("""e=>{
            const {left,right,top,bottom}=e.getBoundingClientRect();
            const hit=document.elementFromPoint((left+right)/2,(top+bottom)/2);
            return {top,bottom,uncovered:e.contains(hit)};
        }""")
    else:
        row["target_visible"] = page.locator('[name="user[password]"]').is_visible()
        row["content"] = page.get_by_test_id("sign-in-button").is_visible()
    return row


def probe(ctx, base, case, size, locale, out, blocked):
    state, role, label, path, api, expected = case
    page = ctx.new_page()
    page.set_default_timeout(12000)
    counts = {"failed": 0, "errors": 0}

    def failed(_):
        counts["failed"] += 1

    def error(_):
        counts["errors"] += 1

    page.on("response", lambda r: failed(r) if r.status >= 400 else None)
    page.on("requestfailed", failed)
    page.on("pageerror", error)
    page.on("console", lambda msg: error(msg) if msg.type == "error" else None)
    row = dict(id=state, role=role, variant=label, viewport=size, locale=locale)
    try:
        rsp = page.goto(base + path, wait_until="domcontentloaded", timeout=45000)
        row["status"] = rsp.status
        if rsp.status == 200:
            if expected is not None:
                row["keyboard"] = anchor(page, label == "wiki")
            else:
                login = page.locator('[name="user[login]"]')
                login.focus()
                page.keyboard.press("Tab")
                row["keyboard"] = page.locator('[name="user[password]"]').evaluate(
                    "e=>document.activeElement===e"
                )
            for step in ("opened", "refreshed"):
                if step == "refreshed":
                    row["refresh_status"] = page.reload(
                        wait_until="domcontentloaded", timeout=45000
                    ).status
                snapshot = observe(page, expected)
                snapshot["route_matches"] = urlsplit(page.url).path == path
                picture = {"page": "-".join([locale, role, label, step]), "viewport": size}
                capture.record_image(page, out, picture)
                row[step] = snapshot | {
                    "rgb_sha256": picture["rgb_sha256"],
                    "image": picture["image"],
                }
            row["readback"] = (
                readback(ctx, base, api, expected)
                if api
                else ctx.request.get(base + "/api/v4/user", max_redirects=0).status == 401
            )
    except Error as exc:
        row["incomplete"] = type(exc).__name__
    finally:
        page.close()
    return row | counts | {"blocked": len(blocked)}


def run_topics(browser, base, clients, out, ids, source):
    results = []
    controls = []
    for client in clients:
        blocked = set()
        ctx = capture.context(browser, client["viewport"], True, client["locale"])
        try:
            capture.restrict_network(ctx, base, blocked)
            rows, control = topic.probe(ctx, base, ids, client, blocked, capture, out, source)
            results.extend(rows)
            controls.append(control)
        finally:
            ctx.close()
    return dict(observations=results, controls=controls)


def run(out, clients, *, topic_source=None):
    for key in list(os.environ):
        if key.startswith(("FORGE_", "GIT_", "PG", "QA_")) and key not in {
            "PGSHAREDIR",
            "FORGE_BIN",
        }:
            del os.environ[key]
    os.environ.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        FORGE_GRAVATAR_ENABLED="false",
        NO_PROXY="127.0.0.1,localhost",
        no_proxy="127.0.0.1,localhost",
    )
    env = os.environ.copy()
    runtime = dict(
        binary_sha256=digest(smoke.BINARY),
        fonts={
            name: digest(
                subprocess.check_output(["fc-match", "-f", "%{file}", name], text=True).strip()
            )
            for name in ("sans-serif", "monospace")
        },
    )
    results = []
    with tempfile.TemporaryDirectory(prefix="ui-") as tmp:
        root = Path(tmp)
        with smoke.cluster(root, env) as db:
            env["DATABASE_URL"] = db
            if topic_source is None:
                data = create(root, env)
            else:
                token = (
                    smoke.run(smoke.BINARY, "create-user", topic.OWNER, env=env)
                    .stdout.decode()
                    .strip()
                )
            with (
                smoke.application(root, env, with_process=True) as (base, proc),
                sync_playwright() as pw,
            ):
                if digest(f"/proc/{proc.pid}/exe") != runtime["binary_sha256"]:
                    raise ValueError("unidentified server")
                if topic_source is not None:
                    owner = dict(base=base, token=token, no_redirects=True)
                    ids = topic.seed(
                        lambda payload: fixture.api(owner, "/projects", "POST", payload)
                    )
                    browser = capture.launch(pw, base, True)
                    try:
                        runtime["chromium"] = browser.version
                        return dict(
                            runtime=runtime,
                            **run_topics(browser, base, clients, out, ids, topic_source),
                        )
                    finally:
                        browser.close()
                people, cases = seed(data, base)
                browser = capture.launch(pw, base, True)
                runtime["chromium"] = browser.version
                for client in clients:
                    size, locale = client["viewport"], client["locale"]
                    for role in ("anonymous", "owner", "guest", "reporter"):
                        blocked = set()
                        ctx = capture.context(browser, size, True, locale)
                        capture.restrict_network(ctx, base, blocked)
                        try:
                            if role != "anonymous":
                                capture.authenticate(ctx, people[role])
                            for case in cases:
                                if case[1] == role:
                                    record = probe(ctx, base, case, size, locale, out, blocked)
                                    results.append(record)
                                    print(
                                        size,
                                        locale,
                                        role,
                                        record["variant"],
                                        record.get("status"),
                                        record.get("incomplete", ""),
                                        flush=True,
                                    )
                        finally:
                            ctx.close()
                browser.close()
    return dict(runtime=runtime, observations=results)
