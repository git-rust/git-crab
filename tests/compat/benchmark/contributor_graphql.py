"""Read the same REST contribution through GraphQL before the publication callback."""
import contributor as c
import coverage_audit
import journey_graphql as q
import journey_graphql_local as wire
import ledger

CONTROL = "reloaded.developer.R00Project"


def prepare(scope, receipt, repo, fault, result):
    lock = coverage_audit.pinned(scope, "scope.lock.json", receipt)
    docs, report = q.documents(scope, repo)
    ledger.require(
        report["plan_sha256"] == lock["plan_sha256"]
        and report["scope_gitcrab_sha"] == lock["gitcrab_sha"]
        and report["scope_approved"] is lock["approved"],
        "different GraphQL scope",
    )
    report.update(fault="wrong-issue" if fault == "wrong-graphql" else "none",
                  steps=[], checkpoints=[], component_votes=0, scope_receipt=receipt)
    result["graphql"] = report
    return docs


def checkpoint(phase, result):
    return dict(phase=phase, graph_sha256=result["graph_sha256"], topic=result["commits"]["topic"],
                merged=result["commits"]["merged"], issue=result["target_iid"], mr=result["mr_iid"])


def combine(docs, sender, result):
    report = result["graphql"]
    observe = wire.observer(docs, report)

    def visit(phase, journey, *args):
        seen = [item["phase"] for item in report["checkpoints"]]
        ledger.require(
            seen + [phase] == list(q.LABELS[:len(seen)+1])
            and journey.result is result and journey.topic == result["commits"]["topic"]
            and journey.merged == result["commits"]["merged"]
            and journey.issue["iid"] == result["target_iid"] and journey.mr["iid"] == result["mr_iid"],
            "different GraphQL contribution",
        )
        # Reconstruct the original REST graph, including both issues and the resolved thread.
        graph = dict(project=journey.values["id"], target=journey.issue, decoy=journey.decoy,
                     mr=journey.mr, thread=journey.values["discussion_id"],
                     notes=[note["id"] for note in journey.notes], head=journey.topic)
        ledger.require(ledger.digest(ledger.encode(graph)) == result["graph_sha256"], "changed contribution")
        first = len(report["steps"])
        observe(phase, journey, *args)
        expected = [s for s in q.selectors() if s.startswith(phase+".")]
        rows = report["steps"][first:]
        ledger.require([row["selector"] for row in rows] == expected, "incomplete GraphQL checkpoint")
        for selector, row in zip(expected, rows, strict=True):
            _, role, name = selector.split(".")
            variables = q.variables(name, journey, phase, role, report["fault"])
            request = ledger.encode(dict(operationName=name, query=docs[name], variables=variables))
            ledger.require(
                row["operation"] == name and row["role"] == role
                and row["request_sha256"] == ledger.digest(request)
                and (row["status"] == 200 or row["differences"] == ["T03.status"]),
                "unexpected GraphQL request or status",
            )
        report["checkpoints"].append(checkpoint(phase, result))
        sender(phase, journey, *args)

    return visit


def validate(result):
    report = result["graphql"]
    ledger.require(
        report["checkpoints"] == [checkpoint(phase, result) for phase in q.LABELS],
        "incomplete GraphQL handoff",
    )
    if "browser" in result:
        browser = result["browser"]
        ledger.require(
            browser["scope_receipt"] == report["scope_receipt"]
            and browser["plan_sha256"] == report["plan_sha256"],
            "mixed browser and GraphQL scopes",
        )
    wire.summarize(report)
    if report["fault"] == "wrong-issue":
        control = report["steps"][q.selectors().index(CONTROL)]
        c.check("W04.issue" in control["differences"], "T03", "missed_graphql_control")
