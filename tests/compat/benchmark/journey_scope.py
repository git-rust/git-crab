"""Audit recorded REST calls on the private R00 path independently of component votes."""

import argparse
from collections import Counter
import os
from pathlib import Path
import subprocess
import tempfile

import ce_sources
import contributor as c
import coverage_audit as audit
import journey_browser as ui
import ledger
import reviews
import selector_inventory as index
import selector_inventory_formats as adapters

# Exact registered templates, including the different IID names on discussions.
ROUTES = {
    "self": ("W01", "GET /user"),
    "project": ("W02", "POST /projects"),
    "grant": ("W02", "POST " + c.BASE + "/members"),
    "membership": ("W02", "GET " + c.MEMBER),
    "private_project": ("W02", "GET " + c.BASE),
    "decoy": ("W04", "POST " + c.ISSUES),
    "target": ("W04", "POST " + c.ISSUES),
    "branch": ("W03", "GET " + c.BRANCH),
    "open": ("W05", "POST " + reviews.ROOT),
    "issue": ("W04", "GET " + c.ISSUE),
    "review": ("W05", "GET " + reviews.MR),
    "related_issues": ("W05", "GET " + reviews.MR + "/related_issues"),
    "related_mrs": ("W04", "GET " + c.ISSUE + "/related_merge_requests"),
    "unrelated_mrs": ("W04", "GET " + c.ISSUE + "/related_merge_requests"),
    "comment": ("W05", "POST " + reviews.THREADS),
    "reply": ("W05", "POST " + reviews.THREAD + "/notes"),
    "discussion": ("W05", "GET " + reviews.THREAD),
    "resolve": ("W05", "PUT " + reviews.THREAD),
    "merge": ("W05", "PUT " + reviews.MR + "/merge"),
    "remove": ("W02", "DELETE " + c.MEMBER),
    "removed": ("W02", "GET " + c.MEMBER),
    "denied_project": ("W02", "GET " + c.BASE),
    "denied_issue": ("W04", "GET " + c.ISSUE),
    "denied_review": ("W05", "GET " + reviews.MR),
}
READS = {
    "file": "GET " + c.BASE + "/repository/files/:file_path",
    "issue": "GET " + c.ISSUE,
    "mr": "GET " + reviews.MR,
}


def core(data):
    ledger.require("ci" not in data and "commit_reads" not in data, "coordinator calls need a separate scope")
    # Reuse the driver's exact timeline, status, Git and restart checks on a copy.
    try:
        c.finish(data.copy())
    except c.Handoff as exc:
        raise ValueError("incomplete or inconsistent contributor trace") from exc
    parsed = adapters.direct(data)
    ledger.require(
        data["requested_routes"] == sorted({item["id"] for item in parsed["steps"]}),
        "unobserved declaration",
    )
    for row in data["steps"]:
        ledger.fields(row, ("role", "route", "owner", "selector", "status"))
        selector = row["selector"]
        name = selector.split(".")[1]
        developer = (
            name.startswith("denied_")
            or name in {"decoy", "target", "open", "reply"}
            or selector
            in {"initial.self.2", "initial.private_project.7", "restart.private_project.33"}
        )
        ledger.require(
            (row["owner"], row["route"]) == ROUTES[name]
            and row["role"] == (c.DEV if developer else c.OWNER),
            "contributor role, verb or template changed",
        )
        yield observation(row, row["route"], row["status"], "core", name == "removed")


def observation(row, route, status, client, removed=False):
    return dict(
        kind="rest",
        id=route,
        http_status=status,
        client=client,
        selector=row["selector"],
        role=row["role"],
        response="member_absent" if removed else "access_denied" if status == 404 else "success",
        binding="logged" if client == "core" else "driver",
    )


