"""Bound the six requests of the original nested-file QA example to its new project."""
import re
from urllib.parse import quote

import ledger
import rspec_repository_local as repo


def operations(slug):
    root = "/api/v4/projects"
    project = root + "/" + quote(repo.path(slug), safe="")
    file = project + "/repository/files/" + quote(repo.FILE_PATH, safe="")
    create = dict(name=slug, path=slug)
    write = dict(branch="main", commit_message="Add README.md", content="Hello world")
    return (
        ("POST", root, create, 201, create),
        ("POST", file, write, 201, dict(branch="main", file_path=repo.FILE_PATH)),
        ("GET", file + "?ref=main", None, 200, repo.FILE_RESPONSE),
        ("DELETE", file + "?branch=main&commit_message=Remove+README.md", None, 204, None),
        ("GET", project + "/repository/tree", None, 200, []),
        ("DELETE", project, None, 202, {"message": "202 Accepted"}),
    )


def projection(step, slug, expected, response):
    status, headers, raw = response
    ledger.require(type(status) is int and 100 <= status <= 599, "wrong HTTP status")
    if step == "remove":
        ledger.require(status != 204 or not raw, "unexpected delete body")
        return status, None
    ledger.require(headers.get("content-type", "").split(";")[0].strip().lower() == "application/json",
                   "unexpected response type")
    body = ledger.decode(raw)
    if step == "tree":
        return status, body if body == [] else None
    if step == "project" and status == 201:
        ledger.require(isinstance(body, dict) and type(body.get("id")) is int and body["id"] > 0
                       and body.get("path_with_namespace") == repo.path(slug)
                       and body.get("default_branch") in (None, "", "main"), "unexpected project")
    if not isinstance(body, dict):
        return status, {}
    projected = {k: body[k] for k, v in expected.items() if body.get(k) == v}
    if step == "project" and status == 201:
        projected["default_branch"] = body.get("default_branch")
    return status, projected


def dialogue(receive, send, exchange, report):
    first = receive()
    ledger.fields(first, ("id", "method", "url", "payload"))
    ledger.fields(first["payload"], ("name", "path"))
    slug = first["payload"]["path"]
    ledger.require(isinstance(slug, str) and re.fullmatch("api-basics-[0-9a-f]{16}", slug), "wrong project slug")
    for step, (method, url, payload, code, expected) in zip(repo.FILE_STEPS, operations(slug), strict=True):
        frame = first if step == "project" else receive()
        query = "&" if "?" in url else "?"
        ledger.require(frame == dict(id=repo.FILE_ID, method=method, url=url+query+"private_token=", payload=payload),
                       "unexpected QA request")
        status, body = projection(step, slug, expected, exchange(method, url, payload))
        ok = status == code and (all(body.get(k) == v for k, v in expected.items())
                                  if step == "project" else body == expected)
        change = report["change"] and step == "read"
        if change:
            ledger.require(ok, "changed control requires a matching read")
            body = dict(body, content="SGVsbG8gd29ybGQh")
        report["requests"].append(dict(step=step, method=method, status=status, matched=ok, changed=change))
        send(dict(status=status, body=body))
        if change or not ok:
            return


def check(summary, code, report):
    rows = report["requests"]
    ledger.require(rows and (not report["change"] or rows[-1]["changed"]), "missing file control")
    failed = rows[-1]["changed"] or not rows[-1]["matched"]
    if not failed:
        ledger.require(tuple(r["step"] for r in rows) == repo.FILE_STEPS, "incomplete file example")
    expected = dict(id=repo.FILE_ID, line=repo.SPECS[repo.FILE_ID][1], result="failed" if failed else "passed")
    ledger.require(summary == dict(examples=[expected]) and type(summary["examples"][0]["line"]) is int
                   and code == int(failed), "unexpected RSpec file result")
    return "difference" if failed else "local_match"
