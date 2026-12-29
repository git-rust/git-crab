"""F04. Compare two disposable fast-forward targets through the same grant changes."""
from contextlib import contextmanager
from pathlib import Path
import tempfile

import fixtures
import fixtures_push as push
import git_ops
import ledger

NAMES = {"control": "f04-control", "protected": "f04-guard"}
LEVEL = fixtures.LEVELS["maintainer"]


def expected(level):
    row = {}
    for key in NAMES:
        allowed = bool(level and level >= (LEVEL if key == "protected" else fixtures.LEVELS["developer"]))
        if not level:
            outcome = "hidden"
        elif level < fixtures.LEVELS["developer"]:
            outcome = "forbidden"
        else:
            outcome = "forward" if allowed else "protected"
        row[key+"_read"] = 200 if level else 404
        row[key+"_allowed"] = allowed if level else None
        row[key+"_push"] = outcome
        row[key+"_advanced"] = allowed
    return row


def validate(row):
    for key in NAMES:
        status = row[key+"_read"]
        allowed = row[key+"_allowed"]
        ledger.require(type(status) is int and status in (200, 404) and
                       (type(allowed) is bool if status == 200 else allowed is None), "invalid branch read")
        ledger.require(row[key+"_push"] in ("hidden", "forbidden", "forward", "protected")
                       and type(row[key+"_advanced"]) is bool, "invalid fast-forward evidence")


def classify(result, url, refspec, old, tip):
    if result.returncode == 128:
        return push.classify(result, url, refspec)
    lines = result.stdout.decode("ascii").splitlines()
    fixtures.require(len(lines) == 3 and lines[0] == "To " + url and lines[2] == "Done",
                     "missing push result")
    parts = lines[1].split("\t")
    fixtures.require(len(parts) == 3 and parts[1] == refspec, "wrong fast-forward ref")
    flag, _, detail = parts
    if result.returncode == 1 and flag == "!" and detail == "[remote rejected] (pre-receive hook declined)":
        fixtures.require(b"protected branch requires a merge request" in result.stderr,
                         "unrelated hook rejection")
        return "protected"
    left, separator, right = detail.partition("..")
    fixtures.require(result.returncode == 0 and flag == " " and separator and len(left) >= 7 and len(right) >= 7
                     and old.startswith(left) and tip.startswith(right), "unconfirmed fast-forward")
    return "forward"


def check_rule(rule):
    fixtures.require(isinstance(rule, dict) and rule.get("name") == NAMES["protected"]
                     and rule.get("allow_force_push") is False, "unexpected branch rule")
    for kind in ("push", "merge"):
        levels = rule.get(kind + "_access_levels")
        fixtures.require(isinstance(levels, list) and len(levels) == 1 and isinstance(levels[0], dict)
                         and type(levels[0].get("access_level")) is int and levels[0]["access_level"] == LEVEL
                         and levels[0].get("deploy_key_id") is None, "unexpected branch permission")


def check_branch(row, name, tip):
    fixtures.require(isinstance(row, dict) and row.get("name") == name
                     and row.get("protected") is (name == NAMES["protected"])
                     and isinstance(row.get("commit"), dict) and row["commit"].get("id") == tip,
                     "wrong protected branch readback")


@contextmanager
def handoff(tenant):
    with tempfile.TemporaryDirectory(prefix="f04-refs-") as raw:
        root = Path(raw)
        session = push.Session(tenant, root)
        url = session.urls["private"]
        branches = tenant.project + "/repository/branches"
        rules = tenant.project + "/protected_branches"
        rule = rules + "/" + NAMES["protected"]
        tips = session.original.copy()

        def verify():
            fixtures.require(session.heads("private") == tips and session.heads("personal") == session.original,
                             "unexpected private or fork heads")

        verify()
        tenant.request("owner", "GET", rule, status=404)
        fetch = session.remote("owner", "fetch", "--no-tags", "--no-write-fetch-head", url,
                               "refs/heads/point-000:refs/heads/base")
        first = session.original["point-000"]
        fixtures.require(fetch.returncode == 0 and git_ops._local(root, session.env, "rev-parse", "refs/heads/base")
                         == (first + "\n").encode(), "unexpected starting commit")
        for name in NAMES.values():
            tenant.request("owner", "POST", branches, dict(branch=name, ref=first), status=201)
            tips[name] = first
        policy = dict(name=NAMES["protected"], push_access_level=LEVEL, merge_access_level=LEVEL, allow_force_push=False)
        check_rule(tenant.request("owner", "POST", rules, policy, status=201))
        verify()

        def observe(phase):
            check_rule(tenant.request("owner", "GET", rule))
            verify()
            row = {}
            for key, name in NAMES.items():
                old = tips[name]
                path = branches + "/" + name
                status, branch = tenant._exchange("outsider", "GET", path)
                if status == 200:
                    check_branch(branch, name, old)
                else:
                    fixtures.require(status == 404 and isinstance(branch, dict) and branch.keys() == {"message"}
                                     and isinstance(branch["message"], str) and branch["message"].strip(),
                                     "unexpected protected branch denial")
                row[key+"_read"] = status
                row[key+"_allowed"] = branch.get("can_push") if status == 200 else None
                # A rejected commit must never become the parent of a later authorized push.
                message = f"F04 {tenant.side} {name} {phase} [skip ci]"
                tip = git_ops._local(root, session.env, "commit-tree", old+"^{tree}", "-p", old,
                                     "-m", message).decode("ascii").strip()
                fixtures.require(fixtures.git_oid(tip) and tip not in tips.values(), "invalid child commit")
                spec = tip + ":refs/heads/" + name
                result = session.remote("outsider", "push", "--porcelain", url, spec)
                row[key+"_push"] = classify(result, url, spec, old, tip)
                actual = session.heads("private")
                fixtures.require(actual == tips or actual == tips | {name: tip}, "unexpected push effect")
                row[key+"_advanced"] = actual[name] == tip
                tips[name] = actual[name]
                check_branch(tenant.request("owner", "GET", path), name, tips[name])
                fixtures.require(session.heads("personal") == session.original, "changed fork after push")
            return row

        yield observe
        verify()
        check_rule(tenant.request("owner", "GET", rule))
        tenant.request("owner", "DELETE", rule, status=204, shape=None)
        tenant.request("owner", "GET", rule, status=404)
        for name in NAMES.values():
            tenant.request("owner", "DELETE", branches + "/" + name, status=204, shape=None)
            del tips[name]
        verify()
