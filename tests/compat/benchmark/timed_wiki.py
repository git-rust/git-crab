"""One owner GET per call for P02 wiki-search-v1 on an isolated local candidate."""

from uuid import uuid4

import ledger
import projects_local
import rest_client
import rest_local
import samples
import workload_profiles

PROFILE = "wiki-search-v1"
ROUTE = "/api/v4/projects/{project}/search?scope=wiki_blobs&search=fOcUs"
PAGES = (
    ("Focus Doc", "plain content\n"),
    ("Guide/Notes", "one\ntwo\nthree\nFOCUS\nfive\nsix\nseven\n"),
    ("Distant", "focus one\n" + "row\n" * 15 + "focus two\n"),
)
# Git object ID from `printf 'plain content\n' | git hash-object --stdin`.
FILENAME_BLOB = "e75c2c624d2365382e19ec2e2ed1f732bb0864ad"


def matches(project):
    rows = (("Focus-Doc.md", 1, "plain content\n", FILENAME_BLOB),
            ("Distant.md", 1, "focus one\nrow\nrow\n", None),
            ("Distant.md", 15, "row\nrow\nfocus two\n", None),
            ("Guide/Notes.md", 2, "two\nthree\nFOCUS\nfive\nsix\n", None))
    return [dict(path=path, filename=path, basename=path.removesuffix(".md"), startline=line, data=text,
                 ref="main", id=oid, group_id=None, project_id=project) for path, line, text, oid in rows]


def expected():
    return ledger.digest(ledger.encode(matches("{project}")))


def json_response(reply):
    media = reply["headers"].get("content-type")
    body = reply["body"]
    return (reply["transport"] is True and isinstance(media, str)
            and media.partition(";")[0].strip().lower() == "application/json"
            and not (isinstance(body, dict) and "non_json" in body))


def checked(reply, status=200):
    ledger.require(reply["status"] == status and json_response(reply), "unexpected wiki setup response")
    return reply["body"]


def check_project(row, name, pid, level):
    ledger.require(isinstance(row, dict) and type(row.get("id")) is int and row["id"] == pid and pid > 0
                   and row.get("name") == row.get("path") == name
                   and row.get("path_with_namespace") == "swapowner/" + name
                   and row.get("visibility") == "public" and row.get("default_branch") == "main"
                   and row.get("empty_repo") is False and row.get("builds_access_level") == "disabled"
                   and row.get("jobs_enabled") is False and row.get("wiki_access_level") == level
                   and row.get("wiki_enabled") is (level == "enabled"), "wrong wiki project or settings")


def seed(origin, token):
    def api(path, payload=None):
        return checked(rest_client.exchange(origin, token, path, payload), 201 if payload else 200)

    owner = api("/api/v4/user")
    ledger.require(samples.semantic("user", owner, None) and owner.get("is_admin", False) is False,
                   "unexpected wiki owner")
    name = "search-" + uuid4().hex[:10]
    project = api("/api/v4/projects", dict(name=name, path=name, visibility="public", default_branch="main",
                                           initialize_with_readme=True, auto_devops_enabled=False,
                                           builds_access_level="disabled"))
    ledger.require(isinstance(project, dict), "missing wiki project")
    pid = project.get("id")
    check_project(project, name, pid, "enabled")
    resource = f"/api/v4/projects/{pid}"
    check_project(api(resource), name, pid, "enabled")
    wiki = resource + "/wikis"
    ledger.require(api(wiki) == [], "nonempty wiki")
    pages = {}
    for title, text in PAGES:
        page = api(wiki, dict(title=title, content=text))
        ledger.require(isinstance(page, dict), "missing wiki page")
        key = page.get("wiki_page_meta_id")
        ledger.require(type(key) is int and key > 0 and key not in pages
                       and page.get("slug") == title.replace(" ", "-") and page.get("content") == text
                       and page.get("title") == title.split("/")[-1] and page.get("format") == "markdown",
                       "wrong wiki page")
        pages[key] = page

    target = ROUTE.format(project=pid)
    hits = matches(pid)
    for path, wanted in ((target, hits), (target.replace("/search?", "/-/search?"), hits),
                         (target + "&page=2&per_page=2", hits[2:]), (target + "&ref=absent", [])):
        ledger.require(ledger.encode(api(path)) == ledger.encode(wanted), "wrong wiki search control")
    denied = checked(rest_client.exchange(origin, "", target), 401)
    ledger.require(denied in ({"message": "Credentials required"}, {"message": "401 Unauthorized"}),
                   "anonymous wiki search was not denied")

    change = projects_local.exchange(origin, {"owner": token})
    for level in ("disabled", "enabled"):
        row = checked(change("owner", "PUT", resource, dict(wiki_access_level=level)))
        check_project(row, name, pid, level)
        if level == "disabled":
            ledger.require(api(target) == [], "disabled wiki leaked search results")
    saved = api(wiki + "?with_content=true")
    ledger.require(isinstance(saved, list) and len(saved) == len(pages)
                   and sorted(map(ledger.encode, saved)) == sorted(map(ledger.encode, pages.values())),
                   "changed wiki pages")
    ledger.require(ledger.encode(api(target)) == ledger.encode(hits), "wiki search did not recover")
    return target, ledger.encode(hits)


def setup(proc, port, token):
    ledger.require(type(port) is int and isinstance(token, str) and token.isascii()
                   and token.isprintable() and token.strip() == token and token, "invalid wiki fixture")
    spec = workload_profiles.load(PROFILE)
    ledger.require(spec["request"] == "GET " + ROUTE and spec["role"] == "owner"
                   and spec["operation"] == "wiki.search" and spec["fixture"] == dict(
                       visibility="public", pages=len(PAGES), hits=4, startlines=[1, 1, 15, 2]),
                   "wiki workload drift")
    origin = rest_local.Local(f"http://127.0.0.1:{port}", proc)
    target, bound_results = seed(origin, token)
    projection = expected()

    def read():
        reply = rest_client.exchange(origin, token, target)
        valid = json_response(reply)
        # Compare before normalizing the project ID. Canonical JSON distinguishes true, 1 and 1.0.
        matched = valid and reply["status"] == 200 and ledger.encode(reply["body"]) == bound_results
        return dict(status=reply["status"], json=valid, projection=projection if matched else None)

    return read
