"""Fresh R00 REST edges between Git history, review membership and push CI."""

import contributor as c
import git_content
import ledger
import rest
import reviews

PHASES = ("merged", "reloaded", "after_restart", "after_revoked")
CONTROL = "after_revoked.owner.topic_reviews"
DETAIL = c.BASE + "/repository/commits/:sha"
REVERSE = DETAIL + "/merge_requests"
FORWARD = reviews.MR + "/commits"
ROUTES = {
    "review_commits": FORWARD,
    **dict.fromkeys(("base", "topic", "merged"), DETAIL),
    **dict.fromkeys(("base_reviews", "topic_reviews", "merged_reviews"), REVERSE),
}
RULES = {
    "commits": {
        3121: "commit.parent_ids",
        3126: "['last_pipeline']).to be_nil",
        3160: "eq(pipeline.id)",
        3161: "eq(pipeline.ref)",
        3162: "eq(pipeline.sha)",
        3163: "eq(pipeline.status)",
        4363: "json_response.length).to eq(1)",
        4364: "eq(merged_mr.id)",
    },
    "merge_requests": {
        2174: "/merge_requests/:merge_request_iid/commits",
        2192: "['parent_ids']).to be_present",
    },
}


def start(repo, fault):
    sources = {}
    for family, anchors in RULES.items():
        path = f"spec/requests/api/{family}_spec.rb"
        source = rest.git_blob(repo, ledger.CE, path)
        lines = source.decode().splitlines()
        for line, text in anchors.items():
            ledger.require(text in lines[line - 1], "changed CE commit example")
        sources[path] = dict(lines=list(anchors), sha256=ledger.digest(source))
    return dict(
        steps=[],
        component_votes=0,
        sources=sources,
        fault="wrong-commit" if fault == "wrong-commit" else "none",
    )


def schedule(phase, fault):
    for role in (c.OWNER, c.DEV):
        hidden = role == c.DEV and phase in PHASES[2:]
        for name, route in ROUTES.items():
            selector = f"{phase}.{role}.{name}"
            target = name.removesuffix("_reviews")
            if selector == CONTROL and fault == "wrong-commit":
                target = "base"
            yield dict(
                selector=selector,
                owner="W05" if route == FORWARD else "W03",
                role=role,
                route="GET " + route,
                target=target,
                expected_status=404 if hidden else 200,
            )


def graph(journey):
    pid = journey.values["id"]
    pipeline = journey.values["pipeline_id"]
    branch = journey.values["branch"]
    base, topic, merged = journey.base, journey.topic, journey.merged
    ledger.require(
        all(reviews.number(i) for i in (pid, pipeline, journey.mr["id"], journey.mr["iid"]))
        and journey.mr["project_id"] == pid
        and journey.mr["iid"] == journey.result["mr_iid"]
        and journey.result["commits"] == dict(base=base, topic=topic, merged=merged)
        and journey.result["ci"]["topic"] == topic
        and len({base, topic, merged}) == 3,
        "different commit graph",
    )
    for sha in (base, topic, merged):
        ledger.hexadecimal(sha, 40)
    push = dict(id=pipeline, project_id=pid, sha=topic, ref=branch, source="push", status="success")
    merge_request = dict(
        **journey.mr,
        state="merged",
        source_branch=branch,
        target_branch="main",
        sha=topic,
        merge_commit_sha=merged,
        author=dict(id=journey.actors[c.DEV]),
    )
    return dict(
        review_commits=[dict(id=topic, parent_ids=[base])],
        base=dict(id=base, project_id=pid, parent_ids=[], status=None, last_pipeline=None),
        topic=dict(
            id=topic, project_id=pid, parent_ids=[base], status="success", last_pipeline=push
        ),
        merged=dict(
            id=merged, project_id=pid, parent_ids=[base, topic], status=None, last_pipeline=None
        ),
        base_reviews=[],
        topic_reviews=[merge_request],
        merged_reviews=[merge_request],
    )


def compare(row, expected, code, headers, body):
    if code != row["expected_status"]:
        return "status"
    if headers.get("Content-Type") != "application/json":
        return "media"
    if code == 404:
        if body not in (
            {"message": "404 Project Not Found"},
            {"message": "Not found"},
            {"message": "404 Not Found"},
            {"message": "Not Found"},
        ):
            return "denial"
    else:
        if isinstance(expected, list):
            if not isinstance(body, list) or headers.get("X-Total") != str(len(body)):
                return "page"
            row["count"] = len(body)
        if git_content.errors(body, expected):
            return "relation"
    return None


def observe(phase, journey, report):
    expected = graph(journey)
    for spec in schedule(phase, report["fault"]):
        owner, route = spec["owner"], spec["route"]
        ledger.require(route in journey.routes, "unregistered commit read")
        path = route.removeprefix("GET ").replace(":id", str(journey.values["id"]))
        if owner == "W05":
            path = path.replace(":merge_request_iid", str(journey.mr["iid"]))
        else:
            path = path.replace(":sha", journey.result["commits"][spec["target"]])
        code, headers, body = journey.request(spec["role"], "GET", path, None)
        row = dict(spec, status=code)
        name = spec["selector"].split(".")[-1]
        row["difference"] = compare(row, expected[name], code, headers, body)
        report["steps"].append(row)


def combine(sender):
    def visit(phase, journey, *args):
        report = journey.result["commit_reads"]
        ledger.require(
            phase in PHASES and len(report["steps"]) == PHASES.index(phase) * 2 * len(ROUTES),
            "out of order commit read",
        )
        observe(phase, journey, report)
        sender(phase, journey, *args)

    return visit


def complete(report):
    expected = [entry for phase in PHASES for entry in schedule(phase, report["fault"])]
    rows = report["steps"]
    ledger.require(
        report["fault"] in ("none", "wrong-commit")
        and len(rows) == len(expected) == 56
        and report["component_votes"] == 0,
        "incomplete commit reads",
    )
    for row, spec in zip(rows, expected, strict=True):
        ledger.require(not git_content.errors(row, spec), "unexpected commit read")
        if row["difference"] is None:
            ledger.require(row["status"] == spec["expected_status"], "incorrect commit status")
            if row["status"] == 200 and spec["route"] != "GET " + DETAIL:
                size = 0 if spec["selector"].endswith(".base_reviews") else 1
                ledger.require(
                    type(row.get("count")) is int and row["count"] == size, "incorrect commit count"
                )
    failed = [row for row in rows if row["difference"] is not None]
    report["different"] = [row["selector"] for row in failed]
    report["observed"] = len(rows) - len(failed)
    if report["fault"] == "wrong-commit":
        bad = next(r for r in rows if r["selector"] == CONTROL)
        c.check(
            bad["status"] == 200 and bad.get("count") == 0 and bad["difference"] == "relation",
            "R00",
            "missed_commit_control",
        )
    if failed:
        raise c.Handoff(failed[0]["owner"], failed[0]["selector"])