def browser(report, lock):
    ledger.require(
        report["ce_version"] == ce_sources.VERSION
        and report["plan_sha256"] == lock["plan_sha256"]
        and report["scope_gitcrab_sha"] == lock["gitcrab_sha"]
        and report["scope_approved"] is lock["approved"]
        and type(report["component_votes"]) is int
        and report["component_votes"] == 0,
        "different browser scope",
    )
    control = report["control"]
    ledger.fields(control, ("status", "api", "detected"))
    ledger.require(
        type(control["status"]) is type(control["api"]) is int
        and control["status"] == control["api"] == 200
        and {"route", "identity"} <= set(control["detected"]),
        "missing decoy control",
    )
    rows = report["steps"]
    ledger.require(
        [row["selector"] for row in rows] == ui.selectors(), "incomplete browser timeline"
    )
    different = []
    for row in rows:
        stage, role, case, _ = row["selector"].split(".")
        allowed = not (stage.startswith("after_") and role == c.DEV)
        fields = set(
            "selector role state viewport authorized api status errors differences route".split()
        )
        if allowed:
            fields.update({"asset", "identity", "scripts", "content"})
            if case != "file":
                fields.update({"rest_identity", "title_link"})
            if case == "mr":
                fields.update({"ssr_links", "dom_links", "ssr_reference", "dom_reference"})
        else:
            fields.add("private_content")
        ledger.require(
            row.keys() - {"loader_timeout"} == fields
            and row["role"] == role
            and row["state"] == ui.STATES[case]
            and row["viewport"] == dict(ui.SCHEDULE[stage])[role]
            and row["authorized"] is allowed
            and type(row["api"]) is int
            and row["api"] == (200 if allowed else 404)
            and row["differences"] == ui.differences(row),
            "browser identity, scope or REST response changed",
        )
        if row["differences"]:
            different.append(row["selector"])
        # status is the page response. Only api records the independent REST read.
        yield observation(row, READS[case], row["api"], "browser")
    ledger.require(
        report["different"] == different and report["observed"] == len(rows) - len(different),
        "browser diagnostic mismatch",
    )


def counts(rows):
    return dict(
        keys=sorted({r["id"] for r in rows}), responses=Counter(r["response"] for r in rows)
    )


def summarize(data, routes, lock, source, binary, baseline):
    ledger.hexadecimal(source, 40)
    ledger.hexadecimal(binary)
    ledger.hexadecimal(data["graph_sha256"])
    mode = data["mode"]
    ledger.require(
        data["fault"] == "none"
        and mode in ("composed_browser", "composed_contributor")
        and ("browser" in data) == (mode == "composed_browser")
        and type(data["component_votes"]) is int
        and data["component_votes"] == 0
        and "lab_error" not in data,
        "not a finished journey",
    )
    pins = index.pins("contributor", {k: v for k, v in data.items() if k != "fault"})
    audit.real_transport({k: v for k, v in data.items() if k != "browser"})
    main = list(core(data))
    reads = []
    different = []
    if "browser" in data:
        report = data["browser"]
        audit.real_transport({k: v for k, v in report.items() if k != "control"})
        reads = list(browser(report, lock))
        different = report["different"]
    expected = dict(owner="T04", step=different[0]) if different else None
    ledger.require(
        data["outcome"] == ("difference" if different else "local_match")
        and data.get("failure") == expected,
        "unexpected diagnostic outcome",
    )
    rows = main + reads
    for row in rows:
        ledger.require(row["id"] in routes, "unregistered journey template")
        row["domain"] = routes[row["id"]]
    all_keys = {r["id"] for r in rows}
    current = (pins["source_sha_declared"], pins["binary_sha256"]) == (source, binary)
    live = all_keys if current else set()
    comparison = None
    if baseline is not None:
        ledger.require(baseline <= routes.keys(), "unknown baseline keys")
        comparison = dict(
            baseline_count=len(baseline),
            overlap=sorted(baseline & live),
            journey_only=sorted(live - baseline),
            union_count=len(baseline | live),
        )
    positive = {r["id"] for r in rows if r["response"] == "success"}
    denied = {r["id"] for r in rows if r["response"] == "access_denied"}
    return dict(
        **pins,
        ce_sha=ledger.CE,
        ce_version=ce_sources.VERSION,
        plan_sha256=lock["plan_sha256"],
        scope_gitcrab_sha=lock["gitcrab_sha"],
        scope_approved=lock["approved"],
        rest_inventory=len(routes),
        requested_source_sha=source,
        requested_binary_sha256=binary,
        current=current,
        current_keys=sorted(live),
        historical_keys=sorted(all_keys - live),
        core=counts(main),
        browser=counts(reads),
        success_and_denial=sorted(positive & denied),
        clients_both=sorted({r["id"] for r in main} & {r["id"] for r in reads}),
        comparison=comparison,
        observations=rows,
        outcome=data["outcome"],
        browser_differences=different,
        component_votes=0,
        behavioral_passes=0,
        paired=False,
        blocked_legs=list(ledger.LEGS),
    )


