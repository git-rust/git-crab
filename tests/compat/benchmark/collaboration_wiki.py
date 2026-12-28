#!/usr/bin/env python3
"""W06. Project wiki API, Git, rendering and search across a local process restart."""
import argparse
from contextlib import chdir
import hashlib
from html.parser import HTMLParser
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import time
from urllib.parse import quote, urljoin, urlsplit

import ledger
import rest_branches
import rest_client
import rest_local
import schema
import snapshot

PROJECT = rest_branches.PROJECT
WIKI = PROJECT + "/-/wikis/"
SOURCES = {
    "spec/requests/api/wikis_spec.rb": "4d81c2b1cf40e7a59f41be6762e9750a4912e2991b561a5dfce7b2e6ce696395",
    "lib/api/wikis.rb": "70cdb6229a03381c04cb41943fc390d35f19633e2247e6be66e3f9867e96b986",
}
OLD = "Docs/Start-Here"
NEW = "Guide/Install"
REFERENCE = "page_with_ref"
OLD_WORD = "wikifrozenmarker"
NEW_WORD = "wikirevisedmarker"
BASIC = {"format", "title", "slug", "wiki_page_meta_id"}
FULL = BASIC | {"content", "front_matter", "encoding"}


def pages(iid, revised=False):
    target = NEW if revised else OLD
    keyword = NEW_WORD if revised else OLD_WORD
    content = {
        "Home": f"# Project handbook\n\n[Руководство]({target}#install)\n\n| Part | Name |\n| --- | --- |\n| 1 | Guide |\n",
        target: f"# Install\n\n{keyword} — Установка\n\n```text\nquick start\n```\n",
        REFERENCE: f"#{iid}",
    }
    if not revised:
        content["Archive"] = "Read before removing.\n"
    return content


