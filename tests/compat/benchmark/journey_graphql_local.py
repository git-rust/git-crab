"""Fresh wire GraphQL reads on the same R00 GitCrab existing fixture."""

import argparse
import http.client
import os
from pathlib import Path
import re
import signal
import sys
from urllib.parse import urlsplit

import contributor as c
import contributor_local as lab
import journey_graphql as q
import ledger

LIMIT = 128 * 1024


def send(origin, token, payload):
    ledger.require(
        re.fullmatch(r"http://127\.0\.0\.1:[1-9]\d{0,4}", origin) and token, "nonlocal listener"
    )
    conn = http.client.HTTPConnection("127.0.0.1", urlsplit(origin).port, timeout=12)
    try:
        conn.request(
            "POST",
            "/api/graphql",
            payload,
            {"Content-Type": "application/json", "Authorization": "Bearer " + token},
        )
        response = conn.getresponse()
        raw = response.read(LIMIT + 1)
        ledger.require(len(raw) <= LIMIT, "large response")
        try:
            body = ledger.decode(raw)
        except ValueError:
            body = None
        return response.status, response.getheader("Content-Type"), body
    finally:
        conn.close()


def observer(queries, report):
    def observe(label, journey, origin, tokens, proc, root):
        ledger.require(label in q.LABELS and Path.cwd() == root, "not the expected contributor lab")
        for actor in (c.OWNER, c.DEV):
            for name in q.DOCS:
                ledger.require(proc.poll() is None, "server stopped")
                params = q.variables(name, journey, label, actor, report["fault"])
                payload = ledger.encode(
                    dict(operationName=name, query=queries[name], variables=params)
                )
                status, media, body = send(origin, tokens[actor], payload)
                issues = q.compare(journey, label, actor, name, status, media, body)
                report["steps"].append(
                    dict(
                        selector=f"{label}.{actor}.{name}",
                        operation=name,
                        role=actor,
                        status=status,
                        request_sha256=ledger.digest(payload),
                        differences=issues,
                        roots=["Query.currentUser"]
                        if name == "currentUser"
                        else ["Query.project"]
                        if name == "mergeRequestId"
                        else ["Query.currentUser", "Query.project"],
                        supplemental=name == "R00Project",
                    )
                )

    return observe


def summarize(report):
    rows = report["steps"]
    q.complete([row["selector"] for row in rows])
    report["different"] = [row["selector"] for row in rows if row["differences"]]
    report["observed"] = len(rows) - len(report["different"])


def apply_outcome(result):
    report = result["graphql"]
    ledger.require(
        result["outcome"] == "local_match" and result["stage"] == "finished",
        "incomplete contributor",
    )
    result["remaining"].remove("GraphQL")
    result["remaining"].append("GraphQL_other_documents_and_roles")
    if report["different"]:
        first = next(row for row in report["steps"] if row["differences"])
        owner = first["differences"][0].split(".", 1)[0]
        result.update(outcome="difference", failure=dict(owner=owner, step=first["selector"]))


def finish(result):
    summarize(result["graphql"])
    apply_outcome(result)


def run(args, result):
    result["stage"] = "graphql_sources"
    queries, report = q.documents(args.scope, args.ce_source)
    report.update(fault=args.fault, steps=[], component_votes=0)
    result["graphql"] = report
    lab.run(args, result, observer=observer(queries, report))
    finish(result)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("scope", "ce-source", "binary", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("source-sha", "binary-sha256"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--lfs", action="store_true")
    parser.add_argument("--fault", choices=("none", "wrong-issue"), default="none")
    args = parser.parse_args()
    if (
        args.out.exists()
        or args.out.is_symlink()
        or any(
            args.out.resolve().is_relative_to(root.resolve())
            for root in (ledger.ROOT, args.scope, args.ce_source)
        )
        or any(k in os.environ for k in ("BASE_URL", "DATABASE_URL", "FORGE_REPOS"))
    ):
        parser.error("use an isolated process and fresh output outside source trees")
    os.umask(0o077)
    signal.signal(signal.SIGTERM, lab.interrupt)
    # A deliberate fault only changes one GraphQL variable. REST must remain healthy.
    result = c.start("none")
    result.update(mode="composed_graphql", outcome="blocked")
    with args.out.open("xb") as file:
        try:
            run(args, result)
        except c.Handoff as exc:
            result.update(outcome="difference", failure=dict(owner=exc.owner, step=exc.step))
        except lab.t05.Difference as exc:
            result.update(outcome="difference", failure=dict(owner="W03", step=str(exc)))
        except (Exception, KeyboardInterrupt) as exc:
            result.update(outcome="blocked", lab_error=type(exc).__name__)
        result["requested_routes"] = sorted({row["route"] for row in result["steps"]})
        file.write(ledger.encode(result))
    print("R00 GraphQL", result["stage"], result["outcome"], "paired legs blocked")
    return {"local_match": 0, "difference": 1, "blocked": 2}[result["outcome"]]


if __name__ == "__main__":
    sys.exit(main())
