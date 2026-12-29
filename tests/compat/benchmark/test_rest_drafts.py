"""Identity and evidence controls for draft reviews and real resource histories."""
from unittest import TestCase
from unittest.mock import Mock, patch

import ledger
import rest
import rest_drafts as d
import rest_tag_bindings as binding

BASE = "http://127.0.0.1:21111"
STAMP = "2026-01-02T03:04:05Z"
IDS = dict(project=42, group=44, other=43, issues=50, merge_requests=60, iid=1, label=81,
           milestone=90, milestone_iid=3, owner=11, maintainer=12, reporter=13, outsider=14)
HEADERS = {"content-type": "application/json"}


def select(name, step, role="owner"):
    return next(req for req in d.requests(False)
                if (req["name"], req["step"], req["role"]) == (name, step, role))


def valid(req, row, handles, save=False):
    return d.valid(req, ledger.encode(row), IDS, handles, save=save)


def user(role):
    return dict(id=IDS[role], username=d.personal.USERS[role], name="Name", state="active", avatar_url=BASE + "/avatar",
                web_url=BASE + "/" + d.personal.USERS[role])


def draft(ref="single", role="owner", identifier=200):
    return dict(id=identifier, note=d.TEXT[ref], author_id=IDS[role], merge_request_id=60, position=d.POSITION.copy(),
                discussion_id=None, line_code=None, commit_id=None, resolve_discussion=False)


def note(ref="edited", role="owner", identifier=300):
    row = dict(id=identifier, author=user(role), body=d.TEXT[ref], project_id=42, noteable_id=60,
               noteable_iid=1, noteable_type="MergeRequest", created_at=STAMP, updated_at=STAMP,
               internal=False, system=False, type=None, resolvable=False)
    if ref != "summary":
        row.update(type="DiscussionNote", resolvable=True, resolved=False, resolved_by=None, resolved_at=None)
    return row


def history(op="issue", second=False):
    kind, name = d.DETAILS[op]
    review = kind == d.REVIEW
    row = dict(id=402 if second else 401, user=user("maintainer" if second else "owner"), created_at=STAMP,
               resource_type="MergeRequest" if review else "Issue", resource_id=60 if review else 50)
    if name == "state":
        return dict(row, state="reopened" if second else "closed", source_commit=None, source_merge_request_id=None)
    row["action"] = "remove" if second else "add"
    if name == "label":
        return dict(row, label=dict(id=81, name="Reviewed", color="#123456", archived=False,
                                    text_color="#ffffff", description=None, description_html=None))
    return dict(row, state="opened", milestone=dict(id=90, project_id=42, iid=3, title="Next review", state="active",
                created_at=STAMP, updated_at=STAMP, description=None, start_date=None, due_date=None, expired=False,
                web_url=BASE + "/milestones/3"))


def handles():
    result = {}
    for op, (_, feed) in d.DETAILS.items():
        for i, action in enumerate(d.STATES if feed == "state" else ("add", "remove")):
            result[op, action] = history(op, i == 1)
    for index, req in enumerate(d.requests(False)):
        if req["expected"] == 201:
            result["draft", req["role"], req["ref"]] = 500 + index
    return result


def capture():
    data = dict(format_version=1, ce_sha=ledger.CE, driver_dirty=False, driver_sha="2" * 40,
                source_sha_declared="3" * 40, binary_sha256="4" * 64, postgres="17.12", commit="5" * 40,
                stage="finished", outcome="local_match", paired=False, blocked_legs=list(ledger.LEGS),
                behavioral_passes=0, unchanged=True, request_plan_sha256=d.digest(),
                routes=list(d.ROUTES), mode=d.MODE)
    for phase in ("initial", "reloaded"):
        rows = data[phase] = []
        for req in d.requests(phase == "reloaded"):
            rows.append(d.project(req, req["expected"], True, [], True, True if req["expected"] in (200, 201) else None,
                                  True if d.cross_check(req) else None, True if req.get("public") else None))
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, draft_scope=True, **options)


