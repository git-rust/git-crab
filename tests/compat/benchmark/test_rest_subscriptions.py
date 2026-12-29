"""Role and identity controls for personal REST contracts."""
from unittest import TestCase
from unittest.mock import Mock, patch

import ledger
import rest
import rest_subscriptions as subs
import rest_tag_bindings as binding

BASE = "http://127.0.0.1:21111"
STAMP = "2026-01-02T03:04:05Z"
IDS = dict(project=42, group=44, other=43, issues=50, merge_requests=60, other_issue=49, spare=51, iid=1,
           owner=11, maintainer=12, reporter=13, outsider=14)


def select(name, step, role="owner"):
    return next(req for req in subs.requests(False)
                if (req["name"], req["step"], req["role"]) == (name, step, role))


def valid(req, row, handles, save=False):
    return subs.valid(req, ledger.encode(row), IDS, handles, BASE, save=save)


def user(role):
    return dict(id=IDS[role], username=subs.USERS[role], name="Name", state="active", avatar_url=BASE + "/avatar",
                web_url=BASE + "/" + subs.USERS[role], locked=False, bot=False)


def parent(kind="issues"):
    project = "other" if kind == "other_issue" else "project"
    path = subs.GROUP + "/other" if project == "other" else subs.PATH
    resource = "merge_requests" if kind == "merge_requests" else "issues"
    iid = 2 if kind == "spare" else 1
    browser = "work_items" if resource == "issues" else "merge_requests"
    row = dict(id=IDS[kind], project_id=IDS[project], iid=iid, created_at=STAMP, updated_at=STAMP,
               author=user("owner"), state="opened", title="Spare" if iid == 2 else subs.KINDS[resource],
               description=None, user_notes_count=0, upvotes=0, downvotes=0, labels=[], milestone=None,
               web_url=f"{BASE}/{path}/-/{browser}/{iid}")
    if resource == "issues":
        return dict(row, due_date=None, confidential=False, assignees=[])
    return dict(row, source_branch="reaction", target_branch="main", source_project_id=42, target_project_id=42,
                sha="1" * 40, merge_commit_sha=None, merge_status="can_be_merged", should_remove_source_branch=None,
                force_remove_source_branch=False, work_in_progress=False, merge_when_pipeline_succeeds=False,
                assignee=None, squash=False)


def todo(role="owner", kind="issues", identifier=91):
    obj = parent(kind)
    project = dict(id=42, description=None, name="sample", name_with_namespace=subs.GROUP + " / sample",
                   path="sample", path_with_namespace=subs.PATH, created_at=STAMP)
    return dict(id=identifier, author=user(role), target=obj, target_type=obj["title"], target_url=obj["web_url"],
                project=project, state="pending", action_name="marked", body=obj["title"], created_at=STAMP,
                updated_at=STAMP)


def capture():
    data = dict(format_version=1, ce_sha=ledger.CE, driver_dirty=False, driver_sha="2" * 40,
                source_sha_declared="3" * 40, binary_sha256="4" * 64, postgres="17.12", commit="5" * 40,
                stage="finished", outcome="local_match", paired=False, blocked_legs=list(ledger.LEGS),
                behavioral_passes=0, unchanged=True, request_plan_sha256=subs.digest(),
                routes=list(subs.ROUTES), mode=subs.MODE)
    for phase in ("initial", "reloaded"):
        rows = data[phase] = []
        for req in subs.requests(phase == "reloaded"):
            rows.append(subs.project(req, req["expected"], True, [], True,
                                     True if req["expected"] in (200, 201) else None,
                                     True if subs.cross_check(req) else None))
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, subscription_scope=True, **options)


