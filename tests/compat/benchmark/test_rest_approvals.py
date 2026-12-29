"""Role and revision controls for W05 review contracts."""
from unittest import TestCase
from unittest.mock import Mock, patch

import ledger
import rest
import rest_approvals as mr
import rest_tag_bindings as binding
import test_rest_subscriptions as fixture

BASE = fixture.BASE
STAMP = fixture.STAMP
IDS = fixture.IDS
SHA = {k: str(i) * 40 for i, k in enumerate(("main", "old", "new", "alpha", "beta", "temporary", "spare"), 1)}


def select(name, step, role="owner"):
    return next(req for req in mr.requests(False)
                if (req["name"], req["step"], req["role"]) == (name, step, role))


def valid(req, row, handles, orders=None):
    return mr.valid(req, ledger.encode(row), IDS, handles, BASE, {} if orders is None else orders)


def votes(role, actors):
    return dict(approved=bool(actors), user_has_approved=role in actors,
                user_can_approve=role != "reporter" and role not in actors,
                approved_by=[dict(user=fixture.user(actor), approved_at=STAMP) for actor in actors])


def parent():
    return dict(fixture.parent("merge_requests"), sha=SHA["new"], description="Closes #1",
                reviewers=[fixture.user("maintainer")])


def commit(key):
    previous = {"old": "main", "new": "old", "alpha": "main", "beta": "alpha",
                "temporary": "beta", "spare": "main"}
    title = "Setup [skip ci]" if key in ("old", "main") else mr.commit_input(key)["commit_message"]
    return dict(id=SHA[key], short_id=SHA[key][:8], title=title, message=title + "\n",
                parent_ids=[SHA[previous[key]]] if key in previous else [],
                author_name="User", author_email="user@example.invalid", authored_date=STAMP, created_at=STAMP,
                committer_name="User", committer_email="user@example.invalid", committed_date=STAMP,
                web_url=f"{BASE}/{mr.PATH}/-/commit/{SHA[key]}")


def history():
    data = {}
    for key in SHA:
        mr.record(commit(key), key, data)
    return data


def capture():
    data = dict(format_version=1, ce_sha=ledger.CE, driver_dirty=False, driver_sha="2" * 40,
                source_sha_declared="3" * 40, binary_sha256="4" * 64, postgres="17.12", commit="5" * 40,
                stage="finished", outcome="local_match", paired=False, blocked_legs=list(ledger.LEGS),
                behavioral_passes=0, unchanged=True, request_plan_sha256=mr.digest(),
                routes=list(mr.ROUTES), mode=mr.MODE)
    for phase in ("initial", "reloaded"):
        rows = data[phase] = []
        for req in mr.requests(phase == "reloaded"):
            checked = True if "head" in req else None
            rows.append(mr.project(req, req["expected"], True, [], True,
                                   True if req["expected"] in (200, 201) else None, checked, checked))
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, approval_scope=True, **options)


