"""T04/W06. One synthetic private project, two viewports, an API move and an app restart."""

import argparse
from contextlib import chdir
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
from urllib.parse import quote, urlsplit

import ce_sources
import ledger
import ui
import ui_browser as browser
import wiki_follow as wiki
import wiki_follow_probe


SOURCES = {
    "app/controllers/concerns/wiki_actions.rb": "28da02b1a71c03cfbb119913d711f25c7bacb96a879c0ffd6946e829637a265f",
    "spec/support/shared_examples/features/wiki/redirection_shared_examples.rb": "14b167f0d3792818dcb992d6291b7a540b4a3c830dc873ad4f0e095af51cb496",
    "spec/requests/api/wikis_spec.rb": "4d81c2b1cf40e7a59f41be6762e9750a4912e2991b561a5dfce7b2e6ce696395",
}


def preflight(args, out):
    ledger.require(
        not any(os.environ.get(k) for k in ("BASE_URL", "DATABASE_URL", "FORGE_REPOS")),
        "external config",
    )
    ledger.hexadecimal(args.source_sha, 40)
    ledger.hexadecimal(args.binary_sha256)
    ledger.require(browser.digest(args.binary) == args.binary_sha256, "wrong binary")
    git = ce_sources.git(ledger.ROOT)
    source = subprocess.check_output(
        [*git, "rev-parse", args.source_sha + "^{commit}"], text=True
    ).strip()
    ledger.require(source == args.source_sha, "unknown source")
    scope, selected, web = ui.load(args.scope, args.ce_source)
    state = "wiki/page"
    entry = ui.entry(web[state])
    ledger.require(
        entry == "pages.projects.wikis.show" and web[state]["action"] == "projects/wikis/show",
        "changed entry",
    )
    for path, digest in SOURCES.items():
        data = subprocess.check_output(
            [*ce_sources.git(args.ce_source), "show", ledger.CE + ":" + path]
        )
        ledger.require(ledger.digest(data) == digest, "CE source drift")
    out.update(
        ce_version=ce_sources.VERSION,
        ce_sha=ledger.CE,
        ce_sources=SOURCES,
        binary_sha256=args.binary_sha256,
        source_sha_declared=source,
        driver_sha=subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip(),
        driver_dirty=bool(subprocess.check_output([*git, "status", "--porcelain"])),
        scope_approved=scope["approved"],
        scope_gitcrab_sha=scope["gitcrab_sha"],
        plan_sha256=scope["plan_sha256"],
        web_state=state,
        page_entry=entry,
        catalog_role=web[state]["role"],
        locked_roles=selected["web_state"][state]["roles"],
        role="reporter",
        viewports=ui.SIZES,
        locale="en-US",
    )


def user(env, binary, name):
    token = browser.smoke.run(binary, "create-user", name, env=env).stdout.decode().strip()
    password = secrets.token_urlsafe(32)
    subprocess.run(
        [binary, "set-password", name],
        input=password + "\n",
        env=env,
        text=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=45,
        check=True,
    )
    return dict(username=name, token=token, password=password, no_redirects=True)


def save(owner, path, slug, moved=False):
    title = "Docs/Start Here" if slug == wiki.OLD else slug
    text = wiki.body(slug, moved)
    previous = wiki.OLD if slug == wiki.NEW else slug
    route = path + "/" + quote(previous, safe="") if moved else path
    page = browser.fixture.api(
        owner, route, "PUT" if moved else "POST", dict(title=title, content=text)
    )
    ident = page["wiki_page_meta_id"]
    ledger.require(
        page["slug"] == slug and page["content"] == text and type(ident) is int and ident > 0,
        "wrong page",
    )
    return ident


def seed(owner, reader):
    name = wiki.PROJECT.split("/")[1]
    project = browser.fixture.api(
        owner,
        "/projects",
        "POST",
        dict(
            name=name,
            path=name,
            visibility="private",
            initialize_with_readme=True,
            builds_access_level="disabled",
            auto_devops_enabled=False,
        ),
    )
    ledger.require(
        project["path_with_namespace"] == wiki.PROJECT and project["visibility"] == "private",
        "wrong project",
    )
    prefix = f"/projects/{project['id']}"
    who = browser.fixture.api(reader, "/user")
    ledger.require(
        not who.get("is_admin") and who["username"] == reader["username"], "wrong reader"
    )
    browser.fixture.api(
        owner, prefix + "/members", "POST", dict(user_id=who["id"], access_level=20)
    )
    path = prefix + "/wikis"
    ids = {slug: save(owner, path, slug) for slug in (wiki.OLD, wiki.OTHER, wiki.HOME)}
    ledger.require(len(set(ids.values())) == 3, "aliased page IDs")
    return path, ids, who["id"]