class Markup(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.links = []
        self.ids = set()
        self.tags = set()
        self.active = None
        self.feed(source)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.tags.add(tag)
        attributes = dict(attrs)
        if attributes.get("id"):
            self.ids.add(attributes["id"])
        if tag == "a" and attributes.get("href"):
            self.active = [attributes["href"], ""]

    def handle_endtag(self, tag):
        if tag == "a" and self.active:
            self.links.append(tuple(self.active))
            self.active = None

    def handle_data(self, data):
        if self.active:
            self.active[1] += data


def rendering(base, rendered, iid, target):
    home = Markup(rendered["Home"])
    guide = Markup(rendered[target])
    reference = Markup(rendered[REFERENCE])
    addresses = {base + PROJECT + "/-/" + route + "/" + str(iid): route
                 for route in ("issues", "work_items")}
    label = "#"+str(iid)
    relative = [urlsplit(urljoin(base+WIKI+"Home", href)) for href, text in home.links if text == "Руководство"]
    links = [urljoin(base+WIKI+REFERENCE, href) for href, text in reference.links if text == label]
    route = addresses.get(links[0]) if len(links) == 1 else None
    # Keep the CE request spec's serialized anchor check separate from the target.
    anchor = re.search(rf'<a href="[^"]*{iid}"[^>]*>#{iid}</a>', rendered[REFERENCE])
    local = urlsplit(base)
    resolves = len(relative) == 1 and relative[0].scheme == local.scheme and relative[0].netloc == local.netloc \
        and relative[0].path == WIKI+target and relative[0].fragment in ("install", "user-content-install") \
        and (relative[0].fragment in guide.ids or "user-content-"+relative[0].fragment in guide.ids)
    return dict(relative_link=resolves, table="table" in home.tags, code_block={"pre", "code"} <= guide.tags,
                issue_link=route is not None, issue_route=route, issue_markup=bool(anchor),
                issue_anchor_count=len(links),
                literal_reference=rendered[REFERENCE].strip() == "<p>"+label+"</p>")


def validate(page, slug, body):
    snapshot.require(isinstance(page, dict) and page.keys() == FULL and page["format"] == "markdown"
                     and page["encoding"] == "UTF-8" and page["front_matter"] == {} and page["slug"] == slug
                     and type(page["wiki_page_meta_id"]) is int and page["wiki_page_meta_id"] > 0
                     and page["content"] == body, "page content or schema mismatch")
    return page["wiki_page_meta_id"]


def listing(full, basic, expected):
    snapshot.require(isinstance(full, list) and isinstance(basic, list) and len(full) == len(basic) == len(expected)
                     and {row["slug"] for row in full} == expected.keys(), "incomplete wiki listing")
    ids = {row["slug"]: validate(row, row["slug"], expected[row["slug"]]) for row in full}
    snapshot.require(len(set(ids.values())) == len(ids) and ledger.encode(basic)
                     == ledger.encode([{key: page[key] for key in BASIC} for page in full]), "summary mismatch")
    return ids


def search_time(fetch, pid, path, keyword, absent, *, limit=2.0):
    start = time.monotonic_ns()
    while True:
        hits = fetch(keyword)
        stale = fetch(absent)
        elapsed = time.monotonic_ns()-start
        if (len(hits) == 1 and hits[0]["project_id"] == pid and hits[0]["path"] == path+".md"
                and hits[0]["ref"] == "main" and keyword in hits[0]["data"] and stale == []):
            return elapsed
        if elapsed >= limit*1e9:
            raise snapshot.CheckpointError("wiki search did not converge")
        time.sleep(0.2)


def request(origin, token, path, payload=None, *, status=200):
    response = rest_client.exchange(origin, token, "/api/v4"+path, payload)
    snapshot.require(response["status"] == status, "unexpected wiki status")
    return response["body"]


def seed(origin, people, root):
    fixture = rest_local.seed(origin, people, root)
    pid = fixture[1]
    project = f"/projects/{pid}"
    editor = request(origin, people["developer"], "/user")
    snapshot.require(editor["username"] == "wikieditor" and not editor.get("is_admin"), "invalid editor")
    request(origin, people["owner"], project+"/members", dict(user_id=editor["id"], access_level=30), status=201)
    issue = request(origin, people["developer"], project+"/issues", {"title": "Wiki reference"}, status=201)
    iid = issue["iid"]
    snapshot.require(type(iid) is int and iid > 0 and issue["project_id"] == pid, "wrong scoped issue")
    wiki = project+"/wikis"
    snapshot.require(request(origin, people["owner"], wiki) == [], "nonempty wiki")
    for slug, body in pages(iid).items():
        title = "Docs/Start Here" if slug == OLD else slug
        saved = request(origin, people["developer"], wiki, dict(title=title, content=body), status=201)
        validate(saved, slug, body)
    return fixture, iid, editor["id"]


def clone(origin, token, root, expected):
    rest_client.endpoint(origin)
    target = root/"wiki"
    env = rest_local.git_ops._environment(root)
    auth = rest_local.git_ops._auth("reporter", token)
    rest_local.git_ops._local(root, env | auth, "clone", "--quiet", origin.base+PROJECT+".wiki.git", target)
    local = rest_local.git_ops._local
    oid = local(target, env, "rev-parse", "HEAD").decode().strip()
    ledger.hexadecimal(oid, 40)
    paths = local(target, env, "ls-tree", "-r", "--name-only", "HEAD").decode().splitlines()
    # The wiki repository also holds the redirect map created with the first page.
    if ".gitlab/redirects.yml" in paths:
        paths.remove(".gitlab/redirects.yml")
    snapshot.require(sorted(paths) == sorted(slug+".md" for slug in expected), "unexpected wiki tree")
    for slug, body in expected.items():
        snapshot.require(local(target, env, "show", "HEAD:"+slug+".md") == body.encode(), "different Git bytes")
    return target, oid


def revise(origin, owner, target, iid):
    env = rest_local.git_ops._environment(target.parent)
    local = rest_local.git_ops._local
    (target/"Guide").mkdir()
    local(target, env, "mv", OLD+".md", NEW+".md")
    local(target, env, "commit", "-m", "Move guide")
    current = pages(iid, True)
    for slug in ("Home", NEW):
        (target/(slug+".md")).write_bytes(current[slug].encode())
    local(target, env, "rm", "Archive.md")
    local(target, env, "commit", "-am", "Revise guide and remove archive")
    rest_local.remote(origin, owner, target, "push", origin.base+PROJECT+".wiki.git", "HEAD:main")
    return local(target, env, "rev-parse", "HEAD").decode().strip()


def measure_search(origin, token, pid, revised):
    def search(word):
        return request(origin, token, f"/projects/{pid}/search?scope=wiki_blobs&search="+word)

    words = (NEW_WORD, OLD_WORD) if revised else (OLD_WORD, NEW_WORD)
    return search_time(search, pid, NEW if revised else OLD, *words)


def inspect(origin, people, root, case, previous):
    fixture, iid, editor_id = case
    project = f"/projects/{fixture[1]}"
    wiki = project+"/wikis"
    editor = people["developer"]
    rest_local.check_fixture(origin, people, root, fixture)
    levels = request(origin, people["owner"], project+"/members/all")
    snapshot.require([m["access_level"] for m in levels if m["id"] == editor_id] == [30], "role drift")
    issue = request(origin, editor, project+"/issues/"+str(iid))
    snapshot.require(issue["iid"] == iid and issue["title"] == "Wiki reference", "missing issue")
    revised = previous is not None
    target = NEW if revised else OLD
    expected = pages(iid, revised)
    ids = listing(request(origin, people["reporter"], wiki+"?with_content=true"),
                  request(origin, people["reporter"], wiki), expected)
    for role in ("outsider", "anonymous"):
        request(origin, people[role], wiki+"/Home", status=404)
    request(origin, people["reporter"], wiki, dict(title="NoWrite", content="denied"), status=403)
    request(origin, editor, wiki, dict(title="Home", content="duplicate"), status=400)
    rendered = {}
    for slug, body in expected.items():
        path = wiki+"/"+quote(slug, safe="")
        raw = request(origin, editor, path)
        snapshot.require(validate(raw, slug, body) == ids[slug], "page identity drift")
        html = request(origin, editor, path+"?render_html=true")
        snapshot.require(validate(html, slug, html["content"]) == ids[slug], "rendering changed page identity")
        rendered[slug] = html["content"]
    if previous:
        request(origin, editor, wiki+"/Archive", status=404)
        for slug in (OLD, "Archive", "Home"):
            history = request(origin, editor, wiki+"/"+quote(slug, safe="")+"?version="+previous)
            validate(history, slug, pages(iid)[slug])

    elapsed = measure_search(origin, people["reporter"], fixture[1], revised)
    markup = rendering(origin.base, rendered, iid, target)
    differences = [key for key in ("issue_link", "issue_markup", "relative_link", "table", "code_block")
                   if not markup[key]]
    folder, head = clone(origin, people["reporter"], root, expected)
    if previous:
        rest_local.git_ops._local(folder, rest_local.git_ops._environment(root),
                                  "merge-base", "--is-ancestor", previous, head)
    rows = dict(head=head, page_count=len(ids), identifiers=ids, content_sha256=ledger.digest(ledger.encode(expected)),
                issue_iid=iid, issue_get=200, rendered_get=200, role="developer",
                html_sha256=ledger.digest(ledger.encode(rendered)), rendering=markup, differences=differences,
                search_readback_ns=elapsed, reporter_post=403, private_outsider_get=404, anonymous_get=404)
    return folder, rows


def unchanged(first, after):
    return ledger.encode({k: v for k, v in first.items() if k != "search_readback_ns"}) == ledger.encode(
        {k: v for k, v in after.items() if k != "search_readback_ns"})


def verify_binary(path, digest):
    with path.open("rb") as stream:
        snapshot.require(hashlib.file_digest(stream, "sha256").hexdigest() == digest, "binary mismatch")


def diagnostic(out, binary, digest):
    with tempfile.TemporaryDirectory(prefix="w06-") as raw, chdir(raw):
        root = Path(raw)
        snapshot.require(shutil.disk_usage(root).free >= 680*1024**2, "insufficient scratch")
        out["stage"] = "accounts"
        with snapshot.cluster(root) as env:
            env.update(FORGE_GRAVATAR_ENABLED="false",
                       DATABASE_URL="postgresql://lab_admin@localhost/postgres?host="
                       +quote(env["PGHOST"], safe="")+"&sslmode=disable")
            out["postgres"] = snapshot.sql(env, "SHOW server_version_num").decode().strip()
            names = dict(rest_local.NAMES, developer="wikieditor")
            try:
                people = {role: snapshot.invoke(env, str(binary), "create-user", name).decode().strip()
                          for role, name in names.items()}
            finally:
                snapshot.sql(env, "CHECKPOINT")
            people["anonymous"] = ""
            out["stage"] = "start"
            port = 0
            for stage in ("initial", "restart"):
                folder = root/stage
                folder.mkdir()
                with rest_local.smoke.application(root, env, with_process=True, binary=binary, port=port) as (base, child):
                    verify_binary(Path(f"/proc/{child.pid}/exe"), digest)
                    origin = rest_local.Local(base, child)
                    port = rest_client.endpoint(origin)
                    if stage == "initial":
                        out["stage"] = "seed"
                        case = seed(origin, people, folder)
                        out["stage"] = "initial"
                        target, first = inspect(origin, people, folder, case, None)
                        out["initial"] = first
                        out["stage"] = "git_push"
                        pushed = revise(origin, people["owner"], target, case[1])
                        out["stage"] = "search_after_push"
                        out["first_search_after_push_ns"] = measure_search(origin, people["reporter"], case[0][1], True)
                        out["stage"] = "revised"
                        edited = root/"revised"
                        edited.mkdir()
                        _, second = inspect(origin, people, edited, case, first["head"])
                        snapshot.require(second["head"] == pushed and pushed != first["head"], "missing push")
                        snapshot.require(all(first["identifiers"][old] == second["identifiers"][new]
                                             for old, new in ((OLD, NEW), ("Home", "Home"), (REFERENCE, REFERENCE))),
                                         "metadata changed after moving a page")
                        out["revised"] = second
                        original_pid = child.pid
                    else:
                        snapshot.require(child.pid != original_pid, "process not replaced")
                        out["stage"] = "restart"
                        _, after = inspect(origin, people, folder, case, first["head"])
                        out["restart"] = after
                        snapshot.require(unchanged(second, after), "state changed after restart")
                    rest_local.check_fixture(origin, people, folder, case[0])
                snapshot.require(child.poll() is not None, "child still running")
            failed = any(out[stage]["differences"] for stage in ("initial", "revised", "restart"))
            out.update(stage="finished", outcome="difference" if failed else "local_match")


def run(args, out):
    binary = args.binary.resolve(strict=True)
    ledger.hexadecimal(args.source_sha, 40)
    ledger.hexadecimal(args.binary_sha256)
    verify_binary(binary, args.binary_sha256)
    for path, digest in SOURCES.items():
        snapshot.require(ledger.digest(schema.git(args.ce_source, "cat-file", "blob", ledger.CE+":"+path))
                         == digest, "CE source mismatch")
    snapshot.require(schema.git(ledger.ROOT, "rev-parse", args.source_sha+"^{commit}").decode().strip()
                     == args.source_sha, "candidate revision unavailable")
    out.update(ce_sources=SOURCES, ce_sha=ledger.CE, source_sha_declared=args.source_sha,
               selectors=["GET /projects/:id/wikis", "POST /projects/:id/wikis", "GET /projects/:id/wikis/:slug",
                          "GET /projects/:id/search?scope=wiki_blobs", "git-http .wiki.git"],
               binary_sha256=args.binary_sha256, implementation_sha256=ledger.digest(Path(__file__).read_bytes()),
               driver_sha=schema.git(ledger.ROOT, "rev-parse", "HEAD").decode().strip())
    diagnostic(out, binary, args.binary_sha256)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--binary-sha256", required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--ce-source", required=True, type=Path)
    args = parser.parse_args()
    if any(os.getenv(key) for key in ("DATABASE_URL", "BASE_URL", "FORGE_REPOS")):
        parser.error("use an isolated local process")
    os.umask(0o077)
    out = dict(stage="pins", mode="single_engine", outcome="blocked", paired=False, behavioral_passes=0,
               blocked_legs=list(ledger.LEGS), domain="W06", case_id="collaboration.wiki.project.lifecycle",
               upstream_example="spec/requests/api/wikis_spec.rb:308")
    try:
        run(args, out)
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError, TypeError, KeyError,
            snapshot.CheckpointError) as error:
        # Keep CLI output, headers, raw HTML and credentials in the disposable workspace.
        out["fault"] = type(error).__name__
    print(ledger.encode(out).decode().strip())
    return {"local_match": 0, "difference": 1, "blocked": 2}[out["outcome"]]


if __name__ == "__main__":
    def interrupt(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    raise SystemExit(main())
