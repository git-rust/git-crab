"""W06. Compare live and version-pinned REST reads of a moved, then deleted wiki article."""

import argparse
from contextlib import chdir
from dataclasses import dataclass
import http.client
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from urllib.parse import quote

import ce_sources
import ledger
import wiki_follow as wiki


SOURCES = {
    "lib/api/wikis.rb": "70cdb6229a03381c04cb41943fc390d35f19633e2247e6be66e3f9867e96b986",
    "lib/api/helpers/wikis_helpers.rb": "32391b4e38afd29e136bc032adc45bf5a1e02e8969df32162d7fbd40edfe87f9",
    "app/models/wiki.rb": "1458473aeaf17bd7edce502dae958e04645bb1e57e7169b0f12764edf2de2527",
}
ROLES = ("owner", "reporter")
PHASES = ("original", "moved", "deleted")
ARTICLES = {"old": wiki.OLD, "new": wiki.NEW, "control": wiki.OTHER, "missing": "Unknown/Not-Here"}


@dataclass(frozen=True)
class Case:
    key: str
    role: str
    slug: str
    version: str | None
    status: int
    method: str = "GET"

    def binding(self):
        return dict(
            selector=self.key,
            role=self.role,
            route=self.method + " /projects/:id/wikis/:slug",
            slug=self.slug,
            version=self.version,
            expected=self.status,
        )


def phase_cases(phase, heads):
    if phase == "deleted":
        yield Case("delete.owner.new", "owner", wiki.NEW, None, 204, "DELETE")
    states = ("live",) if phase == "original" else ("live", *PHASES[: PHASES.index(phase) + 1])
    for role in ROLES:
        for label, slug in ARTICLES.items():
            for at in states if label in ("old", "new") else ("live",):
                state = phase if at == "live" else at
                desired = {"original": wiki.OLD, "moved": wiki.NEW, "deleted": None}[state]
                code = 200 if slug in (desired, wiki.OTHER) else 404
                yield Case(
                    f"{phase}.{role}.{label}.{at}",
                    role,
                    slug,
                    None if at == "live" else heads[at],
                    code,
                )


def plan(heads):
    ledger.fields(heads, PHASES)
    for digest in heads.values():
        ledger.hexadecimal(digest, 40)
    ledger.require(len(set(heads.values())) == 3, "repeated wiki commit")
    for phase in PHASES:
        yield from phase_cases(phase, heads)


def observation(case, status, data, ids):
    result = case.binding() | {"status": status}
    checks = {"status": status == case.status}
    if status == 200:
        slug = data.get("slug")
        ident = data.get("wiki_page_meta_id")
        text = data.get("content")
        result.update(
            returned_slug=slug if slug in ARTICLES.values() else None,
            page_id=ident if type(ident) is int else None,
            matches_old=text == wiki.body(wiki.OLD, False),
            matches_new=text == wiki.body(wiki.NEW, True),
        )
        if case.status == 200:
            checks.update(
                identity=type(ident) is int and ident == ids[case.slug],
                slug=slug == case.slug,
                content=text == wiki.body(case.slug, case.slug != wiki.OLD),
                format=data.get("format") == "markdown",
            )
    return result | {"failures": [k for k, v in checks.items() if not v]}


def differences(rows, heads):
    cases = list(plan(heads))
    ledger.require(len(rows) == len(cases), "incomplete history")
    for row, case in zip(rows, cases, strict=True):
        ledger.require(case.binding().items() <= row.items(), "wrong history binding")
    return [row["selector"] for row in rows if row["failures"]]


def request(person, path, case):
    match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})", person["base"])
    ledger.require(
        match
        and 1024 <= int(match[1]) <= 65535
        and re.fullmatch(r"/projects/[1-9][0-9]*/wikis", path),
        "invalid disposable endpoint",
    )
    target = "/api/v4" + path + "/" + quote(case.slug, safe="")
    if case.version is not None:
        ledger.hexadecimal(case.version, 40)
        target += "?version=" + case.version
    connection = http.client.HTTPConnection("127.0.0.1", int(match[1]), timeout=20)
    try:
        connection.request(case.method, target, headers={"PRIVATE-TOKEN": person["token"]})
        response = connection.getresponse()
        raw = response.read(65537)
        ledger.require(len(raw) <= 65536, "large wiki response")
        return response.status, ledger.decode(raw) if response.status == 200 else {}
    finally:
        connection.close()


