"""Contract controls for inherited scopes, distinct project IDs and filtered totals."""
from unittest import TestCase
from unittest.mock import Mock, patch

import ledger
import rest
import rest_group_issues as index
import rest_tag_bindings as binding

BASE = "http://127.0.0.1:21111"
STAMP = "2026-01-02T03:04:05Z"
IDS = dict(project=42, group=44, outside=43, child=51, nested=52, owner=11, maintainer=12, reporter=13, guest=14, outsider=15)
HEADERS = {"content-type": "application/json"}


def select(name, step, role="reporter"):
    return next(req for req in index.requests(False)
                if (req["name"], req["step"], req["role"]) == (name, step, role))


def valid(req, row, handles):
    return index.valid(req, ledger.encode(row), IDS, handles, BASE)


def user(role):
    return dict(id=IDS[role], username=index.USERS[role], name="Name", state="active", avatar_url=BASE + "/avatar",
                web_url=BASE + "/" + index.USERS[role], locked=False, bot=False)


def handles():
    result = {"note": 121}
    for kind, keys in ((index.ISSUE, index.ISSUES | index.SPARES), (index.REVIEW, index.REVIEWS)):
        for i, key in enumerate(keys, 81):
            result[kind, key] = dict(id=i, created_at=STAMP, sha=f"{i:040x}")
    return result


def entity(key, *, mr=False, simple=False):
    project, iid, author, title = (index.REVIEWS if mr else index.ISSUES)[key]
    fixture = handles()[index.REVIEW if mr else index.ISSUE, key]
    route = "merge_requests" if mr else "work_items"
    row = dict(id=fixture["id"], iid=iid, project_id=IDS[project], title=title,
               state="closed" if key in index.CLOSED else "opened", created_at=STAMP, updated_at=STAMP,
               description="Closes #1" if mr and key == "linked" else "Group index",
               web_url=f"{BASE}/{index.PROJECTS[project]}/-/{route}/{iid}")
    if simple:
        return row
    row.update(author=user(author), labels=[], milestone=None, upvotes=0, downvotes=0, user_notes_count=0)
    if mr:
        return dict(row, source_branch="sibling" if key == "sibling" else "review", target_branch="main", source_project_id=IDS[project],
                    target_project_id=IDS[project], sha=fixture["sha"], merge_commit_sha=None, merge_status="can_be_merged",
                    should_remove_source_branch=None, force_remove_source_branch=False, work_in_progress=False,
                    merge_when_pipeline_succeeds=False, assignee=None, squash=False,
                    reviewers=[user("maintainer")] if key == "linked" else [])
    linked = key == "linked"
    row.update(assignees=[user("reporter")] if linked else [], user_notes_count=int(linked), issue_type="issue",
               due_date=None, confidential=key in ("private", "restricted"))
    return row


def capture():
    data = dict(format_version=1, ce_sha=ledger.CE, driver_dirty=False, driver_sha="2" * 40,
                source_sha_declared="3" * 40, binary_sha256="4" * 64, postgres="17.12", commit="5" * 40,
                stage="finished", outcome="local_match", paired=False, blocked_legs=list(ledger.LEGS),
                behavioral_passes=0, unchanged=True, request_plan_sha256=index.digest(),
                routes=list(index.ROUTES), mode=index.MODE)
    for phase in ("initial", "reloaded"):
        rows = data[phase] = []
        for req in index.requests(phase == "reloaded"):
            rows.append(index.project(req, req["expected"], True, [], True, True if req["expected"] == 200 else None,
                                      True if index.cross_check(req) else None))
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, index_scope=True, **options)


