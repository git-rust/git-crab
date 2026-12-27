"""Form and browser sessions on the disposable loopback servers."""
from contextlib import contextmanager
from html import unescape
from http.client import HTTPConnection
from http.cookies import SimpleCookie
import re
from urllib.parse import urlencode, urlsplit

from ce_access_git import ROUTE
from ce_lab import require

LOGIN = "/users/sign_in"
TREE = "/" + ROUTE + "/-/tree/main"


def page(base, path, cookie=None, form=None):
    require(re.fullmatch(r"http://127\.0\.0\.1:[0-9]+", base) and path in (LOGIN, TREE))
    headers = {"Accept": "text/html"}
    if cookie:
        headers["Cookie"] = cookie
    if form:
        headers.update({"Origin": base, "Referer": base + LOGIN, "Content-Type": "application/x-www-form-urlencoded"})
    client = HTTPConnection("127.0.0.1", int(base.rsplit(":", 1)[1]), timeout=45)
    try:
        client.request("POST" if form else "GET", path, urlencode(form).encode() if form else None, headers)
        reply = client.getresponse()
        data = reply.read(2 * 1024 * 1024 + 1)
        require(len(data) <= 2 * 1024 * 1024)
        return reply.status, reply.headers, data.decode()
    finally:
        client.close()


def login(base, username, password):
    jar = SimpleCookie()

    def cookies(headers):
        for value in headers.get_all("Set-Cookie", []):
            jar.load(value)
        require(jar)
        return "; ".join(coded.OutputString(attrs=[]) for coded in jar.values())

    status, headers, html = page(base, LOGIN)
    require(status == 200)
    csrf = re.search(r'name="authenticity_token"[^>]*value="([^"]+)"', html)
    if not csrf:
        csrf = re.search(r'name="csrf-token"[^>]*content="([^"]+)"', html)
    require(csrf)
    status, headers, _ = page(base, LOGIN, cookies(headers), {
        "authenticity_token": unescape(csrf[1]), "user[login]": username, "user[password]": password,
    })
    target = urlsplit(headers["Location"])
    require(status in (302, 303) and target.path.startswith("/") and target.path != LOGIN
            and (not target.netloc or target.scheme + "://" + target.netloc == base))
    return cookies(headers)


def tree(base, cookie, project):
    status, headers, html = page(base, TREE, cookie)
    markers = (f'data-project-id="{project}"', f'data-project-full-path="{ROUTE}"')
    if status == 200:
        require(all(marker in html for marker in markers))
        return status, "html"
    require(all(marker not in html for marker in (*markers, "asset.bin", ".gitlab-ci.yml")))
    if status in (302, 303):
        target = urlsplit(headers["Location"])
        require(target.path == LOGIN and (not target.netloc or target.scheme + "://" + target.netloc == base))
        return status, "login"
    require(status in (401, 403, 404))
    return status, "denied"


def before_block(base, username, password, project):
    session = login(base, username, password)
    require(tree(base, session, project) == (200, "html"))
    return session


def isolate(base):
    require(re.fullmatch(r"http://127\.0\.0\.1:[0-9]+", base) and 0 < urlsplit(base).port < 65536)
    # Block browser background traffic and redirects even outside request routing.
    return ["--disable-background-networking", "--proxy-server=http://127.0.0.1:1",
            "--proxy-bypass-list=<-loopback>;" + base]


def identity(view, base, username):
    profile = base + "/-/user_settings/profile"
    response = view.goto(profile)
    require(response.status == 200 and view.url == profile
            and view.evaluate("window.gon?.current_username") == username)


def overview(view, base, project):
    target = base + "/" + ROUTE
    response = view.goto(target)
    status = response.status
    name = view.get_by_test_id("project-name-content")
    body = view.locator("body")
    if status == 200 and view.url == target:
        require(body.get_attribute("data-project-full-path") == ROUTE
                and body.get_attribute("data-project-id") == str(project)
                and name.is_visible() and name.inner_text().strip() == ROUTE.rsplit("/", 1)[1])
        return status, "dom"
    # A denial must not identify the private project in hidden DOM attributes either.
    markers = view.locator(f'[data-project-id="{project}"], [data-project-full-path="{ROUTE}"]')
    require(not name.count() and not markers.count()
            and all(value not in body.inner_text() for value in (ROUTE, "asset.bin", ".gitlab-ci.yml")))
    if status == 200:
        require(view.url.startswith(base + "/") and urlsplit(view.url).path == LOGIN)
        view.get_by_test_id("sign-in-button").wait_for(state="visible")
        return status, "login"
    require(view.url == target and status in (401, 403, 404))
    return status, "denied"


@contextmanager
def clients(engine, base, project, usernames, cookies):
    """Use one clean context per account, retaining the original Developer session."""
    developer = None

    def read(actor):
        nonlocal developer
        if actor == "developer" and developer:
            view = developer
        else:
            view = engine.new_page(locale="en-US", service_workers="block")
            view.context.route("**/*", lambda route: route.continue_()
                               if route.request.url.startswith(base + "/") else route.abort())
            view.context.route_web_socket("**/*", lambda socket: socket.close())
            if actor == "developer":
                developer = view
            if actor != "anonymous":
                jar = SimpleCookie(cookies[actor])
                require(jar)
                view.context.add_cookies([{"name": name, "value": item.coded_value, "url": base + "/", "httpOnly": True}
                                          for name, item in jar.items()])
        try:
            if actor not in ("anonymous", "blocked"):
                identity(view, base, usernames[actor])
            return overview(view, base, project)
        finally:
            if view is not developer:
                view.close()

    try:
        yield read
    finally:
        if developer:
            developer.close()


@contextmanager
def browser(base, project, usernames, cookies):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as driver:
        engine = driver.chromium.launch(args=isolate(base))
        try:
            with clients(engine, base, project, usernames, cookies) as read:
                yield read
        finally:
            engine.close()