# Review the request builders against these Git objects before extending this list.
CORE = "3ce6f3f7befdd431d756a17ed111c0a789ec878b"
OBSERVER = "f5ee3046c41676d64019afd5fe01bd9b2d1a3cb4"
TAG_READBACK = "c2029a84f6a936c697e4c5acaf56c43c2ff0318d"
BROWSER = "fead86634f0238120443c1376d352b56c2197446"
UNIFORM_VIEWS = "505451859b3648675f8593c3798dcc458b3b4557"
# The default and browser paths keep the same API builders. Neither
# includes the opt-in publication and coordinator schedule.
OPTIONAL_CI = "5101acd64ea4a673edf3c7cf50eab58cb8947f94"
RETAINED = "e4b2ec4c6d3c9500dc8fc72fa5bd93658ae9ba9c"
COMMIT_READS = "51a53a53229b83a73c0df1ceb58dce9f8c9750f1"
REVIEWED = {
    "contributor.py": {
        "d308025b436fb943b5a4dc5a82e73bd39bf816d8c97a3af39d380e6631504d2b": RETAINED,
        "70eaa67bb69fccb57a78db3c3db24f2609bcc40255ecb7828287a16a94a013a9": OPTIONAL_CI,
        "fa42c161310aa7ef21a4b622b84867f25610cdc2a52d52abe26c048769276965": CORE,
    },
    "contributor_local.py": {
        "5d237228475e10d388fa9e7c26c82fad4e2e8cfd29853eff454f5b467b7f2a6d": COMMIT_READS,
        "4f5059906e3695f02b2343c2a87802a41fb34f83bcb8830561d1bd6c0e47a1b6": RETAINED,
        "0bc9289ce1411a71757b28b0ff003c3d0bfb973534670d80bd1ae4fea03891ac": OPTIONAL_CI,
        "41486b1d11100c914d367d2bb6ac74649db3865bac9f43c7ecc25c6965f0698a": CORE,
        "599d4ad1710484fd5ea4d0fd1f7218e70ef50bf4c3578e3f8375fabe855d4558": OBSERVER,
        "9e6bd89f8bd806b494b4aa978ed3a6198b3ae0fc48696f46df1cd5719a2c4c47": TAG_READBACK,
    },
    "reviews.py": {
        "1043bffcbab5e3a03d2787bf091092eb0c55862cfbd0dc3935c2425d30ab8577": CORE,
    },
    "journey_browser.py": {
        "d5a6f2c80c8b550c14d1b9de184f246d40561e6280cea61948edc9e23fd67616": BROWSER,
        "d6fa59bec81149e10f4beef7b3c5d8f7b0a3df2dfdc2e384ea5199aefca2b90a": UNIFORM_VIEWS,
    },
    "journey_browser_local.py": {
        "189e8379a44c2cad4fbc2082b28cad4ab0a2f00ee146c8a0d164fdb1fd01364f": BROWSER,
    },
    "journey_browser_probe.py": {
        "1dc7a36a6df2252137261eef5970faaa938eb5ac55f12992645db6bd333832c1": BROWSER,
    },
}