def git_read(root, env, reader, phase):
    clone = root / phase
    base = reader["base"]
    auth = browser.smoke.auth(reader["username"], reader["token"])
    browser.smoke.git(
        env,
        "-c",
        "http.followRedirects=false",
        "clone",
        "--quiet",
        base + "/" + wiki.PROJECT + ".wiki.git",
        clone,
        credentials=auth,
    )

    def read(*args):
        return browser.smoke.git(env, *args, cwd=clone).stdout

    moved = phase != "original"
    slugs = [wiki.HOME, wiki.OTHER, wiki.NEW if moved else wiki.OLD]
    paths = read("ls-tree", "-r", "--name-only", "HEAD").decode().splitlines()
    redirect = read("show", "HEAD:.gitlab/redirects.yml")
    ledger.require(
        sorted(paths) == sorted([".gitlab/redirects.yml", *[s + ".md" for s in slugs]]),
        "wrong tree",
    )
    for slug in slugs:
        ledger.require(
            read("show", "HEAD:" + slug + ".md") == wiki.body(slug, moved).encode(),
            "wrong Git bytes",
        )
    mapped = f"{wiki.OLD}: {wiki.NEW}" in redirect.decode().splitlines()
    ledger.require(mapped == moved, "wrong redirect mapping")
    return dict(
        head=read("rev-parse", "HEAD").decode().strip(),
        redirect_sha256=ledger.digest(redirect),
        mapped=mapped,
    )


def exercise(root, env, binary, out):
    owner = user(env, binary, "wikiowner")
    reader = user(env, binary, "wikireader")
    port = 0
    pid = None
    for attempt in range(2):
        out["stage"] = "restart" if attempt else "start"
        with browser.smoke.application(root, env, with_process=True, binary=binary, port=port) as (
            base,
            proc,
        ):
            ledger.require(
                browser.digest(f"/proc/{proc.pid}/exe") == out["binary_sha256"], "wrong server"
            )
            if not attempt:
                port = urlsplit(base).port
                reader["base"] = owner["base"] = base
                out["stage"] = "seed"
                path, ids, uid = seed(owner, reader)
                out["page_ids"] = ids
            else:
                ledger.require(reader["base"] == base and proc.pid != pid, "invalid restart")
            for phase in wiki.PHASES[2:] if attempt else wiki.PHASES[:2]:
                out["stage"] = phase + ".prepare"
                members = browser.fixture.api(owner, path.removesuffix("/wikis") + "/members/all")
                ledger.require(
                    [m["access_level"] for m in members if m["id"] == uid] == [20], "role drift"
                )
                if phase == "moved":
                    ids[wiki.NEW] = save(owner, path, wiki.NEW, True)
                    home = save(owner, path, wiki.HOME, True)
                    ledger.require(
                        ids[wiki.NEW] == ids[wiki.OLD] and home == ids[wiki.HOME], "ID changed"
                    )
                out["stage"] = phase + ".git"
                out["git"][phase] = git_read(root, env, reader, phase)
                out["stage"] = phase + ".browser"
                wiki_follow_probe.probe(out, reader, path, ids, phase)
            pid = proc.pid
        ledger.require(proc.poll() is not None, "process not stopped")
    git = out["git"]
    ledger.require(
        git["original"]["head"] != git["moved"]["head"] and git["moved"] == git["restarted"],
        "wiki drift",
    )


def run(args, out):
    preflight(args, out)
    binary = args.binary.resolve(strict=True)
    os.environ.update(NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
    with tempfile.TemporaryDirectory(prefix="wiki-") as raw, chdir(raw):
        root = Path(raw)
        ledger.require(shutil.disk_usage(root).free >= 700 * 1024**2, "insufficient space")
        env = {
            k: os.environ[k]
            for k in ("PATH", "PGSHAREDIR", "NO_PROXY", "no_proxy")
            if k in os.environ
        }
        env.update(
            HOME=raw,
            TMPDIR=raw,
            TZ="UTC",
            LC_ALL="C",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_TERMINAL_PROMPT="0",
            FORGE_GRAVATAR_ENABLED="false",
        )
        out["stage"] = "cluster"
        with browser.smoke.cluster(root, env) as db:
            env["DATABASE_URL"] = db
            exercise(root, env, binary, out)
    out.update(stage="finished", differences=wiki.differences(out["steps"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("scope", "ce-source", "binary", "out"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--binary-sha256", required=True)
    parser.add_argument("--source-sha", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    for protected in (ledger.ROOT, args.scope, args.ce_source):
        ledger.require(
            not args.out.resolve().is_relative_to(protected.resolve()), "unsafe report destination"
        )
    out = dict(
        mode="local-wiki-follow",
        stage="preflight",
        steps=[],
        git={},
        paired=False,
        component_votes=0,
        behavioral_passes=0,
        blocked_legs=list(ledger.LEGS),
    )
    with args.out.open("xb") as stream:
        try:
            run(args, out)
            status = int(bool(out["differences"]))
        except Exception as exc:
            out["lab_error"] = type(exc).__name__
            status = 2
        stream.write(ledger.encode(out))
    print(out["stage"], len(out["steps"]), out.get("differences", out.get("lab_error")))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