def after_delete(driver, root, env, reader):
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
    files = git(env, "ls-tree", "-r", "--name-only", head, cwd=clone).stdout.decode().splitlines()
    ledger.require(
        sorted(f for f in files if f.endswith(".md"))
        == sorted([wiki.OTHER + ".md", wiki.HOME + ".md"]),
        "wrong wiki tree after deletion",
    )
    return head


def exercise(driver, root, env, people, out):
    owner, reader = people["owner"], people["reporter"]
    path, ids, uid = driver.seed(owner, reader)
    out["page_ids"] = ids
    members = driver.browser.fixture.api(owner, path.removesuffix("/wikis") + "/members/all")
    ledger.require([m["access_level"] for m in members if m["id"] == uid] == [20], "wrong reader")
    heads = out["heads"]
    for phase in PHASES:
        out["stage"] = phase
        if phase == "moved":
            ids[wiki.NEW] = driver.save(owner, path, wiki.NEW, True)
            home = driver.save(owner, path, wiki.HOME, True)
            ledger.require(
                ids[wiki.NEW] == ids[wiki.OLD] and home == ids[wiki.HOME], "page ID drift"
            )
        if phase != "deleted":
            heads[phase] = driver.git_read(root, env, reader, phase)["head"]
        for case in phase_cases(phase, heads):
            out["stage"] = case.key
            status, data = request(people[case.role], path, case)
            row = observation(case, status, data, ids)
            out["steps"].append(row)
            if case.method == "DELETE":
                ledger.require(status == 204, "delete failed")
                heads[phase] = after_delete(driver, root, env, reader)
    out["differences"] = differences(out["steps"], heads)


def run(args, out, scenario=exercise, sources=SOURCES):
    # Load the same private fixture as the browser diagnostic only for live runs.
    import wiki_follow_local as driver

    metadata = {}
    driver.preflight(args, metadata)
    for key in (
        "ce_version",
        "ce_sha",
        "binary_sha256",
        "source_sha_declared",
        "driver_sha",
        "driver_dirty",
        "scope_approved",
        "scope_gitcrab_sha",
        "plan_sha256",
    ):
        out[key] = metadata[key]
    for path, digest in sources.items():
        raw = subprocess.check_output(
            [*ce_sources.git(args.ce_source), "show", ledger.CE + ":" + path]
        )
        ledger.require(ledger.digest(raw) == digest, "CE source drift")
    out["ce_sources"] = sources
    binary = args.binary.resolve(strict=True)
    os.environ.update(NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
    with tempfile.TemporaryDirectory(prefix="wiki-api-") as raw, chdir(raw):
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
        with driver.browser.smoke.cluster(root, env) as db:
            env["DATABASE_URL"] = db
            people = {
                "owner": driver.user(env, binary, "wikiowner"),
                "reporter": driver.user(env, binary, "wikireader"),
            }
            with driver.browser.smoke.application(root, env, with_process=True, binary=binary) as (
                base,
                proc,
            ):
                ledger.require(
                    driver.browser.digest(f"/proc/{proc.pid}/exe") == args.binary_sha256,
                    "wrong server",
                )
                for person in people.values():
                    person["base"] = base
                out["stage"] = "seed"
                scenario(driver, root, env, people, out)
    out["stage"] = "finished"


def main(*, scenario=exercise, sources=SOURCES, mode="local-wiki-versions", description=__doc__):
    parser = argparse.ArgumentParser(description=description, allow_abbrev=False)
    for name in ("scope", "ce-source", "binary", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--binary-sha256", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    for protected in (ledger.ROOT, args.scope, args.ce_source):
        ledger.require(
            not args.out.resolve().is_relative_to(protected.resolve()), "unsafe report destination"
        )
    out = dict(
        mode=mode,
        domain="W06",
        paired=False,
        behavioral_passes=0,
        component_votes=0,
        blocked_legs=list(ledger.LEGS),
        stage="pins",
        steps=[],
        heads={},
    )
    with args.out.open("xb") as stream:
        try:
            run(args, out, scenario, sources)
            status = int(bool(out["differences"]))
        except Exception as exc:
            out["lab_error"] = type(exc).__name__
            status = 2
        stream.write(ledger.encode(out))
    print(out["stage"], len(out["steps"]), out.get("differences", out.get("lab_error")))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
