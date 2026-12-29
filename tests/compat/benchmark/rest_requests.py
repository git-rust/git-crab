"""Private T02 repository reads. Generate the same method and target for capture and replay."""

from urllib.parse import urlencode

import ledger

PROJECT = "/swap-lab/sample"
ROOT = "/api/v4/projects/swap-lab%2Fsample/repository/"
PATH = ROOT + "branches"
HISTORY = ROOT + "commits"
ROUTE = "GET /projects/:id/repository/branches"
BRANCH = ROUTE + "/:branch"
HEAD = "HEAD /projects/:id/repository/branches/:branch"
COMMITS = "GET /projects/:id/repository/commits"
DETAIL = COMMITS + "/:sha"
REFS = DETAIL + "/refs"
SEQUENCE = DETAIL + "/sequence"
EMPTY = {DETAIL + "/" + key: key for key in ("diff", "comments", "merge_requests")}
ROUTES = {ROUTE: "branches.offset", BRANCH: "branches.show", HEAD: "branches.head",
          COMMITS: "commits.offset", DETAIL: "commits.show", REFS: "commits.refs",
          SEQUENCE: "commits.sequence", **{route: "commits." + key for route, key in EMPTY.items()}}
FIXTURE = "private-empty-root-v2"
ROLES = ("reporter", "outsider", "anonymous")
DENIED = {"message": "404 Project Not Found"}
PAGES = {
    "first": (1, 2, "main", None),
    "last": (2, 2, "zulu", None),
    "filter": (1, 1, "zulu", "zulu"),
    "empty": (1, 0, None, "absent"),
}
INVALID = {
    "zero": ("page=0", "page does not have a valid value"),
    "malformed": ("per_page=a", "per_page is invalid"),
}
CASES = {f"rest.{slug}.{role}": (route, role) for route, slug in ROUTES.items() for role in ROLES}


def targets(role, route):
    if role not in ROLES or route not in ROUTES:
        raise ValueError("unexpected T02 request")
    base = route.split("/repository/", 1)[1]
    if role != "reporter":
        return {"private": ROOT + base.replace(":branch", "main").replace(":sha", "main")}
    if route == ROUTE:
        pages = {}
        for step, (page, _, _, search) in PAGES.items():
            params = dict(page=page, per_page=1, sort="name_asc")
            if search:
                params["search"] = search
            pages[step] = PATH + "?" + urlencode(params)
        return pages | {key: PATH + "?" + params for key, (params, _) in INVALID.items()}
    if route in (BRANCH, HEAD):
        branches = {"main": PATH + "/main", "zulu": PATH + "/zulu", "missing": PATH + "/unknown"}
        if route == BRANCH:
            branches["invalid"] = PATH + "/branch%2A"
        return branches
    if route == COMMITS:
        return {"full": HISTORY + "?page=1&per_page=1&ref_name=zulu",
                "exhausted": HISTORY + "?page=2&per_page=1&ref_name=zulu",
                "maximum": HISTORY + "?page=1&per_page=100&ref_name=main"}
    found = ROOT + base.replace(":sha", "main")
    missing = ROOT + base.replace(":sha", "unknown")
    if route == REFS:
        return {"first_ref": found + "?page=1&per_page=1&type=branch",
                "last_ref": found + "?page=2&per_page=1&type=branch",
                "no_tags": found + "?page=1&per_page=1&type=tag", "missing": missing}
    if route == DETAIL:
        return {"stats": found, "no_stats": HISTORY + "/zulu?stats=false", "missing": missing}
    if route == SEQUENCE:
        return {"count": found, "first_parent": found + "?first_parent=true", "missing": missing}
    return {"empty": found + "?page=1&per_page=1", "missing": missing}


def profile():
    return [
        dict(case_id=name, role=role, client="rest-v4", data_state=FIXTURE,
             config="offset-counts-v1", domain="W03", driver="contract", legs=list(ledger.LEGS),
             steps=[dict(id=step, kind="read") for step in targets(role, route)])
        for name, (route, role) in CASES.items()
    ]


def review(route):
    """The reviewer owns adoption in the next F01 lock."""
    return dict(kind="rest", id=route, domain="W03", fixture=FIXTURE, clients=["rest-v4"],
                data_states=[FIXTURE], roles=list(ROLES),
                scenario_ids=[name for name, (key, _) in CASES.items() if key == route])
