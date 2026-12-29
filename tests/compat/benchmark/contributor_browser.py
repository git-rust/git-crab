"""R00. Observe the same contribution through Chromium and the publication receiver."""
import re

import coverage_audit
import journey_browser as ui
import journey_browser_local as browser
import journey_scope
import ledger


def prepare(scope, receipt, repo, result):
    lock = coverage_audit.pinned(scope, "scope.lock.json", receipt)
    report = browser.bind(scope, repo)
    ledger.require(report["plan_sha256"] == lock["plan_sha256"]
                   and report["scope_gitcrab_sha"] == lock["gitcrab_sha"]
                   and report["scope_approved"] is lock["approved"], "different browser scope")
    result["browser"] = dict(report, checkpoints=[], scope_receipt=receipt)
    return lock


def combine(observe, sender, result):
    """The merged callback deliberately stops the process before its first acknowledgement."""
    report = result["browser"]

    def visit(phase, journey, origin, tokens, proc, root):
        done = [item["phase"] for item in report["checkpoints"]]
        ledger.require(journey.result is result and done + [phase] == list(ui.SCHEDULE)[:len(done)+1]
                       and journey.merged == result["commits"]["merged"] and journey.topic == result["commits"]["topic"],
                       "different browser contribution")
        before = len(report["steps"])
        observe(phase, journey, origin, tokens, proc, root)
        ledger.require([row["selector"] for row in report["steps"][before:]] ==
                       [name for name in ui.selectors() if name.startswith(phase+".")], "missing browser phase")
        report["checkpoints"].append(dict(phase=phase, graph_sha256=result["graph_sha256"],
                                          merged=journey.merged, topic=journey.topic,
                                          content_sha256=ledger.digest(journey.content)))
        sender(phase, journey, origin, tokens, proc, root)

    return visit


def validate(result, lock):
    report = result["browser"]
    checkpoints = report["checkpoints"]
    ledger.require([item["phase"] for item in checkpoints] == list(ui.SCHEDULE)
                   and isinstance(report.get("control"), dict)
                   and isinstance(report.get("chromium"), str)
                   and re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", report["chromium"]), "incomplete browser evidence")
    ledger.hexadecimal(result["graph_sha256"])
    ledger.hexadecimal(result["commits"]["merged"], 40)
    ledger.hexadecimal(result["commits"]["topic"], 40)
    digest = checkpoints[0]["content_sha256"]
    ledger.hexadecimal(digest)
    for phase, item in zip(ui.SCHEDULE, checkpoints, strict=True):
        ledger.require(item == dict(phase=phase, graph_sha256=result["graph_sha256"], content_sha256=digest,
                                    merged=result["commits"]["merged"], topic=result["commits"]["topic"]),
                       "mismatched browser checkpoint")
    rows = report["steps"]
    report["different"] = [row["selector"] for row in rows if row["differences"]]
    report["observed"] = len(rows) - len(report["different"])
    # Exhaust the F01 verifier, including the final totals and the unrelated work-item control.
    list(journey_scope.browser(report, lock))
