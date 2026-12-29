"""Issue and MR note/award identity, ownership and restart controls."""
from unittest import TestCase
from unittest.mock import patch

import ledger
import rest
import rest_issuable_awards as awards
import rest_tag_bindings as binding

IDS = dict(project=45, other=46, owner=6, reporter=19, outsider=20, issues=21, merge_requests=23, iid=1)
HANDLES = {(kind, resource, ref): index for kind in awards.KINDS for resource in ("note", "award", "reaction")
           for index, ref in enumerate(awards.NOTES, 21)}
STAMP = "2026-01-02T03:04:05.001Z"


def select(resource, action, step, role="owner", kind="issues"):
    return next(req for req in awards.requests(False)
                if (req["kind"], req["resource"], req["action"], req["step"], req["role"])
                == (kind, resource, action, step, role))


def valid(req, row):
    return awards.valid(req, ledger.encode(row), IDS, HANDLES.copy())


def actor(role):
    return dict(id=IDS[role], username=awards.USERS[role], name="Name", state="active",
                avatar_url="https://example.test/avatar", web_url="https://example.test/profile")


def note(ref="first"):
    return dict(id=HANDLES["issues", "note", ref], created_at=STAMP, updated_at=STAMP,
                author=actor(awards.NOTES[ref]), project_id=45, noteable_id=21,
                noteable_type="Issue", noteable_iid=1, type=None, confidential=False,
                internal=False, system=False, resolvable=False,
                body=awards.note_text("issues", "edited" if ref == "second" else ref))


def award():
    return dict(id=21, name="rocket", user=actor("owner"), created_at=STAMP, updated_at=STAMP,
                awardable_id=21, awardable_type="Note", url=None)


def capture():
    data = dict(format_version=1, ce_sha=ledger.CE, driver_dirty=False, driver_sha="2" * 40,
                source_sha_declared="3" * 40, binary_sha256="4" * 64, postgres="17.12", commit="5" * 40,
                stage="finished", outcome="local_match", paired=False, blocked_legs=list(ledger.LEGS),
                behavioral_passes=0, unchanged=True, request_plan_sha256=awards.digest(),
                routes=list(awards.ROUTES), mode=awards.MODE)
    for phase in ("initial", "reloaded"):
        rows = data[phase] = []
        for req in awards.requests(phase == "reloaded"):
            rows.append(awards.project(req, req["expected"], True, [], True,
                                       True if req["expected"] in (200, 201) else None,
                                       True if awards.cross_check(req) else None))
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, award_scope=True, **options)