class GroupIssues(TestCase):
    def test_schedule(self):
        plan = list(index.requests(False))
        restart = list(index.requests(True))
        self.assertEqual((len(index.ROUTES), len(plan), len(restart)), (11, 322, 311))
        self.assertEqual(set(index.ROUTES), {r["id"] for r in plan if r["expected"] < 300})
        self.assertEqual(plan[-len(restart):], restart)
        self.assertTrue(all(r["id"].startswith("GET ") for r in restart))
        self.assertEqual(len(plan), len({(r["id"], r["step"], r["role"]) for r in plan}))
        for req in plan:
            method, path, _ = index.target(req, IDS, handles())
            self.assertTrue(req["id"].startswith(method + " "))
            self.assertNotIn(":", path)
        cases, links = replay(capture())
        self.assertEqual((len(cases), len(links)), (67, 633))
        self.assertEqual(len(list(ledger.plan_steps(cases))), 633 * len(ledger.LEGS))
        self.assertEqual(binding.route_gaps(links), {})

    def test_admin_case_only_for_global_issue_detail(self):
        cases, _ = replay(capture())
        for route, slug in index.ROUTES.items():
            row = dict(id=route, kind="rest", domain=index.DOMAINS[route], suite="T02", route_catalog=rest.CAPTURE,
                       disposition="required", exclusion=None, required_legs=list(ledger.LEGS),
                       fixture=None, roles=[], data_states=[], scenario_ids=[], clients=[])
            group = [c for c in cases if c["case_id"].startswith(f"t02.{slug}.")]
            patch_row = binding.bind(row, group, route)
            roles = list(index.ROLES) + (["admin"] if route == "GET /issues/:id" else [])
            self.assertEqual(patch_row["roles"], sorted(roles))
            with self.assertRaises(ValueError):
                binding.bind(row | patch_row, group, route)
            with self.assertRaises(ValueError):
                binding.bind(row, group[:-1], route)

    def test_distinguish_paths_and_global_issue_id(self):
        result = index.target(select("group", "child"), IDS, handles())
        self.assertIn("/groups/t02-issue-index%2Fchild/issues?", result[1])
        self.assertIn("/groups/51/issues?", index.target(select("group", "child", "owner"), IDS, handles())[1])
        self.assertEqual(index.target(select("detail", "linked", "admin"), IDS, handles())[1], "/api/v4/issues/82")
        self.assertEqual(index.target(select("delete", "own"), IDS, handles())[1],
                         "/api/v4/projects/t02-issue-index%2Fsample/issues/6")
        self.assertIn("author_id=12", index.target(select("issues", "author"), IDS, handles())[1])

    def test_visibility_precedes_pagination(self):
        for role in ("guest", "reporter", "owner"):
            expected = ["linked", "finished", "team"] if role == "guest" else [
                "linked", "private", "finished", "team", "restricted"]
            self.assertEqual(select("group", "all", role)["visible"], expected)
            self.assertEqual(select("issues", "all", role)["visible"], (["outside"] if role == "owner" else []) + expected)
            self.assertEqual(select("team", "all", role)["visible"], [] if role == "guest" else ["linked", "sibling", "child"])
        self.assertEqual(select("issues", "default")["visible"], ["team"])
        self.assertEqual(select("group", "child")["visible"], ["private", "team"])
        self.assertEqual(select("issues", "all", "outsider")["visible"], [])
        self.assertEqual(select("issues", "default", "anonymous")["expected"], 401)
        self.assertEqual(select("issues", "all", "anonymous")["visible"], [])
        for name in ("group", "issues"):
            self.assertTrue(all(valid(select(name, "search.2"), [entity("team")], handles())))
            self.assertFalse(valid(select(name, "search.2"), [entity("linked")], handles())[0])
            self.assertFalse(valid(select(name, "search.3"), [entity("team")], handles())[0])

    def test_same_title_iid_and_wrong_project_or_global_id(self):
        req = select("group", "page.1")
        row = entity("linked")
        self.assertTrue(all(valid(req, [row], handles())))
        for change in (dict(id=81), dict(project_id=43), dict(iid=True), dict(author=user("maintainer")),
                       dict(confidential=True), dict(assignees=[]), dict(created_at="2025-01-01T10:00:00Z"),
                       dict(user_notes_count=True), dict(user_notes_count=0), dict(assignees=[user("guest")])):
            self.assertFalse(all(valid(req, [row | change], handles())))
        self.assertFalse(valid(req, [entity("outside")], handles())[0])
        self.assertFalse(valid(select("group", "child"), [entity("team"), entity("private")], handles())[0])
        self.assertTrue(all(valid(select("detail", "linked", "admin"), row, handles())))

    def test_explicit_and_default_review_sort_must_follow_creation_order(self):
        default = select("team", "default")
        ascending = select("team", "all")
        rows = [entity(k, mr=True) for k in ("linked", "sibling", "child")]
        self.assertEqual([r["iid"] for r in rows], [1, 2, 1])
        self.assertTrue(all(valid(default, rows[::-1], handles())))
        self.assertTrue(all(valid(ascending, rows, handles())))
        self.assertFalse(valid(default, [rows[1], rows[2], rows[0]], handles())[0])
        self.assertFalse(valid(ascending, rows[::-1], handles())[0])
        self.assertNotIn("order_by", default["query"])
        self.assertEqual(ascending["query"]["order_by"], "created_at")
        for change in (dict(sha="a" * 40), dict(reviewers=[]), dict(author=user("guest")),
                       dict(source_branch="sibling"), dict(target_project_id=43)):
            self.assertFalse(all(valid(ascending, [rows[0] | change, *rows[1:]], handles())))
        rows[0].pop("merge_status")
        self.assertEqual(valid(ascending, rows, handles()), (True, False))

    def test_simple_reviews_expose_exactly_the_small_projection(self):
        req = select("reviews", "simple")
        rows = [entity(k, mr=True, simple=True) for k in req["visible"]]
        self.assertTrue(all(valid(req, rows, handles())))
        self.assertFalse(valid(req, [dict(rows[0], author=user("owner")), *rows[1:]], handles())[1])
        self.assertFalse(valid(req, [dict(rows[0], title="Changed"), *rows[1:]], handles())[0])
        self.assertFalse(valid(select("reviews", "all"), rows, handles())[1])

    def test_statistics_count_all_states_and_enforce_exact_types(self):
        for name, total, closed in (("totals", 5, 2), ("statistics", 5, 2), ("project", 3, 1)):
            req = select(name, "closed")
            counts = dict(all=total, closed=closed, opened=total-closed)
            self.assertEqual(req["query"]["state"], "closed")
            self.assertTrue(all(valid(req, dict(statistics=dict(counts=counts)), handles())))
            for change in (dict(closed=True), dict(opened=-1), dict(extra=1), dict(all=closed), dict(opened=closed)):
                self.assertFalse(valid(req, dict(statistics=dict(counts=counts | change)), handles())[0])
            self.assertFalse(valid(req, dict(statistics=dict(counts=counts, extra=[])), handles())[0])
        self.assertEqual(select("group", "closed")["visible"], ["private", "finished"])
        self.assertEqual(select("totals", "confidential")["visible"], ["private", "restricted"])
        self.assertEqual(select("totals", "default", "guest")["visible"], ["team", "finished", "linked"])

    def test_statistics_requery_filters_without_state(self):
        req = select("totals", "closed")
        rows = [entity(key) for key in req["visible"]]
        results = [(200, HEADERS, ledger.encode(items)) for items in (rows, rows[:-1])]
        with patch.object(index, "exchange", side_effect=results) as read:
            self.assertTrue(index.alternate(Mock(base=BASE), index.USERS, req, IDS, handles())[0])
            self.assertFalse(index.alternate(Mock(base=BASE), index.USERS, req, IDS, handles())[0])
            path = read.call_args.args[3]
            self.assertIn("/groups/t02-issue-index/issues?", path)
            self.assertIn("scope=all", path)
            self.assertNotIn("state=", path)

    def test_participants_track_the_whole_validated_order(self):
        req = select("participants", "all")
        rows = [user("maintainer"), user("owner"), user("reporter")]
        state = handles()
        self.assertFalse(valid(req, [rows[0], rows[2], rows[2]], state)[0])
        self.assertFalse(valid(select("participants", "page.1"), [rows[0]], state)[0])
        self.assertTrue(all(valid(req, rows, state)))
        for n in (1, 2, 3, 4):
            one = select("participants", f"page.{n}")
            self.assertTrue(all(valid(one, rows[n-1:n], state)))
            self.assertFalse(valid(one, rows[n % 3:n % 3+1], state)[0])
        self.assertFalse(valid(req, rows[::-1], state)[0])
        self.assertFalse(valid(req, [dict(rows[0], username="foreign"), *rows[1:]], state)[0])

    def test_closure_and_participant_controls_are_independent_reads(self):
        note = dict(id=121, body=index.COMMENT, author=user("maintainer"), noteable_id=82, system=False)
        closing = select("closing", "all")
        participants = select("participants", "all")
        replies = [(200, HEADERS, ledger.encode(obj)) for obj in
                   (note, dict(note, noteable_id=81), [entity("linked")], [entity("outside")])]
        with patch.object(index, "exchange", side_effect=replies) as read:
            for req in (participants, closing):
                self.assertTrue(index.alternate(Mock(base=BASE), index.USERS, req, IDS, handles())[0])
                self.assertFalse(index.alternate(Mock(base=BASE), index.USERS, req, IDS, handles())[0])
            self.assertEqual(read.call_args_list[0].args[3], "/api/v4/projects/42/issues/1/notes/121")
            self.assertEqual(read.call_args_list[2].args[3], "/api/v4/projects/42/merge_requests/1/closes_issues")
        self.assertTrue(all(valid(closing, [entity("linked", mr=True)], handles())))
        self.assertFalse(valid(closing, [entity("child", mr=True)], handles())[0])
        self.assertTrue(all(valid(select("closing", "all", "guest"), [], handles())))

    def test_wrong_role_deletion_and_persistent_absence(self):
        denied = select("delete", "denied", "guest")
        own = select("delete", "own", "owner")
        self.assertEqual(denied["expected"], 403)
        self.assertEqual(index.valid(own, b"", IDS, handles(), BASE), (True, None))
        self.assertEqual(valid(own, {}, handles()), (False, None))
        spare = dict(id=handles()[index.ISSUE, "unused"]["id"], iid=4, project_id=42, title="Remove me")
        missing = dict(message="404 Not found")
        present = (200, HEADERS, ledger.encode(spare))
        absent = (404, HEADERS, ledger.encode(missing))
        with patch.object(index, "exchange", side_effect=[present, absent, absent, present, absent, absent, absent]) as read:
            for req in (denied, own):
                self.assertTrue(index.alternate(None, index.USERS, req, IDS, handles())[0])
                self.assertFalse(index.alternate(None, index.USERS, req, IDS, handles())[0])
            self.assertTrue(index.alternate(None, index.USERS, select("group", "all"), IDS, handles())[0])
            self.assertTrue(all(call.args[1] == index.USERS["owner"] for call in read.call_args_list[:4]))
            self.assertEqual([call.args[3][-1] for call in read.call_args_list[-3:]], ["4", "5", "6"])

    def test_exact_errors_and_invalid_json(self):
        for req in index.requests(False):
            if "error" in req:
                self.assertEqual(valid(req, req["error"], {}), (True, None))
                self.assertEqual(valid(req, dict(req["error"], extra=True), {}), (False, None))
        self.assertEqual(index.valid(select("group", "all"), b"[", IDS, {}, BASE), (False, False))
        self.assertEqual(index.valid(select("detail", "restricted"), b"...", IDS, {}, BASE), (False, None))

    def test_one_changed_count_survives_case_and_route_rollup(self):
        req = select("totals", "all")
        value = dict(statistics=dict(counts=dict(all=5, closed=2, opened=3)))
        self.assertTrue(all(valid(req, value, handles())))
        value["statistics"]["counts"]["closed"] = 1
        body, shape = valid(req, value, handles())
        self.assertEqual((body, shape), (False, True))
        data = capture()
        i = list(index.requests(True)).index(req)
        data["reloaded"][i] = index.project(req, 200, True, [], body, shape, True)
        data["outcome"] = "difference"
        with self.assertRaises(ValueError):
            replay(data)
        data["unchanged"] = False
        _, links = replay(data)
        self.assertEqual(binding.route_gaps(links), {
            req["id"]: {"reloaded": {"t02.index.totals.reporter": ["reloaded.all"]}}})
        data["reloaded"][i]["differences"] = []
        with self.assertRaises(ValueError):
            replay(data)
        for bad in (None, 1):
            with self.assertRaises(ValueError):
                index.project(req, 200, True, [], True, True, bad)

    def test_reject_incomplete_or_unpinned_replays(self):
        self.assertEqual(index.digest(), binding.INDEXES)
        with patch.object(rest, "git_blob", return_value=b"changed CE resource"):
            with self.assertRaises(ValueError):
                index.check_ce(None)
        with patch.object(index, "CONFIDENTIAL", ("private",)):
            self.assertNotEqual(index.digest(), binding.INDEXES)
        with self.assertRaises(ValueError):
            replay(dict(capture(), request_plan_sha256="0" * 64))
        with self.assertRaises(ValueError):
            replay(capture(), draft_scope=True)
        for phase in ("initial", "reloaded"):
            data = capture()
            data[phase].pop()
            with self.assertRaises(ValueError):
                replay(data)
