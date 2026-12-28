"""Compare verified HTTP outcomes. Historical observations never replace new evidence."""

from collections import Counter

import ledger
import scoring

CONTEXT = (
    "ce_sha",
    "image_sha256",
    "driver_sha",
    "runtime",
    "clock",
    "fixture_seed",
    "fixture_sha256",
    "config_sha256",
    "machine_sha256",
)
COLUMNS = (
    "key",
    "transition",
    "historical",
    "current",
    "previous_definition",
    "current_definition",
)


def index(run, profile, rules, report, anchors, receipt):
    by_name = {case["case_id"]: case for case in profile}
    rows = {}
    for row in report["outcomes"]:
        key = "key-" + scoring.digest(row["key"])
        ledger.require(key not in rows, "duplicate history key")
        definition = [
            [by_name[name], rules[name], sorted(anchors[name])]
            for name in sorted(row["cases"])
        ]
        rows[key] = dict(status=row["status"], definition=scoring.digest(definition))
    return dict(
        receipt=receipt,
        run=run["run_id"],
        gitcrab_sha=run["gitcrab_sha"],
        binary_sha256=run["binary_sha256"],
        lock_sha256=report["lock_sha256"],
        context=scoring.digest([run[field] for field in CONTEXT]),
        provisional=report["provisional"],
        rows=rows,
    )


def transition(old, new, comparable):
    if old is None:
        return "added"
    if new is None:
        return "removed"
    if old["definition"] != new["definition"]:
        return "changed_scope"
    if not comparable:
        return "incomparable"
    a, b = old["status"], new["status"]
    if "unresolved" in (a, b):
        return "inconclusive"
    if a == b:
        return "still_matching" if a == "match" else "still_different"
    return "regressed" if a == "match" else "resolved"


def compare(previous, current):
    ledger.require(
        previous["run"] != current["run"] and previous["receipt"] != current["receipt"],
        "same run reused as a baseline",
    )
    comparable = (
        previous["context"] == current["context"]
        and not previous["provisional"]
        and not current["provisional"]
    )
    rows = []
    changes = Counter()
    for key in sorted(previous["rows"].keys() | current["rows"].keys()):
        old, new = previous["rows"].get(key), current["rows"].get(key)
        status = transition(old, new, comparable)
        changes[status] += 1
        rows.append(
            [
                key,
                status,
                old["status"] if old else "absent",
                new["status"] if new else "absent",
                old["definition"] if old else "",
                new["definition"] if new else "",
            ]
        )
    # Even a new all-green scope needs review if it dropped an old requirement.
    ready = comparable and bool(rows) and set(changes) <= {"still_matching", "resolved"}
    result = {
        k: previous[k]
        for k in ("receipt", "gitcrab_sha", "binary_sha256", "lock_sha256")
    }
    result.update(
        historical=True,
        comparable_context=comparable,
        counts=dict(sorted(changes.items())),
        unchanged_scope_pass=ready,
    )
    return result, rows


def markdown(data):
    lines = [
        "",
        "## Historical HTTP comparison",
        "",
        f"Previous GitCrab revision `{data['gitcrab_sha']}`, receipt `{data['receipt']}`.",
        "Earlier observations have no weight in this run. See history.csv for individual keys.",
        "",
        "| Transition | Count |",
        "| --- | ---: |",
    ]
    lines.extend(f"| {key} | {value} |" for key, value in data["counts"].items())
    return ("\n".join(lines) + "\n").encode()