class IssuableAwards(TestCase):
    def test_schedule(self):
        plan = list(awards.requests(False))
        restart = list(awards.requests(True))
        self.assertEqual((len(awards.ROUTES), len(plan), len(restart)), (24, 182, 96))
        self.assertEqual(set(awards.ROUTES), {r["id"] for r in plan if r["expected"] < 300})
        self.assertEqual(plan[-len(restart):], restart)
        self.assertTrue(all(r["id"].startswith("GET ") for r in restart))
        self.assertEqual(len(plan), len({(r["id"], r["step"], r["role"]) for r in plan}))
        for action in ("create", "show"):
            self.assertNotIn(awards.route("issues", "note", action), awards.ROUTES)
        for req in plan:
            method, path = awards.target(req, IDS, HANDLES)
            self.assertTrue(req["id"].startswith(method + " "))
            self.assertNotIn(":", path)
        cases, links = replay(capture())
        self.assertEqual((len(cases), len(links)), (96, 278))
        self.assertEqual(len(list(ledger.plan_steps(cases))), 278 * len(ledger.LEGS))
        self.assertEqual(binding.route_gaps(links), {})

    def test_exact_f01_roles_and_domain(self):
        cases, _ = replay(capture())
        for route, slug in awards.ROUTES.items():
            row = dict(id=route, kind="rest", domain="W04" if "/issues/" in route else "W05",
                       suite="T02", route_catalog=rest.CAPTURE, disposition="required", exclusion=None,
                       required_legs=list(ledger.LEGS), fixture=None, roles=[], data_states=[], scenario_ids=[], clients=[])
            group = [c for c in cases if c["case_id"].startswith(f"t02.{slug}.")]
            patch_row = binding.bind(row, group, route)
            self.assertEqual(patch_row["roles"], sorted(awards.ROLES))
            with self.assertRaises(ValueError):
                binding.bind(row | patch_row, group, route)
            with self.assertRaises(ValueError):
                binding.bind(row, group[:-1], route)
            with self.assertRaises(ValueError):
                binding.bind(dict(row, domain="W06"), group, route)

    def test_distinct_parent_and_note_paths(self):
        owner = select("award", "show", "first")
        self.assertEqual(awards.target(owner, IDS, HANDLES), ("GET", "/api/v4/projects/45/issues/1/award_emoji/21"))
        path = awards.target(select("reaction", "show", "other.note"), IDS, HANDLES)[1]
        self.assertEqual(path, "/api/v4/projects/45/issues/1/notes/22/award_emoji/21")
        req = select("reaction", "show", "second", "reporter", "merge_requests")
        self.assertEqual(awards.target(req, IDS, HANDLES)[1],
                         "/api/v4/projects/t02-issuable-reactions%2Fsample/merge_requests/1/notes/21/award_emoji/22")
        self.assertIn("/projects/46/", awards.target(select("note", "delete", "other.project"), IDS, HANDLES)[1])

    def test_same_numeric_id_cannot_cross_target_or_author(self):
        req = select("reaction", "show", "first")
        self.assertEqual(valid(req, award()), (True, True))
        for change in (dict(awardable_type="Issue"), dict(awardable_id=22), dict(id=22), dict(name="heart"),
                       dict(user=actor("reporter")), dict(url="https://example.test/custom"),
                       dict(user=dict(actor("owner"), id=19)), dict(updated_at="2025-01-01T00:00:00Z")):
            self.assertEqual(valid(req, award() | change), (False, True))
        self.assertEqual(valid(req, dict(award(), awardable_id=True)), (False, False))
        self.assertEqual(valid(req, dict(award(), extra=1)), (True, False))

    def test_note_parent_and_iid_are_distinct(self):
        req = select("note", "list", "page.2")
        self.assertEqual(valid(req, [note()]), (True, True))
        for change in (dict(noteable_iid=21), dict(noteable_id=1), dict(project_id=46),
                       dict(noteable_type="MergeRequest"), dict(author=actor("reporter")),
                       dict(internal=True), dict(system=True), dict(type="DiscussionNote")):
            self.assertFalse(valid(req, [note() | change])[0])
        for change in (dict(noteable_iid=True), dict(project_id=45.0), dict(imported=1),
                       dict(author=dict(actor("owner"), avatar_url="bad")), dict(created_at="invalid"),
                       dict(commands_changes=[]), dict(extra=1)):
            self.assertFalse(valid(req, [note() | change])[1])

    def test_edited_note_and_order(self):
        req = select("note", "list", "ascending")
        self.assertEqual(valid(req, [note(), note("second")]), (True, True))
        self.assertFalse(valid(req, [note("second"), note()])[0])
        original = dict(note("second"), body=awards.note_text("issues", "second"))
        self.assertEqual(valid(req, [note(), original]), (False, True))
        self.assertEqual(valid(select("note", "list", "page.3"), []), (True, True))
        self.assertFalse(valid(select("reaction", "list", "other.note"), [award()])[0])

    def test_distinct_error_envelopes(self):
        for req, correct in (
            (select("award", "delete", "retry"), dict(message="404 Not found")),
            (select("award", "create", "duplicate"), dict(message="Name has already been taken")),
            (select("award", "create", "missing.name"), dict(error="name is missing")),
            (select("award", "delete", "denied", "anonymous"), dict(message="404 Project Not Found")),
            (select("note", "edit", "denied", "anonymous"), dict(message="401 Unauthorized")),
            (select("note", "edit", "not.author", "reporter"), dict(message="403 Forbidden")),
        ):
            self.assertEqual(valid(req, correct), (True, None))
            self.assertEqual(valid(req, dict(message="404 Not Found")), (False, None))
            self.assertEqual(valid(req, dict(correct, extra=1)), (False, None))
        delete = select("note", "delete", "remove")
        self.assertEqual(awards.valid(delete, b"", IDS, HANDLES), (True, None))
        self.assertEqual(awards.valid(delete, b"{}", IDS, HANDLES), (False, None))

    def test_handles_must_be_unique_within_target(self):
        req = select("reaction", "create", "seed.second", "reporter")
        for value in (True, 21, "22", None):
            with self.assertRaises(ValueError):
                awards.valid(req, ledger.encode(dict(award(), id=value)), IDS, HANDLES.copy(), save=True)

    def test_link_must_retain_parent_iid_and_consume_note_id(self):
        req = select("reaction", "list", "page.1", "reporter", "merge_requests")
        path = awards.target(req, IDS, HANDLES)[1]
        base = "http://127.0.0.1:21111"
        url = base + path.split("?")[0] + "?per_page=1&id=t02-issuable-reactions%2Fsample&merge_request_iid=1"
        link = ", ".join(f'<{url}&page={page}>; rel="{rel}"' for page, rel in ((1, "first"), (2, "last"), (2, "next")))
        headers = {"link": link, "x-page": "1", "x-per-page": "1", "x-total": "2",
                   "x-next-page": "2", "x-prev-page": "", "x-total-pages": "2"}
        self.assertEqual(awards.pagination(req, headers, base, path, IDS), [])
        for bad in (link.replace("merge_request_iid", "issue_iid"), link.replace("iid=1", "iid=23"),
                    link.replace("iid=1", "iid=1&note_id=21"), link.replace("21111", "22222")):
            self.assertEqual(awards.pagination(req, dict(headers, link=bad), base, path, IDS), ["link"])

    def test_parent_vote_readback(self):
        for kind in awards.KINDS:
            parent = dict(id=IDS[kind], project_id=45, iid=1, user_notes_count=2, title=awards.KINDS[kind],
                          upvotes=2 if kind == "issues" else 0, downvotes=0 if kind == "issues" else 2)
            self.assertTrue(awards.counters(ledger.encode(parent), kind, IDS))
            for change in (dict(id=1), dict(iid=True), dict(project_id=46), dict(user_notes_count=3),
                           dict(downvotes=1), dict(upvotes=False)):
                self.assertFalse(awards.counters(ledger.encode(parent | change), kind, IDS))

    def test_one_role_only_alternate_gap(self):
        data = capture()
        req = select("award", "list", "page.1", "reporter", "merge_requests")
        index = list(awards.requests(True)).index(req)
        data["reloaded"][index] = awards.project(req, 200, True, [], True, True, False)
        data["outcome"] = "difference"
        with self.assertRaises(ValueError):
            replay(data)
        data["unchanged"] = False
        _, links = replay(data)
        self.assertEqual(binding.route_gaps(links), {
            req["id"]: {"reloaded": {"t02.issuable.merge_requests.award.list.reporter": ["reloaded.page.1"]}}})

    def test_http_200_wrong_actor_is_a_route_gap(self):
        data = capture()
        req = select("reaction", "show", "first", "reporter")
        index = list(awards.requests(True)).index(req)
        body, shape = valid(req, dict(award(), user=actor("reporter")))
        data["reloaded"][index] = awards.project(req, 200, True, [], body, shape, None)
        data.update(unchanged=False, outcome="difference")
        _, links = replay(data)
        self.assertEqual(binding.route_gaps(links), {
            req["id"]: {"reloaded": {"t02.issuable.issues.reaction.show.reporter": ["reloaded.first"]}}})
        data["reloaded"][index]["differences"] = []
        with self.assertRaises(ValueError):
            replay(data)

    def test_reject_incomplete_replay_or_missing_alternate(self):
        with self.assertRaises(ValueError):
            replay(capture(), time_scope=True)
        for phase in ("initial", "reloaded"):
            data = capture()
            data[phase].pop()
            with self.assertRaises(ValueError):
                replay(data)
        for bad in (None, 1):
            with self.assertRaises(ValueError):
                awards.project(select("note", "list", "page.1"), 200, True, [], True, True, bad)

    def test_ce_pins_and_request_digest(self):
        self.assertEqual(awards.digest(), binding.ISSUABLE_AWARDS)
        with patch.object(rest, "git_blob", return_value=b"changed CE resource"):
            with self.assertRaises(ValueError):
                awards.check_ce(None)
        with self.assertRaises(ValueError):
            replay(dict(capture(), request_plan_sha256="0" * 64))
