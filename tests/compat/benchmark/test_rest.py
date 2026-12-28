"""Offline T02 controls. No CE checkout, credentials, repositories or listener needed."""

from pathlib import Path
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit

import inventory
import ledger
import rest
import rest_branches as adapter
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


def fetch(side, role, target):
    url = urlsplit(target)
    assert url.path == "/api/v4/projects/swap-lab%2Fsample/repository/branches"
    query = parse_qs(url.query)
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if role in {"anonymous", "outsider"}:
        status, body = 404, {"message": "404 Project Not Found"}
    elif query.get("page") == ["0"]:
        status, body = 400, {"error": "page does not have a valid value"}
    elif query.get("per_page") == ["a"]:
        status, body = 400, {"error": "per_page is invalid"}
    else:
        assert role == "reporter" and query["sort"] == ["name_asc"] and query["per_page"] == ["1"]
        index = int(query["page"][0])
        search = query.get("search", [""])[0]
        names = [name for name in ("main", "zulu") if search in name]
        status, body = 200, [page(side, name) for name in names[index-1:index]]
        following = index + 1 if index < len(names) else ""
        previous = index - 1 if index > 1 else ""
        total_pages = len(names) or 1
        pages = dict(prev=previous, next=following, first=1, last=total_pages)
        base = ORIGINS[side] + url.path + "?sort=name_asc&per_page=1"
        if search:
            base += "&search=" + search
        headers.update({"X-Total": str(len(names)), "X-Total-Pages": str(total_pages), "X-Per-Page": "1",
                        "X-Page": str(index), "X-Prev-Page": str(previous), "X-Next-Page": str(following),
                        "Link": ", ".join(f'<{base}&page={n}>; rel="{rel}"' for rel, n in pages.items() if n != "")})
    return dict(status=status, headers=headers, body=body, transport=True, fixture_ok=True, effects=[])


def seal(path, mutate=None, scope=None, get=fetch):
    run, control, _, _ = fixture()
    if scope is None:
        scope = control
    profile = adapter.profile()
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
        self.assertIn(adapter.ROUTE, base["rest"])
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
        rows[adapter.ROUTE]["matrix_id"] += "/"
        with self.assertRaises(ValueError):
            rest.reconcile(scope, rows, raw, assignments, "blob")
        rows[adapter.ROUTE.replace(":id", ":alias")] = rows.pop(adapter.ROUTE)
        with self.assertRaises(ValueError):
            rest.reconcile(scope, rows, raw, assignments, "blob")
        with self.assertRaises(ValueError):
            rest.reconcile(scope, rows, raw + b" ", assignments, "blob")

    def test_branch_review_is_exact(self):
        row = inventory.contract("rest", adapter.ROUTE, "lib/api/api.rb#L4", "W03")
        self.assertFalse(rest.bound(row))
        row = inventory.review(row, {k: v for k, v in adapter.review().items() if k not in ("kind", "id")}, {})
        self.assertTrue(rest.bound(row))
        row["roles"].pop()
        self.assertFalse(rest.bound(row))

    def test_controls_and_transfer_blocks(self):
        calls = []
        def get(*args):
            calls.append(args)
            return fetch(*args)
        result = self.evaluate(get=get)
        self.assertEqual(len(calls), 16)
        self.assertTrue(result["slice_match"], result)
        self.assertEqual(len(result["cases"]), 3)
        self.assertEqual(result["blocked_legs"], list(ledger.LEGS[1:]))

    def test_scope_must_bind_before_transport(self):
        run, _, _, _ = fixture()
        for reviewed in (False, True):
            root = self.dest.with_name(str(reviewed))
            rows = {r: inventory.contract("rest", r, "lib/api/api.rb#L4", "W03")
                    for r in inventory.catalogs({})[0]["rest"]}
            if reviewed:
                rows[adapter.ROUTE].update(adapter.review(), matrix_id=inventory.normalize(adapter.ROUTE),
                                           route_catalog=rest.CAPTURE)
            lock = inventory.freeze(root, rows.values(), run["gitcrab_sha"], {rest.CAPTURE: rest.CAPTURE_SHA})
            run.update(plan_sha256=lock["plan_sha256"], scope_sha256=ledger.digest(ledger.encode(lock)),
                       profile_sha256=ledger.digest(ledger.encode(adapter.profile())))
            if not reviewed:
                with self.assertRaises(ValueError):
                    rest.capture(root, run, lambda *_: self.fail("unbound request"), self.dest)
            else:
                receipt = rest.capture(root, run, fetch, self.dest)
                self.assertTrue(adapter.evaluate(self.dest, receipt, lock, ORIGINS, OID)["slice_match"])

    def test_one_role_retains_route_gap(self):
        def mutate(event, data):
            if event["side"] == "candidate" and event["case_id"].endswith(".outsider"):
                data.update(status=200, body=[])
        result = self.evaluate(mutate)
        self.assertEqual([x["status"] for x in result["cases"]], ["match", "difference", "match"])
        scope = fixture()[1]
        rows = [dict(id=adapter.ROUTE, rust="mounted", db_swap=[], e8=None, ce_examples=[])]
        with self.assertRaises(ValueError):
            rest.summary(scope, rows, "a"*64, False, result)
        summary = rest.summary(scope, rows, "a"*64, True, result)
        self.assertEqual(summary["behavioral_passes"], 0)
        for leg in ledger.LEGS:
            self.assertEqual(summary["phases"][leg]["uncovered"], [adapter.ROUTE])
        self.assertEqual(summary["phases"]["B"]["unassigned"], [adapter.ROUTE])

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
        url = ORIGINS["reference"] + adapter.PATH + "?page=2"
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
        def unavailable(side, role, target):
            if side == "candidate" and role == "anonymous":
                raise TimeoutError("private")
            return fetch(side, role, target)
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