def reviewed(name, digest, with_browser):
    anchor = REVIEWED[name].get(digest)
    ledger.require(anchor is not None, "unreviewed driver binding")
    if name == "contributor_local.py" and with_browser:
        ledger.require(anchor != CORE, "missing browser observer")
    return anchor


def verify_driver(sha, with_browser):
    # The browser envelope contains selector and API status but not a route.
    # Require exact request builders and a separately pinned copy in Git.
    ledger.hexadecimal(sha, 40)
    directory = Path(__file__).resolve().parent
    prefix = directory.relative_to(ledger.ROOT).as_posix()

    def read(revision, name):
        return subprocess.check_output(
            [
                *ce_sources.git(ledger.ROOT),
                "--no-replace-objects",
                "show",
                f"{revision}:{prefix}/{name}",
            ]
        )

    hashes = {}
    for name in REVIEWED:
        if not with_browser and name.startswith("journey_browser"):
            continue
        body = read(sha, name)
        digest = ledger.digest(body)
        anchor = reviewed(name, digest, with_browser)
        ledger.require(read(anchor, name) == body, "driver disagrees with Git anchor")
        reviewed(name, ledger.digest(ledger.read_file(directory, name)), with_browser)
        hashes[name] = dict(sha256=digest, reviewed_at=anchor)
    return hashes


def baseline_keys(args, lock):
    optional = (args.evidence, args.selectors, args.selector_receipt)
    if not any(optional):
        return None
    ledger.require(all(optional), "incomplete selector baseline")
    with tempfile.TemporaryDirectory() as temp:
        summary, clients, raw = audit.reproduce(args, Path(temp), lock)
    ledger.require(
        summary["current_source_sha"] == args.source_sha
        and summary["current_binary_sha256"] == args.binary_sha256,
        "baseline for a different build",
    )
    verified = audit.selectors(summary, clients, raw, args.source_sha, args.binary_sha256)
    return {key for (kind, key), rows in verified["live"].items() if kind == "rest" and rows}


def run(args):
    parents = [ledger.ROOT, args.scope, args.report.parent]
    parents.extend(p for p in (args.selectors, args.evidence) if p)
    ledger.require(
        not args.out.exists()
        and not args.out.is_symlink()
        and not any(args.out.resolve().is_relative_to(p.resolve()) for p in parents),
        "choose a fresh output outside inputs and project",
    )
    scope = audit.pinned(args.scope, "scope.lock.json", args.scope_receipt)
    routes, lock = index.catalog(args.scope)
    ledger.require(ledger.encode(scope) == ledger.encode(lock), "scope changed")
    data = audit.pinned(args.report.parent, args.report.name, args.report_receipt)
    result = summarize(
        data, routes, lock, args.source_sha, args.binary_sha256, baseline_keys(args, lock)
    )
    result.update(
        scope_receipt=args.scope_receipt,
        report_receipt=args.report_receipt,
        selector_receipt=args.selector_receipt,
        driver_files=verify_driver(result["driver_sha"], "browser" in data),
    )
    with args.out.open("xb") as file:
        file.write(ledger.encode(result))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("scope", "report", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("scope-receipt", "report-receipt", "source-sha", "binary-sha256"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--selectors", type=Path)
    parser.add_argument("--selector-receipt")
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        result = run(args)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
        subprocess.CalledProcessError,
    ) as exc:
        parser.error("invalid R00 evidence (" + type(exc).__name__ + ")")
    print(
        "R00 current REST IDs",
        len(result["current_keys"]),
        "historical",
        len(result["historical_keys"]),
        "behavioral passes 0",
    )


if __name__ == "__main__":
    main()
