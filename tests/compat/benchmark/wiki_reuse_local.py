"""W06 optional diagnostic. Recreate an old wiki address, remove its replacement, then read again."""

import http.client
import re

import ledger
import wiki_follow as wiki
import wiki_versions_local as versions


REPLACEMENT = "# Replacement\n\nIndependent second article\n"
LOCATION = wiki.PREFIX + wiki.NEW + "?redirected_from=" + wiki.OLD
SOURCES = versions.SOURCES | {
    "app/models/wiki_page/meta.rb": "664df952182d3524c46e9f0e06d69c2a052e2101825d24512ac94436b1ee9bf2",
    "app/controllers/concerns/wiki_actions.rb": "28da02b1a71c03cfbb119913d711f25c7bacb96a879c0ffd6946e829637a265f",
}


def mapped(raw):
    # This synthetic repository contains exactly one move and no other aliases.
    text = raw.removeprefix("---").strip()
    if text == "{}":
        return False
    ledger.require(text == f"{wiki.OLD}: {wiki.NEW}", "unrecognized fixture map")
    return True


def replacement_id(article, ids):
    ident = article.get("wiki_page_meta_id")
    ledger.require(
        type(ident) is int
        and ident > 0
        and ident not in ids.values()
        and article.get("slug") == wiki.OLD
        and article.get("content") == REPLACEMENT,
        "replacement is not a new page",
    )
    return ident


def measure_tree(driver, root, env, reader, phase):
    clone = root / "moved"
    auth = driver.browser.smoke.auth(reader["username"], reader["token"])
    git = driver.browser.smoke.git
    git(
        env,
        "-c",
        "http.followRedirects=false",
        "fetch",
        "--quiet",
        "origin",
        "main",
        credentials=auth,
        cwd=clone,
    )
    head = git(env, "rev-parse", "FETCH_HEAD", cwd=clone).stdout.decode().strip()
    ledger.hexadecimal(head, 40)
    expected = {
        wiki.NEW: wiki.body(wiki.NEW, True),
        wiki.OTHER: wiki.body(wiki.OTHER, True),
        wiki.HOME: wiki.body(wiki.HOME, True),
    }
    if phase == "reused":
        expected[wiki.OLD] = REPLACEMENT
    paths = git(env, "ls-tree", "-r", "--name-only", head, cwd=clone).stdout.decode().splitlines()
    ledger.require(
        sorted(paths) == sorted([".gitlab/redirects.yml", *[s + ".md" for s in expected]]),
        "wrong wiki tree",
    )
    for slug, body in expected.items():
        data = git(env, "show", head + ":" + slug + ".md", cwd=clone).stdout
        ledger.require(data == body.encode(), "wrong Markdown")
    raw = git(env, "show", head + ":.gitlab/redirects.yml", cwd=clone).stdout
    stale = mapped(raw.decode())
    return dict(
        selector=phase + ".git",
        head=head,
        redirect_sha256=ledger.digest(raw),
        mapped=stale,
        failures=["stale_map"] if stale else [],
    )


def web_result(phase, role, status, location, info):
    failed = []
    if phase == "moved":
        if status != 302 or location != LOCATION:
            failed.append("redirect")
    elif phase == "reused":
        if (
            status != 200
            or not info
            or info.get("slug") != wiki.OLD
            or info.get("content") != REPLACEMENT
            or info.get("container_full_path") != wiki.PROJECT
            or info.get("persisted") is not True
        ):
            failed.append("article")
    elif status != 404:
        failed.append(
            "stale_redirect" if phase == "deleted" and location == LOCATION else "missing_status"
        )
    return dict(
        selector=f"{phase}.{role}.web",
        status=status,
        to_moved=location == LOCATION,
        to_create=bool(location and location.endswith("?view=create")),
        failures=failed,
    )