class Approvals(TestCase):
    def test_schedule(self):
        plan = list(mr.requests(False))
        restart = list(mr.requests(True))
        self.assertEqual((len(mr.ROUTES), len(plan), len(restart)), (14, 161, 98))
        self.assertEqual(set(mr.ROUTES), {r["id"] for r in plan if r["expected"] < 300})
        self.assertEqual(plan[-len(restart):], restart)
        self.assertEqual(sum("head" in req for req in restart), 3)
        self.assertTrue(all(r["id"].startswith("GET ") for r in restart))
        self.assertEqual(len(plan), len({(r["id"], r["step"], r["role"]) for r in plan}))
        for req in plan:
            method, path, _ = mr.target(req, IDS, SHA)
            self.assertTrue(req["id"].startswith(method + " "))
            self.assertNotIn(":", path)
        cases, links = replay(capture())
        self.assertEqual((len(cases), len(links)), (70, 259))
        self.assertEqual(len(list(ledger.plan_steps(cases))), 259 * len(ledger.LEGS))
        self.assertEqual(binding.route_gaps(links), {})

    def test_bind_only_complete_w05_groups(self):
        cases, _ = replay(capture())
        for route, slug in mr.ROUTES.items():
            row = dict(id=route, kind="rest", domain="W05", suite="T02", route_catalog=rest.CAPTURE,
                       disposition="required", exclusion=None, required_legs=list(ledger.LEGS),
                       fixture=None, roles=[], data_states=[], scenario_ids=[], clients=[])
            group = [c for c in cases if c["case_id"].startswith(f"t02.{slug}.")]
            patch_row = binding.bind(row, group, route)
            self.assertEqual(patch_row["roles"], sorted(mr.ROLES))
            with self.assertRaises(ValueError):
                binding.bind(row | patch_row, group, route)
            with self.assertRaises(ValueError):
                binding.bind(row, group[:-1], route)
            with self.assertRaises(ValueError):
                binding.bind(dict(row, domain="W04"), group, route)

    def test_path_and_exact_context_boundaries(self):
        req = select("approve", "denied", "reporter")
        self.assertEqual(mr.target(req, IDS, SHA),
                         ("POST", "/api/v4/projects/t02-issuable-reactions%2Fsample/merge_requests/1/approve",
                          dict(sha=SHA["old"])))
        self.assertEqual(mr.target(select("delete", "other", "maintainer"), IDS, SHA),
                         ("DELETE", "/api/v4/projects/43/merge_requests/1", None))
        self.assertEqual(mr.target(select("delete", "spare"), IDS, SHA)[1], "/api/v4/projects/42/merge_requests/2")
        self.assertEqual(mr.target(select("add", "missing"), IDS, SHA)[2], {})
        self.assertEqual(len(mr.target(select("add", "limit"), IDS, SHA)[2]["commits"]), 21)
        self.assertEqual(mr.target(select("remove", "temporary", "maintainer"), IDS, SHA)[2],
                         {"commits": SHA["temporary"]})
        self.assertEqual(mr.target(select("add", "pair"), IDS, SHA)[2], {"commits": [SHA["alpha"], SHA["beta"]]})

    def test_stale_approval_requires_current_sha_in_error(self):
        stale = select("approve", "stale", "maintainer")
        self.assertEqual(stale["expected"], 409)
        self.assertEqual(mr.payload(stale, IDS, SHA)["sha"], SHA["old"])
        self.assertEqual(mr.payload(select("approve", "current", "maintainer"), IDS, SHA)["sha"], SHA["new"])
        for key in ("old", "new"):
            error = dict(message="SHA does not match HEAD of source branch: " + SHA[key])
            self.assertEqual(valid(stale, error, SHA), (key == "new", None))
        req = select("add", "duplicate")
        self.assertEqual(valid(req, dict(message=f'Context commits: ["{SHA["alpha"]}"] are already created'),
                               SHA), (True, None))
        self.assertFalse(valid(req, dict(message="duplicate"), SHA)[0])
        self.assertEqual(mr.valid(select("remove", "retry"), b"", IDS, SHA, BASE, {}), (True, None))

    def test_approval_pairs_and_withdrawals(self):
        handles = history()
        for step, actor, approvers in (("first", "maintainer", ["maintainer"]),
                                        ("second", "owner", ["maintainer", "owner"])):
            self.assertTrue(all(valid(select("approve", step, actor), votes(actor, approvers), handles)))
        req = select("approvals", "pair", "reporter")
        pair = votes("reporter", ["owner", "maintainer"])
        self.assertTrue(all(valid(req, pair, handles)))
        for users in (["owner"], ["owner", "owner"], ["reporter", "maintainer"]):
            self.assertFalse(valid(req, votes("reporter", users), handles)[0])
        pair["approved_by"][0]["approved_at"] = "2026-02-02T03:04:05Z"
        self.assertFalse(valid(req, pair, handles)[0])
        self.assertTrue(all(valid(select("unapprove", "withdraw", "maintainer"),
                                  votes("maintainer", ["owner"]), handles)))
        self.assertTrue(all(valid(select("approvals", "advance"), votes("owner", ["owner"]), handles)))
        self.assertFalse(valid(select("approvals", "advance"), votes("owner", []), handles)[0])

    def test_reviewer_state_preserves_assignment(self):
        handles = {}
        for step, reader, state in (("assigned", "reporter", "unreviewed"), ("approved", "owner", "approved"),
                                    ("withdrawn", "reporter", "unapproved"), ("all", "owner", "approved")):
            req = select("reviewers", step, reader)
            row = dict(user=fixture.user("maintainer"), state=state, created_at=STAMP)
            self.assertTrue(all(valid(req, [row], handles)))
            if step != "assigned":
                for change in (dict(user=fixture.user("reporter")), dict(state="other"),
                               dict(created_at="2026-02-04T03:04:05Z")):
                    self.assertFalse(valid(req, [row | change], handles)[0])

    def test_participant_offsets_follow_the_verified_set(self):
        req = select("participants", "all")
        first = select("participants", "page.1")
        orders = {}
        users = [fixture.user(actor) for actor in ("maintainer", "owner")]
        self.assertFalse(valid(first, users[:1], {}, orders)[0])
        self.assertFalse(valid(req, users[:1] * 2, {}, orders)[0])
        self.assertTrue(all(valid(req, users, {}, orders)))
        self.assertTrue(all(valid(first, users[:1], {}, orders)))
        self.assertFalse(valid(first, users[1:], {}, orders)[0])
        self.assertTrue(all(valid(select("participants", "page.3"), [], {}, orders)))

    def test_commits_cannot_be_substituted_or_reordered(self):
        handles = history()
        req = select("commits", "all")
        rows = [commit("new"), commit("old")]
        self.assertTrue(all(valid(req, rows, handles)))
        self.assertFalse(valid(req, rows[::-1], handles)[0])
        for change in (dict(parent_ids=[SHA["main"]]), dict(committer_name="Other"),
                       dict(author_email="other@example.invalid"), dict(web_url=BASE + "/wrong")):
            self.assertFalse(valid(req, [rows[0] | change, rows[1]], handles)[0])
        self.assertTrue(all(valid(select("commits", "page.2"), rows[1:], handles)))
        self.assertFalse(valid(select("commits", "page.3"), rows[:1], handles)[0])
        with self.assertRaises(ValueError):
            mr.record(commit("new"), "new", handles)
        with self.assertRaises(ValueError):
            mr.record(dict(commit("old"), parent_ids=[]), "old", {"main": SHA["main"]})

    def test_context_retains_its_links_but_not_its_parents(self):
        handles = history()
        req = select("context_commits", "page.1")
        row = commit("alpha")
        self.assertTrue(all(valid(select("add", "pair"), [row, commit("beta")], handles)))
        detail = dict(row, parent_ids=None, commit_url=row["web_url"], commit_path=row["web_url"][len(BASE):],
                      author=None, author_gravatar_url=None, description_html="", title_html=row["title"],
                      signature_html=None, prev_commit_id=None, next_commit_id=None, pipeline_status_path=None)
        self.assertTrue(all(valid(req, [detail], handles)))
        for change in (dict(parent_ids=[SHA["main"]]), dict(commit_path="/foreign"), dict(id=SHA["temporary"])):
            self.assertFalse(valid(req, [detail | change], handles)[0])
        del detail["title_html"]
        self.assertEqual(valid(req, [detail], handles), (True, False))

    def test_description_selects_exact_closing_issue(self):
        req = select("closes_issues", "all")
        self.assertTrue(all(valid(req, [fixture.parent()], {})))
        self.assertFalse(valid(req, [fixture.parent("other_issue")], {})[0])
        self.assertFalse(valid(req, [], {})[0])
        self.assertTrue(all(valid(select("closes_issues", "empty", "reporter"), [], {})))

    def test_default_and_unidiff_require_matching_files_modes_and_hunks(self):
        file = dict(old_path="reaction.txt", new_path="reaction.txt", a_mode="0", b_mode="100644",
                    diff="@@ -0,0 +1 @@\n+revised\n", new_file=True, deleted_file=False, renamed_file=False,
                    collapsed=False, too_large=False, generated_file=False)
        row = dict(parent(), changes=[file], overflow=False)
        default, raw = select("changes", "default"), select("changes", "raw")
        self.assertTrue(all(valid(default, row, SHA)))
        self.assertFalse(valid(raw, row, SHA)[0])
        unidiff = dict(file, diff="--- /dev/null\n+++ b/reaction.txt\n" + file["diff"])
        self.assertTrue(all(valid(raw, dict(row, changes=[unidiff]), SHA)))
        for change in (dict(a_mode="100644"), dict(collapsed=True), dict(diff="@@ -0,0 +1 @@\n+other\n")):
            self.assertEqual(valid(default, dict(row, changes=[file | change]), SHA), (False, True))
        self.assertFalse(valid(default, dict(row, changes=[dict(file, generated_file=0)]), SHA)[1])
        self.assertFalse(valid(default, dict(row, overflow=True), SHA)[0])

    def test_alternate_get_checks_the_current_project_head_and_reviewer(self):
        req = select("approvals", "final", "reporter")
        for change in ({}, dict(sha=SHA["old"]), dict(project_id=43), dict(reviewers=[fixture.user("owner")]),
                       dict(description="Closes #2")):
            response = 200, {"content-type": "application/json"}, ledger.encode(parent() | change)
            with patch.object(mr, "exchange", return_value=response) as http:
                self.assertEqual(mr.alternate(Mock(base=BASE), "", req, IDS, SHA)[0], not change)
                self.assertEqual(http.call_args.args[2:],
                                 ("GET", "/api/v4/projects/t02-issuable-reactions%2Fsample/merge_requests/1", None))

    def test_only_one_changed_200_survives_rollup(self):
        req = select("approvals", "final", "reporter")
        handles = history()
        self.assertTrue(all(valid(select("approve", "current", "maintainer"),
                                  votes("maintainer", ["maintainer"]), handles)))
        row = votes("reporter", ["maintainer"])
        self.assertTrue(all(valid(req, row, handles)))
        body, shape = valid(req, dict(row, user_can_approve=True), handles)
        self.assertEqual((body, shape), (False, True))
        data = capture()
        i = list(mr.requests(True)).index(req)
        data["reloaded"][i] = mr.project(req, 200, True, [], body, shape, True, True)
        data["outcome"] = "difference"
        with self.assertRaises(ValueError):
            replay(data)
        data["unchanged"] = False
        _, links = replay(data)
        self.assertEqual(binding.route_gaps(links), {
            req["id"]: {"reloaded": {"t02.mr_review.approvals.reporter": ["reloaded.final"]}}})
        data["reloaded"][i]["differences"] = []
        with self.assertRaises(ValueError):
            replay(data)
        for missing in (None, 1):
            with self.assertRaises(ValueError):
                mr.project(req, 200, True, [], True, True, missing, True)
            with self.assertRaises(ValueError):
                mr.project(req, 200, True, [], True, True, True, missing)

    def test_moved_branch_cannot_be_masked_by_matching_http(self):
        expected = {"refs/heads/" + k: SHA[v] for k, v in mr.FINAL.items()}
        raw = "".join(f"{sha}\t{name}\n" for name, sha in expected.items())
        self.assertTrue(mr.refs.observe(lambda _: raw, expected)[0])
        self.assertFalse(mr.refs.observe(lambda _: raw.replace(SHA["new"], SHA["old"]), expected)[0])
        data = capture()
        req = select("approvals", "advance")
        index = list(mr.requests(False)).index(req)
        data["initial"][index] = mr.project(req, 200, True, [], True, True, False, True)
        data["outcome"] = "difference"
        _, links = replay(data)
        self.assertEqual(binding.route_gaps(links), {
            req["id"]: {"initial": {"t02.mr_review.approvals.owner": ["initial.advance"]}}})

    def test_changed_payload_invalidates_the_plan(self):
        data = capture()
        with patch.object(mr, "payload", return_value={"sha": SHA["old"]}):
            self.assertNotEqual(data["request_plan_sha256"], mr.digest())
            with self.assertRaises(ValueError):
                replay(data)

    def test_reject_incomplete_or_unpinned_replays(self):
        self.assertEqual(mr.digest(), binding.APPROVALS)
        with patch.object(rest, "git_blob", return_value=b"changed CE resource"):
            with self.assertRaises(ValueError):
                mr.check_ce(None)
        with self.assertRaises(ValueError):
            replay(dict(capture(), request_plan_sha256="0" * 64))
        with self.assertRaises(ValueError):
            replay(capture(), protection_scope=True)
        for phase in ("initial", "reloaded"):
            data = capture()
            data[phase].pop()
            with self.assertRaises(ValueError):
                replay(data)
