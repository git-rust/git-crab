"""Offline T02 controls. No CE checkout, credentials, repositories or listener needed."""

from pathlib import Path
import tempfile
import unittest
from urllib.parse import parse_qs, urlencode, urlsplit

import inventory
import ledger
import rest
import rest_branches as adapter
import rest_requests as plan
from test_ledger import fixture

ORIGINS = {"reference": "http://127.0.0.1:10101", "candidate": "http://127.0.0.1:10102"}
OID = "a" * 40


def page(side, name):
    web = ORIGINS[side] + "/swap-lab/sample/-/"
    stamp = "2026-01-01T00:00:00Z"
    commit = dict(id=OID, short_id=OID[:8], title="seed", message="seed\n", parent_ids=[],
                  author_name="QA", author_email="qa@example.invalid", committer_name="QA",
                  committer_email="qa@example.invalid", authored_date=stamp, created_at=stamp,
                  committed_date=stamp, web_url=web + "commit/" + OID)
    return dict(name=name, web_url=web + "tree/" + name, default=name == "main", commit=commit,
                developers_can_push=False, developers_can_merge=False, can_push=False, merged=False,
                protected=name == "main")


def fetch(side, role, target, method="GET"):
    """Respond from a two-branch, one-commit model independent of the compiled assertions."""
    url = urlsplit(target)
    root = "/api/v4/projects/swap-lab%2Fsample/repository/"
    if not url.path.startswith(root):
        raise ValueError("unexpected project")
    resource = url.path.removeprefix(root)
    query = {key: values[0] for key, values in parse_qs(url.query).items()}
    headers = {"Content-Type": "application/json; charset=utf-8"}

    def respond(status, body):
        return dict(status=status, headers=headers, body=body, method=method, request=target,
                    transport=True, fixture_ok=True, effects=[])

    if method == "HEAD":
        if resource not in ("branches/main", "branches/zulu", "branches/unknown"):
            raise ValueError("unexpected HEAD")
        return respond(204 if role == "reporter" and resource != "branches/unknown" else 404, None)
    if method != "GET":
        raise ValueError("unexpected method")
    if role in {"anonymous", "outsider"}:
        return respond(404, {"message": "404 Project Not Found"})
    if query.get("page") == "0":
        return respond(400, {"error": "page does not have a valid value"})
    if query.get("per_page") == "a":
        return respond(400, {"error": "per_page is invalid"})
    if role != "reporter":
        raise ValueError("unexpected role")
    if resource == "branches/unknown":
        return respond(404, {"message": "404 Branch Not Found"})
    if resource == "branches/branch%2A":
        return respond(400, {"message": "The branch refname is invalid"})
    names = ("main", "zulu")
    if resource in ("branches/main", "branches/zulu"):
        return respond(200, page(side, resource.split("/")[1]))
    if resource.startswith("commits/unknown"):
        return respond(404, {"message": "404 Commit Not Found"})
    commit = page(side, "main")["commit"]
    if resource in ("commits/main", "commits/zulu"):
        if query.get("stats") != "false":
            commit["stats"] = dict(additions=0, deletions=0, total=0)
        return respond(200, dict(commit, project_id=41 if side == "reference" else 42, status=None, last_pipeline=None))
    if resource == "commits/main/sequence":
        return respond(200, {"count": 1})
    if resource == "branches" and query["sort"] == "name_asc":
        items = [page(side, name) for name in names if query.get("search", "") in name]
    elif resource == "commits/main/refs":
        items = [dict(type="branch", name=name) for name in names if query["type"] == "branch"]
    elif resource == "commits" and query["ref_name"] in names:
        items = [commit]
    elif resource in ("commits/main/comments", "commits/main/diff", "commits/main/merge_requests"):
        items = []
    else:
        raise ValueError("unknown read")

    index, limit = int(query["page"]), int(query["per_page"])
    end = index * limit
    body = items[end-limit:end]
    more = len(body) == limit if resource == "commits" else end < len(items)
    pages = {"first": 1}
    if more:
        pages["next"] = index + 1
    if index > 1:
        pages["prev"] = index - 1
    if resource not in ("commits", "commits/main/refs"):
        pages["last"] = (len(items) + limit - 1) // limit or 1
        headers.update({"X-Total": str(len(items)), "X-Total-Pages": str(pages["last"])})
    base = ORIGINS[side] + url.path + "?"
    headers.update({"X-Per-Page": str(limit), "X-Page": str(index),
                    "X-Prev-Page": str(pages.get("prev", "")), "X-Next-Page": str(pages.get("next", "")),
                    "Link": ", ".join(f'<{base}{urlencode(dict(query, page=n))}>; rel="{rel}"'
                                      for rel, n in pages.items())})
    return respond(200, body)