class Subscriptions(TestCase):
    def test_schedule(self):
        plan = list(subs.requests(False))
        restart = list(subs.requests(True))
        self.assertEqual((len(subs.ROUTES), len(plan), len(restart)), (14, 183, 43))
        self.assertEqual(set(subs.ROUTES), {r["id"] for r in plan if r["expected"] < 300})
        self.assertEqual(plan[-len(restart):], restart)
        self.assertEqual(sum(map(subs.cross_check, restart)), 3)
        self.assertTrue(all(r["id"].startswith("GET ") for r in restart))
        self.assertEqual(len(plan), len({(r["id"], r["step"], r["role"]) for r in plan}))
        handles = {}
        for req in plan:
            method, path, _ = subs.target(req, IDS, handles)
            self.assertTrue(req["id"].startswith(method + " "))
            self.assertNotIn(":", path)
            if req["expected"] == 201 and (req["name"] == "link" or req["name"].endswith(".todo")):
                subs.remember(req, dict(id=100 + len(handles)), handles)
        cases, links = replay(capture())
        self.assertEqual((len(cases), len(links)), (70, 226))
        self.assertEqual(len(list(ledger.plan_steps(cases))), 226 * len(ledger.LEGS))
        self.assertEqual(binding.route_gaps(links), {})

    def test_bind_only_complete_groups_in_their_own_domains(self):
        cases, _ = replay(capture())
        for route, slug in subs.ROUTES.items():
            row = dict(id=route, kind="rest", domain=subs.DOMAINS[route], suite="T02", route_catalog=rest.CAPTURE,
                       disposition="required", exclusion=None, required_legs=list(ledger.LEGS),
                       fixture=None, roles=[], data_states=[], scenario_ids=[], clients=[])
            group = [c for c in cases if c["case_id"].startswith(f"t02.{slug}.")]
            patch_row = binding.bind(row, group, route)
            self.assertEqual(patch_row["roles"], sorted(subs.ROLES))
            with self.assertRaises(ValueError):
                binding.bind(row | patch_row, group, route)
            with self.assertRaises(ValueError):
                binding.bind(row, group[:-1], route)
            with self.assertRaises(ValueError):
                binding.bind(dict(row, domain="W03"), group, route)

    def test_iid_and_encoded_project(self):
        issue = select("issues.subscribe", "change", "reporter")
        self.assertEqual(subs.target(issue, IDS, {}),
                         ("POST", "/api/v4/projects/t02-issuable-reactions%2Fsample/issues/1/subscribe", None))
        review = select("merge_requests.todo", "create")
        self.assertEqual(subs.target(review, IDS, {}), ("POST", "/api/v4/projects/42/merge_requests/1/todo", None))
        link = select("link", "persistent")
        self.assertEqual(subs.target(link, IDS, {})[2], dict(target_project_id=43, target_issue_iid=1))
        self.assertEqual(subs.target(select("list", "combined", "reporter"), IDS, {})[1],
                         "/api/v4/todos?project_id=42&group_id=44&author_id=13&page=1&per_page=100")
        self.assertEqual(subs.target(select("list", "other.author"), IDS, {})[1],
                         "/api/v4/todos?author_id=13&page=1&per_page=1")

    def test_subscriptions_require_transition_and_exact_parent(self):
        for kind in subs.KINDS:
            for action in ("subscribe", "unsubscribe"):
                req = select(kind + "." + action, "change")
                row = dict(parent(kind), subscribed=action == "subscribe")
                self.assertEqual(valid(req, row, {}), (True, True))
                for change in (dict(subscribed=not row["subscribed"]), dict(subscribed=int(row["subscribed"])),
                               dict(id=1), dict(iid=True), dict(project_id=43), dict(author=user("reporter")),
                               dict(web_url=BASE + "/wrong")):
                    self.assertFalse(valid(req, row | change, {})[0])
                self.assertFalse(valid(req, dict(row, upvotes=True), {})[1])
                retry = select(req["name"], "repeat")
                self.assertEqual(retry["expected"], 304)
                self.assertEqual(subs.valid(retry, b"", IDS, {}, BASE), (True, None))
                self.assertEqual(valid(retry, row, {}), (False, None))
        self.assertEqual(select("merge_requests.subscribe", "denied", "reporter")["expected"], 403)
        self.assertEqual(select("merge_requests.todo", "create", "reporter")["expected"], 201)

    def test_default_ce_urls_and_counts_include_both_authored_merge_requests(self):
        req = select("issues.subscribe", "change")
        issue = dict(parent(), subscribed=True)
        self.assertTrue(all(valid(req, issue, {})))
        legacy = dict(issue, web_url=issue["web_url"].replace("/work_items/", "/issues/"))
        self.assertFalse(valid(req, legacy, {})[0])
        req = select("counts", "empty")
        counts = dict(todos=0, merge_requests=2, assigned_issues=0, assigned_merge_requests=2,
                      review_requested_merge_requests=0)
        self.assertTrue(all(valid(req, counts, {})))
        self.assertFalse(valid(req, dict(counts, assigned_merge_requests=0), {})[0])
        self.assertFalse(valid(select("counts", "empty", "reporter"), counts, {})[0])

    def test_todo_state_belongs_to_actor_and_target(self):
        handles = {}
        row = todo()
        req = select("issues.todo", "create")
        self.assertEqual(valid(req, row, handles, save=True), (True, True))
        peer = select("issues.todo", "create", "reporter")
        with self.assertRaises(ValueError):
            valid(peer, todo("reporter"), handles, save=True)
        self.assertEqual(valid(peer, todo("reporter", identifier=97), handles, save=True), (True, True))
        foreign = select("finish", "foreign", "reporter")
        self.assertEqual(subs.target(foreign, IDS, handles)[1], "/api/v4/todos/91/mark_as_done")
        self.assertEqual(valid(foreign, {"message": "404 Not found"}, handles), (True, None))
        finish = select("finish", "single")
        done = dict(row, state="done", updated_at="2026-01-03T03:04:05Z")
        self.assertEqual(valid(finish, done, handles), (True, True))
        for change in (dict(author=user("reporter")), dict(id=97), dict(state="pending"), dict(body="other"),
                       dict(target=parent("other_issue")), dict(target_url=BASE + "/wrong"), dict(target_type="Task"),
                       dict(created_at="2026-01-01T03:04:05Z"), dict(project=dict(row["project"], id=43))):
            self.assertFalse(valid(finish, done | change, handles)[0])
        self.assertFalse(valid(finish, dict(done, group={}), handles)[1])
        self.assertFalse(valid(finish, dict(done, project=dict(row["project"], description=1)), handles)[1])

    def test_filter_before_pagination_and_empty_tail(self):
        handles = {}
        issue, review = todo(), todo(kind="merge_requests", identifier=94)
        for kind, row in zip(subs.KINDS, (issue, review)):
            self.assertTrue(all(valid(select(kind + ".todo", "create"), row, handles, save=True)))
        for step, expected in (("full.1", [review]), ("full.2", [issue]), ("full.3", []),
                               ("issue", [issue]), ("other.project", []), ("combined", [review, issue]),
                               ("pending.1", [review]), ("done.1", [dict(issue, state="done")])):
            req = select("list", step)
            self.assertTrue(all(valid(req, expected, handles)))
            self.assertFalse(valid(req, [issue] if expected != [issue] else [review], handles)[0])
        partial = dict(review, target={"id": 60, "iid": 1})
        self.assertEqual(valid(select("list", "full.1"), [partial], handles), (False, False))
        self.assertEqual(valid(select("list", "invalid.state"), {"error": "state does not have a valid value"},
                               handles), (True, None))

    def test_pagination_rejects_lost_group_or_author_filter(self):
        req = select("list", "combined", "reporter")
        path = subs.target(req, IDS, {})[1]
        headers = {"x-page": "1", "x-per-page": "100", "x-total": "2", "x-total-pages": "1",
                   "x-next-page": "", "x-prev-page": ""}
        links = ", ".join(f'<{BASE}{path}>; rel="{rel}"' for rel in ("first", "last"))
        for candidate in (links, links.replace("group_id=44&", ""), links.replace("author_id=13", "author_id=11")):
            gap = subs.resource_pagination(dict(req, kind="personal", query=subs.query(req, IDS)),
                                           dict(headers, link=candidate), BASE, path, {})
            self.assertEqual(gap, [] if candidate == links else ["link"])
        zero = select("list", "zero")
        self.assertEqual(subs.target(zero, IDS, {})[1], "/api/v4/todos?per_page=0")
        self.assertTrue(valid(zero, {"error": "per_page has a value not allowed"}, {})[0])
        self.assertFalse(valid(zero, {"error": "per_page is invalid"}, {})[0])

    def test_cross_project_link_orientation_and_detached_link(self):
        handles = {}
        row = dict(id=123, source_issue=parent(), target_issue=parent("other_issue"), link_type="relates_to")
        self.assertEqual(valid(select("link", "persistent"), row, handles, save=True), (True, True))
        reverse = select("show", "reverse")
        self.assertEqual(subs.target(reverse, IDS, handles)[1], "/api/v4/projects/43/issues/1/links/123")
        self.assertTrue(valid(reverse, row, handles)[0])
        for change in (dict(id=True), dict(source_issue=parent("other_issue")), dict(target_issue=parent()),
                       dict(link_type="blocks"), dict(source_issue=row["target_issue"], target_issue=row["source_issue"])):
            self.assertFalse(valid(reverse, row | change, handles)[0])
        item = dict(parent(), issue_link_id=123, link_type="relates_to", link_created_at=STAMP, link_updated_at=STAMP)
        req = select("related", "reverse")
        self.assertTrue(all(valid(req, [item], handles)))
        self.assertFalse(valid(select("related", "forward"), [item], handles)[0])
        self.assertFalse(valid(req, [dict(item, issue_link_id=122)], handles)[0])
        self.assertFalse(valid(req, [dict(item, link_updated_at="invalid")], handles)[0])
        self.assertFalse(valid(select("related", "empty"), [item], handles)[0])
        self.assertEqual(valid(select("link", "conflict"), {"message": "Issue(s) already assigned"},
                               handles), (True, None))
        self.assertFalse(valid(select("link", "missing"), {"error": "target_project_id is missing"}, handles)[0])

    def test_alternate_get_checks_both_parent_states(self):
        req = select("counts", "final", "reporter")
        issue, review = dict(parent(), subscribed=True), dict(parent("merge_requests"), subscribed=False)
        for rows, expected in (((issue, review), True), ((dict(issue, subscribed=False), review), False),
                               ((issue, dict(review, subscribed=True)), False), ((review, issue), False)):
            replies = [(200, {"content-type": "application/json"}, ledger.encode(obj)) for obj in rows]
            with patch.object(subs, "exchange", side_effect=replies) as get:
                self.assertEqual(subs.alternate(Mock(base=BASE), "", req, IDS)[0], expected)
                self.assertEqual([x.args[3].split("/")[-2] for x in get.call_args_list], list(subs.KINDS))
        for missing in (None, 1):
            with self.assertRaises(ValueError):
                subs.project(req, 200, True, [], True, True, missing)

    def test_one_wrong_http_200_count_survives_rollup(self):
        req = select("counts", "final", "reporter")
        counts = dict(todos=1, merge_requests=0, assigned_issues=0, assigned_merge_requests=0,
                      review_requested_merge_requests=0)
        self.assertEqual(valid(req, counts, {}), (True, True))
        self.assertEqual(valid(req, dict(counts, todos=True), {}), (False, False))
        body, shape = valid(req, dict(counts, todos=2), {})
        self.assertEqual((body, shape), (False, True))
        data = capture()
        i = list(subs.requests(True)).index(req)
        data["reloaded"][i] = subs.project(req, 200, True, [], body, shape, True)
        data["outcome"] = "difference"
        with self.assertRaises(ValueError):
            replay(data)
        data["unchanged"] = False
        _, links = replay(data)
        self.assertEqual(binding.route_gaps(links), {
            req["id"]: {"reloaded": {"t02.personal.counts.reporter": ["reloaded.final"]}}})
        data["reloaded"][i]["differences"] = []
        with self.assertRaises(ValueError):
            replay(data)

    def test_reject_incomplete_or_unpinned_replays(self):
        self.assertEqual(subs.digest(), binding.SUBSCRIPTIONS)
        with patch.object(rest, "git_blob", return_value=b"changed CE resource"):
            with self.assertRaises(ValueError):
                subs.check_ce(None)
        with self.assertRaises(ValueError):
            replay(dict(capture(), request_plan_sha256="0" * 64))
        with self.assertRaises(ValueError):
            replay(capture(), protection_scope=True)
        for phase in ("initial", "reloaded"):
            data = capture()
            data[phase].pop()
            with self.assertRaises(ValueError):
                replay(data)