def web(driver, person, phase, role):
    match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})", person["base"])
    ledger.require(match and 1024 <= int(match[1]) <= 65535, "not the owned server")
    slug = versions.ARTICLES["missing"] if phase == "missing" else wiki.OLD
    auth = driver.browser.smoke.auth(person["username"], person["token"])
    conn = http.client.HTTPConnection("127.0.0.1", int(match[1]), timeout=20)
    try:
        conn.request("GET", wiki.PREFIX + slug, headers={"Authorization": auth})
        rsp = conn.getresponse()
        data = rsp.read(2**20 + 1)
        ledger.require(len(data) <= 2**20, "oversized wiki page")
        info = None
        if rsp.status == 200:
            parser = driver.wiki_follow_probe.Bootstrap()
            parser.feed(data.decode())
            if len(parser.documents) == 1:
                info = parser.documents[0]
        return web_result(phase, role, rsp.status, rsp.getheader("Location"), info)
    finally:
        conn.close()


def rest(person, phase, role, path, ids, slug):
    key = f"{phase}.{role}.rest." + ("old" if slug == wiki.OLD else "new")
    status = 404 if slug == wiki.OLD and phase != "reused" else 200
    case = versions.Case(key, role, slug, None, status)
    code, data = versions.request(person, path, case)
    if slug != wiki.OLD or phase != "reused":
        return versions.observation(case, code, data, ids)
    ident = data.get("wiki_page_meta_id")
    ok = (
        code == 200
        and type(ident) is int
        and ident == ids["replacement"]
        and data.get("slug") == wiki.OLD
        and data.get("content") == REPLACEMENT
        and data.get("format") == "markdown"
    )
    return case.binding() | dict(
        status=code,
        page_id=ident if type(ident) is int else None,
        failures=[] if ok else ["replacement"],
    )


def exercise(driver, root, env, people, out):
    owner, reader = people["owner"], people["reporter"]
    path, ids, uid = driver.seed(owner, reader)
    members = driver.browser.fixture.api(owner, path.removesuffix("/wikis") + "/members/all")
    ledger.require([m["access_level"] for m in members if m["id"] == uid] == [20], "wrong reader")
    out["page_ids"] = ids
    heads = out["heads"]
    rows = out["steps"]
    heads["original"] = driver.git_read(root, env, reader, "original")["head"]
    ids[wiki.NEW] = driver.save(owner, path, wiki.NEW, True)
    home = driver.save(owner, path, wiki.HOME, True)
    ledger.require(ids[wiki.NEW] == ids[wiki.OLD] and home == ids[wiki.HOME], "page drift")
    heads["moved"] = driver.git_read(root, env, reader, "moved")["head"]
    for phase in ("moved", "reused", "deleted"):
        out["stage"] = phase
        if phase == "reused":
            article = driver.browser.fixture.api(
                owner, path, "POST", dict(title="Docs/Start Here", content=REPLACEMENT)
            )
            ids["replacement"] = replacement_id(article, ids)
        if phase == "deleted":
            case = versions.Case("delete.owner.replacement", "owner", wiki.OLD, None, 204, "DELETE")
            code, data = versions.request(owner, path, case)
            rows.append(versions.observation(case, code, data, ids))
            ledger.require(code == 204, "failed to delete replacement")
        if phase != "moved":
            tree = measure_tree(driver, root, env, reader, phase)
            rows.append(tree)
            heads[phase] = tree["head"]
        for role in versions.ROLES:
            person = people[role]
            if phase == "deleted":
                rows.append(web(driver, person, "missing", role))
            rows.append(web(driver, person, phase, role))
            for slug in (wiki.OLD, wiki.NEW):
                rows.append(rest(person, phase, role, path, ids, slug))
    for head in heads.values():
        ledger.hexadecimal(head, 40)
    ledger.require(len(set(heads.values())) == 4, "stale Git snapshot")
    ledger.require(len(rows) == len({r["selector"] for r in rows}) == 23, "incomplete observations")
    out["differences"] = [row["selector"] for row in rows if row["failures"]]


if __name__ == "__main__":
    raise SystemExit(
        versions.main(
            mode="local-wiki-reuse", scenario=exercise, sources=SOURCES, description=__doc__
        )
    )