def seal(path, mutate=None, scope=None, get=fetch):
    run, control, _, _ = fixture()
    if scope is None:
        scope = control
    profile = plan.profile()
    run.update(gitcrab_sha=scope["gitcrab_sha"], plan_sha256=scope["plan_sha256"],
               scope_sha256=ledger.digest(ledger.encode(scope)), profile_sha256=ledger.digest(ledger.encode(profile)))
    observations = adapter.collect(run["run_id"], get)
    for event, result in observations:
        if mutate and event["leg"] == "A":
            mutate(event, result)
    return ledger.seal(path, run, scope, profile, observations), scope


class Rest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dest = Path(tmp.name) / "bundle"

    def evaluate(self, mutate=None, get=fetch):
        receipt, scope = seal(self.dest, mutate, get=get)
        return adapter.evaluate(self.dest, receipt, scope, ORIGINS, OID)

    def test_pinned_capture_matches_f01(self):
        raw = (inventory.ROOT / rest.CAPTURE).read_bytes()
        self.assertEqual(ledger.digest(raw), rest.CAPTURE_SHA)
        base, _ = inventory.catalogs({})
        self.assertEqual(len(base["rest"]), 1544)
        self.assertEqual(set(base["rest"]), {" ".join(pair) for pair in ledger.decode(raw)["routes"]})
        self.assertLessEqual(plan.ROUTES.keys(), set(base["rest"]))
        self.assertTrue(any("(-/)" in row for row in base["rest"]))
        self.assertTrue(any("*" in row for row in base["rest"]))
        self.assertTrue(any(row.startswith("HEAD ") for row in base["rest"]))

    def test_exact_registration_and_missing_route(self):
        raw = (inventory.ROOT / rest.CAPTURE).read_bytes()
        scope = dict(inputs={rest.CAPTURE: rest.CAPTURE_SHA, "e8-plan.tsv": inventory.PLAN},
                     ce_sha=ledger.CE, ce_version="19.6.2", format_version=1, assigned_e8={"rest": 0})
        base, _ = inventory.catalogs({})
        rows = {route: dict(matrix_id=inventory.normalize(route), route_catalog=rest.CAPTURE, ce_blob="blob",
                            ce_source="lib/api/api.rb#L4", disposition="required", required_legs=list(ledger.LEGS),
                            suite="T02") for route in base["rest"]}
        assignments = {("rest", key): {"scenario": "unassigned"} for key in rows}
        rest.reconcile(scope, rows, raw, assignments, "blob")
        rows[plan.ROUTE]["matrix_id"] += "/"
        with self.assertRaises(ValueError):
            rest.reconcile(scope, rows, raw, assignments, "blob")
        rows[plan.ROUTE.replace(":id", ":alias")] = rows.pop(plan.ROUTE)
        with self.assertRaises(ValueError):
            rest.reconcile(scope, rows, raw, assignments, "blob")
        with self.assertRaises(ValueError):
            rest.reconcile(scope, rows, raw + b" ", assignments, "blob")

    def test_branch_review_is_exact(self):
        row = inventory.contract("rest", plan.ROUTE, "lib/api/api.rb#L4", "W03")
        self.assertFalse(rest.bound(row))
        row = inventory.review(row, {k: v for k, v in plan.review(plan.ROUTE).items() if k not in ("kind", "id")}, {})
        self.assertTrue(rest.bound(row))
        row["roles"].pop()
        self.assertFalse(rest.bound(row))

    def test_controls_and_transfer_blocks(self):
        calls = []
        def get(*args):
            calls.append(args)
            return fetch(*args)
        result = self.evaluate(get=get)
        self.assertEqual(len(calls), 104)
        self.assertEqual(len(set(calls)), 104)
        self.assertEqual(sum(call[-1] == "HEAD" for call in calls), 10)
        self.assertTrue(result["slice_match"], result)
        self.assertEqual(len(result["cases"]), 30)
        self.assertEqual(result["blocked_legs"], list(ledger.LEGS[1:]))

    def test_scope_must_bind_before_transport(self):
        run, _, _, _ = fixture()
        for reviewed in (False, True):
            root = self.dest.with_name(str(reviewed))
            rows = {r: inventory.contract("rest", r, "lib/api/api.rb#L4", "W03")
                    for r in inventory.catalogs({})[0]["rest"]}
            for route in plan.ROUTES:
                if reviewed or route != plan.HEAD:
                    rows[route].update(plan.review(route), matrix_id=inventory.normalize(route),
                                       route_catalog=rest.CAPTURE)
            lock = inventory.freeze(root, rows.values(), run["gitcrab_sha"], {rest.CAPTURE: rest.CAPTURE_SHA})
            run.update(plan_sha256=lock["plan_sha256"], scope_sha256=ledger.digest(ledger.encode(lock)),
                       profile_sha256=ledger.digest(ledger.encode(plan.profile())))
            if not reviewed:
                with self.assertRaises(ValueError):
                    rest.capture(root, run, lambda *_: self.fail("unbound request"), self.dest)
            else:
                receipt = rest.capture(root, run, fetch, self.dest)
                self.assertTrue(adapter.evaluate(self.dest, receipt, lock, ORIGINS, OID)["slice_match"])

    def test_one_role_retains_route_gap(self):
        def mutate(event, data):
            if event["side"] == "candidate" and event["case_id"] == "rest.branches.offset.outsider":
                data.update(status=200, body=[])
        result = self.evaluate(mutate)
        self.assertEqual([x["status"] for x in result["cases"][:3]], ["match", "difference", "match"])
        scope = fixture()[1]
        rows = [dict(id=key, rust="mounted", db_swap=[], e8=None, ce_examples=[])
                for key in inventory.catalogs({})[0]["rest"]]
        with self.assertRaises(ValueError):
            rest.summary(scope, rows, "a"*64, set(plan.ROUTES) - {plan.HEAD}, result)
        with self.assertRaises(ValueError):
            rest.summary(scope, rows, "a"*64, set(plan.ROUTES), dict(result, cases=result["cases"][:-1]))
        summary = rest.summary(scope, rows, "a"*64, set(plan.ROUTES), result)
        self.assertEqual(summary["behavioral_passes"], 0)
        phases = summary["phases"]
        self.assertEqual(phases["A"]["slice_matches"], sorted(set(plan.ROUTES) - {plan.ROUTE}))
        self.assertEqual(len(phases["A"]["unassigned"]), 1534)
        self.assertEqual(len(phases["A"]["uncovered"]), 1535)
        for leg in ledger.LEGS:
            self.assertIn(plan.ROUTE, phases[leg]["uncovered"])
        for leg in ledger.LEGS[1:]:
            self.assertEqual(len(phases[leg]["unassigned"]), 1544)
            self.assertEqual(len(phases[leg]["uncovered"]), 1544)

    def test_method_and_missing_envelopes_are_independent(self):
        def mutate(event, data):
            if event["side"] == "candidate" and event["step"] == "missing":
                if event["case_id"] == "rest.branches.head.reporter":
                    data["method"] = "GET"
                if event["case_id"] == "rest.branches.show.reporter":
                    data["body"] = plan.DENIED
        result = self.evaluate(mutate)
        failed = {x["case_id"]: x["diff"][0]["path"] for x in result["cases"] if x["status"] != "match"}
        self.assertEqual(failed, {"rest.branches.head.reporter": "/method", "rest.branches.show.reporter": "/body/*"})

    def test_missing_method_or_wrong_target_is_not_filled_by_the_plan(self):
        def incomplete(side, role, target, method):
            result = fetch(side, role, target, method)
            if role == "outsider" and method == "HEAD":
                result.pop("method")
            if role == "anonymous" and method == "GET" and target == plan.PATH:
                result["request"] += "/main"
            return result
        result = self.evaluate(get=incomplete)
        failed = {x["case_id"]: x["status"] for x in result["cases"] if x["status"] != "match"}
        self.assertEqual(failed, {"rest.branches.head.outsider": "invalid_oracle",
                                  "rest.branches.offset.anonymous": "invalid_oracle"})

    def test_reference_totals_and_final_link_are_forbidden(self):
        def mutate(event, data):
            if event["step"] == "last_ref":
                data["headers"]["X-Total"] = "2"
            if event["step"] == "full":
                data["headers"]["Link"] += ", " + data["headers"]["Link"].split(", ")[0].replace("first", "last")
        result = self.evaluate(mutate)
        failed = {x["first_step"]: x["status"] for x in result["cases"] if x["status"] != "match"}
        self.assertEqual(failed, {"last_ref": "invalid_oracle", "full": "invalid_oracle"})

    def test_commit_schema_project_identity_and_optional_stats(self):
        def mutate(event, data):
            if event["side"] == "candidate" and event["step"] == "no_stats":
                data["body"]["project_id"] += 1
        result = self.evaluate(mutate)
        failed = [x for x in result["cases"] if x["status"] != "match"]
        self.assertEqual([(x["first_step"], x["diff"][0]["reason"]) for x in failed], [("no_stats", "identity")])
        detail = fetch("candidate", "reporter", plan.HISTORY + "/main")["body"]
        self.assertTrue(adapter.schema_valid(detail, "commit/detail.json"))
        for update in ({"project_id": True}, {"last_pipeline": {}}, {"stats": {"total": 0}}, {"status": 1}):
            self.assertFalse(adapter.schema_valid(detail | update, "commit/detail.json"))

    def test_countless_filter_and_commit_walk(self):
        def mutate(event, data):
            if event["side"] != "candidate":
                return
            if event["step"] == "no_stats":
                data["body"]["stats"] = None
            if event["step"] == "last_ref":
                data["body"] = [{"type": "branch", "name": "main"}]
            if event["step"] == "exhausted":
                data["body"] = [page("candidate", "main")["commit"]]
            if event["step"] == "first_parent":
                data["body"] = {"count": True}
            if event["step"] == "empty" and event["case_id"] == "rest.commits.comments.reporter":
                data["headers"]["Location"] = "https://example.invalid"
        result = self.evaluate(mutate)
        failed = {x["first_step"] for x in result["cases"] if x["status"] == "difference"}
        self.assertEqual(failed, {"no_stats", "last_ref", "exhausted", "first_parent", "empty"})

    def test_one_candidate_field_fails(self):
        def mutate(event, data):
            if event["side"] == "candidate" and event["step"] == "last":
                data["body"][0]["protected"] = True
        result = self.evaluate(mutate)
        self.assertFalse(result["slice_match"])
        self.assertEqual(result["cases"][0]["first_step"], "last")
        self.assertEqual(result["cases"][0]["status"], "difference")

    def test_schema_recomputed_on_both_sides(self):
        def mutate(event, data):
            if event["step"] == "first":
                data.update(schema_valid=True)
                data["body"][0]["commit"]["parent_ids"] = [True]
        result = self.evaluate(mutate)
        self.assertEqual(result["cases"][0]["status"], "invalid_oracle")
        self.assertFalse(result["slice_match"])

    def test_unexpected_property_or_null(self):
        branch = page("candidate", "main")
        self.assertTrue(adapter.schema_valid([branch]))
        branch["commit"]["parent_ids"] = None
        self.assertTrue(adapter.schema_valid([branch]))
        self.assertFalse(adapter.schema_valid([{**branch, "extra": False}]))
        self.assertFalse(adapter.schema_valid([{**branch, "merged": 0}]))
        self.assertFalse(adapter.schema_valid([{**branch, "commit": None}]))
        del branch["commit"]["id"]
        self.assertFalse(adapter.schema_valid([branch]))

    def test_lost_filter_in_link(self):
        def mutate(event, data):
            if event["side"] == "candidate" and event["step"] == "filter":
                data["headers"]["Link"] = data["headers"]["Link"].replace("&search=zulu", "")
        result = self.evaluate(mutate)
        self.assertEqual(result["cases"][0]["first_step"], "filter")
        self.assertEqual(result["cases"][0]["status"], "difference")

    def test_duplicate_link_and_foreign_host(self):
        url = ORIGINS["reference"] + plan.PATH + "?page=2"
        link = f'<{url}>; rel="next"'
        self.assertIsNone(adapter.links(link + ", " + link, ORIGINS["reference"]))
        self.assertIsNone(adapter.links(link, ORIGINS["candidate"]))
        self.assertIsNone(adapter.links(link.replace("page=2", "page=2&page=2"), ORIGINS["reference"]))

    def test_missing_handler_remains_a_difference(self):
        def mutate(event, data):
            if event["side"] == "candidate" and event["step"] == "first":
                data.update(status=404, body={"message": "404 Not Found"})
        self.assertEqual(self.evaluate(mutate)["cases"][0]["status"], "difference")

    def test_timeout_remains_lab_error(self):
        def unavailable(side, role, target, method):
            if side == "candidate" and role == "anonymous":
                raise TimeoutError("private")
            return fetch(side, role, target, method)
        result = self.evaluate(get=unavailable)
        self.assertEqual(result["cases"][-1]["status"], "lab_error")
        self.assertNotIn("TimeoutError", str(result))
        self.assertFalse(result["slice_match"])

    def test_reject_substitutions(self):
        receipt, scope = seal(self.dest)
        with self.assertRaises(ValueError):
            adapter.evaluate(self.dest, receipt, dict(scope, approved=True), ORIGINS, OID)
        with self.assertRaises(ValueError):
            adapter.evaluate(self.dest, receipt, scope, dict.fromkeys(ledger.SIDES, ORIGINS["reference"]), OID)
        with self.assertRaises(ValueError):
            adapter.evaluate(self.dest, "a"*64, scope, ORIGINS, OID)


if __name__ == "__main__":
    unittest.main()
