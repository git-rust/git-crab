"""W10 assertions on an issue notification, its recipients and durable effects."""
import html
import http.client
from http.cookies import SimpleCookie
import re
import subprocess
from urllib.parse import urlencode

import ce_sources
import contributor
import effects
import ledger
import mail_effects_smtp as smtp
import rest_client

OWNER = "mailowner"
MEMBER = "mailmember"
OTHER = "mailother"
PROJECT = "notices"
TITLE = "Weekly report"
MENTION = "Hi @mailmember @mailmember, see @mailother."
NOTES = ("First reply", "Final reply")
PHASES = ("queued", "retry", "restored")
ROUTES = {
    "user": "GET /user",
    "project": "POST /projects",
    "membership": "POST /projects/:id/members",
    "todos": "GET /todos",
    "note": "POST /projects/:id/issues/:noteable_id/notes",
    "subscribe": "POST /projects/:id/issues/:subscribable_id/subscribe",
    "unsubscribe": "POST /projects/:id/issues/:subscribable_id/unsubscribe",
    **{k: effects.ROUTES[k] for k in ("prefs", "update", "issue", "read")},
}
SERVICE = "spec/services/notification_service_spec.rb"
SOURCES = {
    "mention": (SERVICE, 1492, 'u_mentioned.id, note.id, "mentioned"'),
    "subscribed": (SERVICE, 1493, 'subscriber.id, note.id, "subscribed"'),
    "disabled": (SERVICE, 158, 'send_notifications(u_disabled)'),
    "todo": ("spec/requests/api/todos_spec.rb", 115, "'action_name' => 'mentioned'"),
    "preferences": effects.RULES["preferences"],
    "issue": ("spec/mailers/notify_spec.rb", 1564, "described_class.new_issue_email"),
}


def sources(repo):
    result = {}
    for key, (path, line, text) in SOURCES.items():
        data = subprocess.check_output([*ce_sources.git(repo), "show", ledger.CE + ":" + path])
        ledger.require(text in data.decode().splitlines()[line - 1], "changed CE spec")
        result[key] = dict(path=path, line=line, sha256=ledger.digest(data))
    return result


def check(ok, step):
    contributor.check(ok, "W10", step)


def fields(row, expected, step):
    contributor.fields(row, expected, "W10", step)


def path_for(iid, page="issues"):
    ledger.require(effects.positive(iid) and page in ("issues", "work_items"), "bad issue URL")
    return f"/{OWNER}/{PROJECT}/-/{page}/{iid}"


def letter(record, attempt, origin, iid, row, note):
    check(isinstance(record, dict), "smtp_transport")
    caption = f"{PROJECT} | {TITLE} (#{iid})"
    body = MENTION if attempt < 2 else NOTES[attempt - 2]
    suffix = f"#note_{note}" if note else ""
    target = origin + path_for(iid) + suffix
    fields(record, dict(code=smtp.REPLIES[attempt], digest=row["digest"],
                        message=f"<forge-notification-{row['qid']}@127.0.0.1>",
                        reason="mentioned" if attempt < 2 else "subscribed",
                        subject=caption, body=f"@{OWNER}\n\n{body}\n\n-- \nView it on GitCrab: {target}"),
           "smtp_message")


def validate(rows, ids, project, iid, notes, retry=False):
    check(isinstance(rows, list) and len(rows) == len(notes) + 1, "effect_count")
    current = []
    states = ["retry" if retry else "delivered", "uncertain", "delivered"]
    for index, row in enumerate(rows):
        check(isinstance(row, dict) and effects.positive(row.get("qid")), "queue_id")
        current.append(row["qid"])
        fields(row, dict(actor=OWNER, recipient=MEMBER, pid=project, iid=iid,
                         target="issue", object_id=iid,
                         note=notes[index-1] if index else None,
                         event="new_note" if index else "new_issue", mentioned=index == 0,
                         attempts=1 if retry or index else 2, state=states[index],
                         pending=retry, sent=states[index] == "delivered"), "durable_effect")
    check(current == sorted(set(current)) and current[:len(ids)] == ids, "queue_identity")
    return current


def preferences(page, pid, level):
    matches = [element for element in re.findall(r"<div\b[^>]*>", page)
               if 'class="js-vue-notification-dropdown"' in element
               and f'data-project-id="{pid}"' in element]
    check(len(matches) == 1 and f'data-notification-level="{level}"' in matches[0],
          "project_dropdown")


def browser(origin, password, pid, iid, level):
    """Fetch server-rendered settings and todo markup. Never follow a returned URL."""
    cookies = SimpleCookie()
    sign_in = "/users/sign_in"
    statuses = []

    def fetch(path, form=None, *, target=None):
        headers = {"Accept": "text/html", "Cookie": "; ".join(coded.OutputString(attrs=[]) for coded in cookies.values())}
        if form:
            headers.update({"Origin": origin.base, "Referer": origin.base + sign_in,
                            "Content-Type": "application/x-www-form-urlencoded"})
        connection = http.client.HTTPConnection("127.0.0.1", rest_client.endpoint(origin), timeout=10)
        try:
            connection.request("POST" if form else "GET", path, form, headers)
            response = connection.getresponse()
            raw = response.read(2_000_001)
            ledger.require(len(raw) <= 2_000_000, "large page")
            for item in response.headers.get_all("set-cookie", []):
                cookies.load(item)
            statuses.append(response.status)
            if target:
                check(response.status == 302 and response.getheader("Location") == target, "mail_link")
            else:
                check(response.status == (303 if form else 200), "page_status")
            return raw.decode()
        finally:
            connection.close()

    login = fetch(sign_in)
    token = re.search(r'name="authenticity_token"[^>]*value="([^"]+)"', login)
    if token is None:
        token = re.search(r'<meta name="csrf-token" content="([^"]+)"', login)
    check(token is not None, "login_form")
    fetch(sign_in, urlencode({"user[login]": MEMBER, "user[password]": password,
                              "authenticity_token": html.unescape(token[1])}))
    preferences(fetch("/-/profile/notifications"), pid, level)
    todos = fetch("/dashboard/todos")
    check('id="js-todos-app-root"' in todos and "assignee_username=" + MEMBER in todos, "todos_page")
    fetch(path_for(iid), target=path_for(iid, "work_items"))
    return statuses
