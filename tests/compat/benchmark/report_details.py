"""Sanitized first-failure evidence for HTTP attempts in the reviewed ledger."""
from collections import Counter
import html
import re

import ledger
import oracle
import scoring

COLUMNS = ("key", "case", "owner", "role", "client", "leg", "attempt", "step", "side",
           "result", "diagnostic", "field", "path_key", "reference", "candidate", "selector")
ROLES = {"anonymous", "guest", "reporter", "planner", "developer", "maintainer", "owner", "admin", "outsider"}
REASONS = {"value", "type", "status", "fields", "missing", "extra", "length", "identity",
           "duplicate_alias", "effect_count", "origin", "transport", "fixture", "elapsed", "url",
           "timestamp", "precision", "coverage", "ledger_event", "probes", "time_order", "denial"}


def alias(value):
    return "key-" + scoring.digest(value)


def public_domain(domain):
    return domain if re.fullmatch(r"W[0-9]{2}[A-Z]?|D0[1-7]", domain) else alias(domain)


def safe(value, approved):
    return value if value in approved else alias(value)


def field(path):
    head = path.split("/", 2)
    if len(head) > 1 and head[0] == "" and head[1] in oracle.REQUIRED | {"poll"}:
        return "/" + head[1] + ("/*" if len(head) > 2 else "")
    return "unspecified" if not path else "other"


class Capture:
    """Observe the comparator used by scoring, including invalid controls."""

    def __init__(self):
        self.by_attempt = {}

    def compare(self, observations, policy, *, leg, attempt):
        result = oracle.compare_events(observations, policy, leg=leg, attempt=attempt)
        if result["status"] != "match":
            key = result["case_id"], leg, attempt
            ledger.require(key not in self.by_attempt, "duplicate comparison")
            self.by_attempt[key] = result
        return result

    def rows(self, verified, report):
        run, _, profile, observations = verified
        definitions = {case["case_id"]: case for case in profile}
        outcomes = {case: alias(row["key"]) for row in report["outcomes"] for case in row["cases"]}
        artifacts = {(e["case_id"], e["leg"], e["attempt"], e["step"], e["side"]):
                     "sha256-" + ledger.digest(ledger.bind(run, e, data)) for e, data in observations}
        rows = []
        seen = set()
        for block in report["blockers"]:
            name = block.get("case_id")
            if name is None:
                continue  # Scope and release gates stay in blockers.csv.
            spec = definitions[name]
            leg, attempt, step = block["leg"], block.get("attempt"), block.get("step")
            key = name, leg, attempt
            result = self.by_attempt.get(key)
            reason = block["reason"]
            path, label = "", "incomplete" if attempt else "mixed_attempts"
            if result is not None:
                ledger.require(key not in seen and result["first_step"] == step
                               and result["status"] == reason, "inconsistent oracle evidence")
                seen.add(key)
                first = result["diff"][0] if result["diff"] else {}
                path = first.get("path", "")
                label = safe(first.get("reason", "unknown"), REASONS)
            else:
                ledger.require(reason in scoring.UNRESOLVED, "missing comparison evidence")
            owner = public_domain(spec["domain"])
            evidence = [artifacts.get((*key, step, side), "unavailable") for side in ledger.SIDES]
            selector = alias([run["profile_sha256"], name, leg, attempt, step])
            rows.append([outcomes[name], alias(name), owner, safe(spec["role"], ROLES),
                         safe(spec["client"], {"rest", "graphql", "http"}), leg, attempt or "all",
                         alias(step) if step else "unavailable", block.get("side", "comparison"),
                         reason, label, field(path), alias(path) if path else "unavailable",
                         *evidence, selector])
        ledger.require(seen == self.by_attempt.keys(), "unreported comparison")
        return rows


def page(rows):
    counts = Counter(row[COLUMNS.index("result")] for row in rows)
    doc = ['<!doctype html><html lang="en"><meta charset="utf-8">',
           '<title>HTTP evidence</title><h1>HTTP evidence</h1>',
           '<p>Diagnostic rows may overlap. Only the score report counts outcomes.</p>',
           '<p><a href="compat_report.md">Report</a> · <a href="differences.csv">CSV</a></p>']
    if not rows:
        doc.append("<p>No failing HTTP attempts recorded. Check scope and release gates separately.</p>")
    for status, count in sorted(counts.items()):
        doc.append(f"<h2>{html.escape(status)} ({count})</h2>")
        for row in rows:
            item = dict(zip(COLUMNS, row, strict=True))
            if item["result"] != status:
                continue
            title = " · ".join(str(item[k]) for k in ("owner", "role", "leg", "attempt", "diagnostic", "field"))
            doc.append(f"<details><summary>{html.escape(title)}</summary><dl>")
            for key, value in item.items():
                doc.append(f"<dt>{key}</dt><dd><code>{html.escape(str(value))}</code></dd>")
            doc.append("</dl></details>")
    return ("\n".join(doc) + "\n</html>\n").encode()
