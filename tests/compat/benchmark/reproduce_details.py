"""Cross-check R01 drill-down rows against the sealed event index and F05 outcomes."""
from collections import Counter
import csv
from html.parser import HTMLParser
import io

import ledger
import oracle
import report_details


COLUMNS = ("key", "case", "owner", "role", "client", "leg", "attempt", "step", "side",
           "result", "diagnostic", "field", "path_key", "reference", "candidate", "selector")


class Dashboard(HTMLParser):
    """Read each displayed record without invoking the renderer."""

    def __init__(self):
        super().__init__()
        self.entries = []
        self.row = self.part = self.key = None

    def handle_starttag(self, tag, attrs):
        if tag == "details":
            ledger.require(self.row is None, "nested dashboard entry")
            self.row = {}
            self.title = None
        if tag == "summary":
            ledger.require(self.row == {} and self.title is None and self.part is None, "invalid dashboard title")
            self.part, self.value = tag, ""
        if tag in ("dt", "dd"):
            ledger.require(self.row is not None and self.part is None
                           and (tag == "dt") == (self.key is None), "invalid dashboard field")
            self.part, self.value = tag, ""

    def handle_data(self, data):
        if self.part:
            self.value += data

    def handle_endtag(self, tag):
        if tag == "summary":
            ledger.require(self.part == tag, "unbalanced dashboard title")
            self.title, self.part = self.value, None
        if tag in ("dt", "dd"):
            ledger.require(self.part == tag, "unbalanced dashboard field")
            self.part = None
            if tag == "dt":
                ledger.require(self.value not in self.row, "duplicate dashboard field")
                self.key = self.value
            else:
                self.row[self.key] = self.value
                self.key = None
        if tag == "details":
            ledger.require(self.row is not None and self.part is self.key is None, "incomplete entry")
            ledger.fields(self.row, COLUMNS)
            labels = ("owner", "role", "leg", "attempt", "diagnostic", "field")
            ledger.require(self.title == " · ".join(self.row[k] for k in labels), "mismatched dashboard title")
            self.entries.append(self.row)
            self.row = None

    def close(self):
        super().close()
        ledger.require(self.row is None, "unterminated dashboard entry")


def alias(value):
    return "key-" + ledger.digest(ledger.encode(value))


def expected(run, cases, rules, index, batches):
    """Join through case, leg, attempt, step and side, independently of the R01 capture."""
    refs = {(e["case_id"], e["leg"], e["attempt"], e["step"], e["side"]):
            "sha256-" + e["artifact_sha256"] for e in index}
    statuses = {}

    def row(name, leg, attempt, step, result, why, path="", side="comparison"):
        case = cases[name]
        key = [rules[name]["outcome"], case["role"], case["config"], case["data_state"]]
        selector = [run["profile_sha256"], name, leg, attempt, step]
        addresses = [refs[name, leg, attempt, step, direction] if step else "unavailable"
                     for direction in ("reference", "candidate")]
        return (alias(key), alias(name), report_details.public_domain(case["domain"]),
                report_details.safe(case["role"], report_details.ROLES),
                report_details.safe(case["client"], {"rest", "graphql", "http"}), leg, str(attempt or "all"),
                alias(step) if step else "unavailable", side, result, why, report_details.field(path),
                alias(path) if path else "unavailable", *addresses, alias(selector))

    for (name, leg, attempt), batch in batches.items():
        incomplete = [e for e, _ in batch.values() if e["state"] != "observed"]
        if incomplete:
            for event in incomplete:
                yield row(name, leg, attempt, event["step"], event["state"], "incomplete", side=event["side"])
            continue
        outcome = oracle.compare_events(list(batch.values()), rules[name]["policy"], leg=leg, attempt=attempt)
        status = outcome["status"]
        statuses.setdefault((name, leg), set()).add(status)
        if status != "match":
            diff = outcome["diff"][0] if outcome["diff"] else {}
            reason = report_details.safe(diff.get("reason", "unknown"), report_details.REASONS)
            yield row(name, leg, attempt, outcome["first_step"], status, reason, diff.get("path", ""))

    for (name, leg), results in statuses.items():
        if "match" in results and results & {"difference", "unsupported"} and "flaky" not in results:
            yield row(name, leg, None, None, "flaky", "mixed_attempts")


def verify(files, run, cases, rules, index, batches):
    rows = Counter(expected(run, cases, rules, index, batches))
    reader = csv.reader(io.StringIO(files["differences.csv"].decode(), newline=""), strict=True)
    ledger.require(tuple(next(reader, ())) == COLUMNS, "unexpected diagnostics columns")
    ledger.require(Counter(map(tuple, reader)) == rows, "CSV disagrees with primary evidence")
    dashboard = Dashboard()
    dashboard.feed(files["details.html"].decode())
    dashboard.close()
    displayed = Counter(tuple(row[k] for k in COLUMNS) for row in dashboard.entries)
    ledger.require(displayed == rows, "dashboard disagrees with primary evidence")
