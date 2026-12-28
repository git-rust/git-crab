"""Compare keyboard navigation to stored identities, including a different real issue."""

import re
import journey_browser as ui
import ledger

PLAN = {
    "merged": [("owner", "desktop"), ("developer", "mobile")],
    "reloaded": [("developer", "desktop"), ("owner", "mobile")],
}
ACTIONS = ("mr", "enter", "reload", "back")
TAB_LIMIT = 180


def selectors():
    return [
        f"{stage}.{actor}.{action}"
        for stage, roles in PLAN.items()
        for actor, _ in roles
        for action in ACTIONS
    ]


def issue_iid(url, base, path):
    prefix = base + path.rsplit("/", 1)[0] + "/"
    tail = url.removeprefix(prefix)
    if url.startswith(prefix) and re.fullmatch("[1-9][0-9]{0,9}", tail):
        return int(tail)
    return None


def same_item(data, target):
    return isinstance(data, dict) and all(
        type(data.get(k)) is int and data[k] == target[k] for k in ("project_id", "id", "iid")
    )


def differences(row):
    stage, actor, action = row["selector"].split(".")
    ledger.require(
        row["role"] == actor
        and row["viewport"] == dict(PLAN[stage])[actor]
        and row["authorized"] is True
        and type(row["api"]) is int
        and (type(row["status"]) is int or (action == "back" and row["status"] is None)),
        "changed keyboard client",
    )
    if action == "back":
        # A same-document traversal may have no network response. Require actual
        # restored history, screen, session and identity rather than invent a 200.
        start, before, after = row["history"]
        entries = row["entries"]
        ledger.require(
            all(type(n) is int and 0 <= n < len(entries) for n in (start, before, after))
            and entries[start] == "mr"
            and entries[before] == "issue"
            and row["history_advanced"] is (before > start)
            and row["history_restored"] is (after == start),
            "inconsistent history",
        )
        checks = {
            "focused",
            "in_view",
            "history_advanced",
            "history_restored",
            "identity",
            "rest_identity",
            "content",
            "route",
            "dom_reference",
            "title_link",
            "asset",
        }
        issues = [key for key in checks if row[key] is not True]
        if row["api"] != 200:
            issues.append("api")
        if row["status"] not in (None, 200):
            issues.append("status")
        if row["errors"] != 0:
            issues.append("errors")
        return sorted(issues)
    issues = ui.differences(row)
    checks = {"title_link", "rest_identity"}
    if action == "mr":
        checks.update({"focused", "in_view"})
        for key in ("dom_reference", "ssr_reference"):
            ledger.require(type(row[key]) is bool, "missing MR evidence")
        checks.add("enter")
        if type(row["tabs"]) is not int or not 1 <= row["tabs"] <= TAB_LIMIT:
            issues.append("tabs")
    else:
        checks.add("active_target")
        if type(row["active_status"]) is not int or row["active_status"] != 200:
            issues.append("active_status")
    return sorted(issues + [key for key in checks if row[key] is not True])


def assess(rows, control):
    ledger.require([row["selector"] for row in rows] == selectors(), "incomplete keyboard timeline")
    detected = differences(control)
    ledger.require(
        control["selector"] == "reloaded.developer.enter"
        and set(detected) == {"active_target", "content", "identity", "route", "title_link"},
        "wrong issue control did not isolate the handoff",
    )
    failures = {}
    for row in rows:
        errors = differences(row)
        if errors:
            failures[row["selector"]] = errors
    return dict(
        observed=len(rows) - len(failures),
        different=failures,
        component_votes=0,
        control=dict(
            status=control["status"],
            api=control["api"],
            active_status=control["active_status"],
            detected=detected,
        ),
    )