class Drafts(TestCase):
    def test_schedule(self):
        plan = list(d.requests(False))
        restart = list(d.requests(True))
        self.assertEqual((len(d.ROUTES), len(plan), len(restart)), (15, 247, 161))
        self.assertEqual(set(d.ROUTES), {r["id"] for r in plan if r["expected"] < 300})
        self.assertEqual(plan[-len(restart):], restart)
        self.assertTrue(all(r["id"].startswith("GET ") for r in restart))
        self.assertEqual(len(plan), len({(r["id"], r["step"], r["role"]) for r in plan}))
        index = handles()
        for req in plan:
            method, path, _ = d.target(req, IDS, index)
            self.assertTrue(req["id"].startswith(method + " "))
            self.assertNotIn(":", path)
        cases, links = replay(capture())
        self.assertEqual((len(cases), len(links)), (75, 408))
        self.assertEqual(len(list(ledger.plan_steps(cases))), 408 * len(ledger.LEGS))
        self.assertEqual(binding.route_gaps(links), {})

    def test_mix_neither_domains_nor_previous_bindings(self):
        cases, _ = replay(capture())
        for route, slug in d.ROUTES.items():
            domain = "W04" if "/issues/" in route else "W05"
            row = dict(id=route, kind="rest", domain=domain, suite="T02", route_catalog=rest.CAPTURE,
                       disposition="required", exclusion=None, required_legs=list(ledger.LEGS),
                       fixture=None, roles=[], data_states=[], scenario_ids=[], clients=[])
            group = [c for c in cases if c["case_id"].startswith(f"t02.{slug}.")]
            patch_row = binding.bind(row, group, route)
            self.assertEqual(patch_row["roles"], sorted(d.ROLES))
            with self.assertRaises(ValueError):
                binding.bind(row | patch_row, group, route)
            with self.assertRaises(ValueError):
                binding.bind(row, group[:-1], route)
            with self.assertRaises(ValueError):
                binding.bind(dict(row, domain="W05" if domain == "W04" else "W04"), group, route)

    def test_same_iid_and_identical_text_do_not_select_another_parent_or_author(self):
        index = handles()
        key = index["draft", "owner", "single"]
        method, path, body = d.target(select("edit", "foreign", "reporter"), IDS, index)
        self.assertEqual((method, path, body), ("PUT", "/api/v4/projects/" + d.GROUP +
                         f"%2Fsample/merge_requests/1/draft_notes/{key}", {"note": "Changed"}))
        self.assertEqual(d.target(select("publish", "wrong"), IDS, index)[1],
                         f"/api/v4/projects/43/merge_requests/1/draft_notes/{key}/publish")
        self.assertEqual(d.target(select("issue", "reopened.wrong"), IDS, index)[1],
                         "/api/v4/projects/43/issues/1/resource_state_events/402")
        self.assertEqual(sum(key.endswith("/:event_id") for key in d.ROUTES), 5)

    def test_draft_identity_and_absent_position(self):
        index = {}
        row = draft()
        self.assertTrue(all(valid(select("create", "single"), row, index, True)))
        with self.assertRaises(ValueError):
            valid(select("create", "first"), draft("first"), index, True)
        req = select("show", "original")
        for change in (dict(author_id=12), dict(id=True), dict(merge_request_id=1), dict(extra=123),
                       dict(discussion_id="a" * 40), dict(resolve_discussion=0), dict(position={}),
                       dict(position=dict(d.POSITION, new_line=1)), dict(note="Changed")):
            self.assertFalse(valid(req, row | change, index)[0])
        self.assertTrue(all(valid(select("edit", "correct"), draft("edited"), index)))
        self.assertFalse(valid(select("show", "corrected"), row, index)[0])

    def test_private_collection_is_a_bijection_without_an_order_requirement(self):
        index = handles()
        req = select("list", "private")
        rows = [draft(k, identifier=index["draft", "owner", k]) for k in reversed(req["visible"])]
        self.assertTrue(all(valid(req, rows, index)))
        for broken in (rows[1:], [rows[1], *rows[1:]], rows + [draft()], [dict(rows[0], author_id=12), *rows[1:]]):
            self.assertFalse(valid(req, broken, index)[0])
        self.assertFalse(valid(select("list", "other"), [draft()], index)[0])

    def test_no_content_and_error_envelopes(self):
        for req in d.requests(False):
            if req["expected"] == 204:
                self.assertEqual(d.valid(req, b"", IDS, {}), (True, None))
                self.assertEqual(valid(req, {}, {}), (False, None))
            if "error" in req:
                self.assertEqual(valid(req, req["error"], {}), (True, None))
                self.assertEqual(valid(req, dict(req["error"], draft=17), {}), (False, None))

    def test_published_text_is_owned_unique_stable_and_distinct_from_the_summary(self):
        expected = [["owner", "edited"], ["reporter", "edited"], ["reporter", "summary"]]
        rows = [note(), note(role="reporter", identifier=301), note("summary", "reporter", 302)]
        index = {}
        self.assertTrue(all(d.published(rows[::-1], expected, IDS, index)))
        for change in (dict(id=303), dict(id=301), dict(author=user("reporter")), dict(project_id=43),
                       dict(noteable_iid=True), dict(noteable_id=1), dict(body=d.TEXT["kept"]), dict(system=True),
                       dict(internal=True), dict(updated_at="2001-01-01T10:00:00Z")):
            self.assertFalse(d.published([rows[0] | change, *rows[1:]], expected, IDS, index)[0])
        self.assertFalse(d.published([*rows, note("trash", identifier=400)], expected, IDS, index)[0])
        self.assertFalse(d.published(rows, [], IDS, index)[0])
        for change in (dict(resolvable=False), dict(type=None), dict(resolved=True), dict(resolved_by="wrong")):
            self.assertEqual(d.published([rows[0] | change, *rows[1:]], expected, IDS, index), (True, False))
        self.assertEqual(d.published([*rows[:2], dict(rows[2], resolvable=True)], expected, IDS, index), (True, False))

    def test_public_read_and_parent_counter_must_agree(self):
        req = select("list", "remaining")
        origin = Mock(base=BASE)
        mr = dict(id=60, iid=1, title="MergeRequest", state="opened", project_id=42, author=user("owner"),
                  web_url=BASE + "/" + d.PATH + "/-/merge_requests/1", user_notes_count=1)
        for count, expected in ((1, True), (2, False), (True, False)):
            replies = [(200, HEADERS, ledger.encode([note()])), (200, HEADERS, ledger.encode(dict(mr, user_notes_count=count)))]
            with patch.object(d, "exchange", side_effect=replies) as get:
                result = d.alternate(origin, None, req, IDS, {})
                self.assertEqual(result[:2], (expected, True))
                self.assertIn("activity_filter=only_comments", get.call_args_list[0].args[3])
                self.assertTrue(get.call_args_list[1].args[3].endswith("/merge_requests/1"))

    def test_missing_event_pair_or_unconfirmed_transition_cannot_supply_an_id(self):
        def responses():
            for kind in (d.REVIEW, d.ISSUE):
                for _, payload in d.changes(kind, IDS["milestone"]):
                    row = dict(id=IDS[kind], project_id=42, iid=1, milestone=None,
                               state="closed" if payload.get("state_event") == "close" else "opened",
                               labels=[d.LABEL] if payload.get("labels") else [])
                    if payload.get("milestone_id"):
                        row.update(milestone=dict(id=90, title=d.TITLE))
                    yield row
                    yield row
            for op in d.DETAILS:
                yield [history(op), history(op, True)]
        bodies = list(responses())
        for pos, replacement in ((None, None), (1, dict(bodies[1], iid=True)), (3, dict(bodies[3], labels=[d.LABEL])),
                                 (5, dict(bodies[5], state="opened")), (16, []), (20, [history("state_event")])):
            trial = bodies.copy()
            if pos is not None:
                trial[pos] = replacement
            index = {}
            with patch.object(d, "fetch", side_effect=[(row, None) for row in trial]) as get:
                if pos is not None:
                    with self.assertRaises(ValueError):
                        d.transitions(None, d.personal.USERS, IDS, index)
                    self.assertEqual(get.call_count, pos + 1)
                    continue
                d.transitions(None, d.personal.USERS, IDS, index)
                self.assertEqual(get.call_count, 21)
                self.assertEqual(index["issue", "reopened"], history("issue", True))
                self.assertEqual(index["label"], [history("label_event"), history("label_event", True)])

    def test_histories_bind_user_resource_global_id_and_timestamp(self):
        for op, (_, feed) in d.DETAILS.items():
            first, second = history(op), history(op, True)
            self.assertIsNotNone(d.pair([second, first], op, IDS))
            self.assertIsNone(d.pair([first], op, IDS))
            for broken in (dict(second, id=first["id"]), dict(second, user=user("owner")),
                           dict(second, resource_id=1), dict(second, resource_type="Note"),
                           dict(second, created_at="2025-01-01T00:00:00Z"), dict(second, id=True), first):
                self.assertIsNone(d.pair([first, broken], op, IDS))
            req = select(op, "closed" if feed == "state" else "add")
            index = handles()
            self.assertTrue(all(valid(req, first, index)))
            for change in (dict(id=second["id"]), dict(created_at="2025-01-01T00:00:00Z"), dict(extra=True)):
                self.assertFalse(valid(req, first | change, index)[0])
            replies = [(200, HEADERS, ledger.encode([first, row])) for row in (second, dict(second, id=900))]
            with patch.object(d, "exchange", side_effect=replies):
                self.assertTrue(d.alternate(None, None, req, IDS, index)[0])
                self.assertFalse(d.alternate(None, None, req, IDS, index)[0])

    def test_resource_event_payloads_cannot_substitute_another_transition(self):
        for op, key in (("issue", "source_commit"), ("state_event", "source_merge_request_id")):
            self.assertFalse(d.event(history(op) | {key: 1}, op, "closed", IDS)[0])
        for op in ("label_event", "issue_label"):
            row = history(op)
            for change in (dict(name="Foreign"), dict(color="#ffff00"), dict(archived=0), dict(id=999)):
                self.assertFalse(d.event(dict(row, label=row["label"] | change), op, "add", IDS)[0])
        row = history("milestone_event")
        for change in (dict(project_id=43), dict(id=3), dict(title="Elsewhere"), dict(iid=1), dict(state="closed")):
            self.assertFalse(d.event(dict(row, milestone=row["milestone"] | change), "milestone_event", "add", IDS)[0])
        self.assertFalse(d.event(dict(row, state="closed"), "milestone_event", "add", IDS)[0])

    def test_event_page_must_match_complete_feed_order_and_identity(self):
        for name in d.EVENTS:
            op = name + "_event"
            rows = [history(op, True), history(op)]
            index = {name: rows}
            self.assertTrue(all(valid(select(name, "all"), rows, index)))
            self.assertFalse(valid(select(name, "all"), rows[::-1], index)[0])
            self.assertFalse(valid(select(name, "other"), rows, index)[0])
            for n in (1, 2, 3):
                req = select(name, f"page.{n}")
                self.assertTrue(all(valid(req, rows[n-1:n], index)))
                self.assertFalse(valid(req, [rows[n % 2]], index)[0])

    def test_one_changed_200_survives_rollup(self):
        req = select("show", "retained", "reporter")
        index = handles()
        row = draft("kept", "reporter", index["draft", "reporter", "kept"])
        self.assertTrue(all(valid(req, row, index)))
        body, shape = valid(req, dict(row, author_id=11), index)
        self.assertEqual((body, shape), (False, True))
        data = capture()
        i = list(d.requests(True)).index(req)
        data["reloaded"][i] = d.project(req, 200, True, [], body, shape, None, None)
        data["outcome"] = "difference"
        with self.assertRaises(ValueError):
            replay(data)
        data["unchanged"] = False
        _, links = replay(data)
        self.assertEqual(binding.route_gaps(links), {
            req["id"]: {"reloaded": {"t02.drafts.show.reporter": ["reloaded.retained"]}}})
        data["reloaded"][i]["differences"] = []
        with self.assertRaises(ValueError):
            replay(data)

    def test_thread_and_alternate_verdicts_are_independently_required(self):
        req = select("list", "final", "maintainer")
        for alternate, threads, expected in ((True, False, ["threads"]), (False, True, ["alternate"])):
            self.assertEqual(d.project(req, 200, True, [], True, True, alternate, threads)["differences"], expected)
        for bad in (None, 1):
            with self.assertRaises(ValueError):
                d.project(req, 200, True, [], True, True, bad, True)
            with self.assertRaises(ValueError):
                d.project(req, 200, True, [], True, True, True, bad)
        with self.assertRaises(ValueError):
            d.project(select("issue", "closed"), 200, True, [], True, True, True, True)

    def test_reject_incomplete_or_unpinned_replays(self):
        self.assertEqual(d.digest(), binding.DRAFTS)
        with patch.object(rest, "git_blob", return_value=b"changed CE resource"):
            with self.assertRaises(ValueError):
                d.check_ce(None)
        with patch.dict(d.TEXT, kept="Different private note"):
            self.assertNotEqual(d.digest(), binding.DRAFTS)
        with self.assertRaises(ValueError):
            replay(dict(capture(), request_plan_sha256="0" * 64))
        with self.assertRaises(ValueError):
            replay(capture(), approval_scope=True)
        for phase in ("initial", "reloaded"):
            data = capture()
            data[phase].pop()
            with self.assertRaises(ValueError):
                replay(data)
