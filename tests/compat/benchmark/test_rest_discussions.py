"""Discussion identity, parent isolation and role-specific replay checks."""
from unittest import TestCase
from unittest.mock import patch

import ledger
import rest
import rest_discussions as threads
import rest_tag_bindings as binding

IDS = dict(project=45, other=46, owner=6, reporter=19, outsider=20, issues=21, merge_requests=23, iid=1)
HANDLES = dict(main="a" * 40, reaction="b" * 40)
for kind in threads.KINDS:
    HANDLES[kind, "thread", "root"] = "c" * 40
    HANDLES[kind, "thread", "spare"] = "d" * 40
    for index, key in enumerate(("root", "spare", "reply", "trash"), 11):
        HANDLES[kind, key] = index
STAMP = "2026-01-02T03:04:05.001Z"


def select(action, step, role="owner", kind="issues"):
    return next(req for req in threads.requests(False)
                if (req["kind"], req["action"], req["step"], req["role"]) == (kind, action, step, role))


def valid(req, row):
    return threads.valid(req, ledger.encode(row), IDS, HANDLES.copy())


def actor(role):
    return dict(id=IDS[role], username=threads.USERS[role], name="Name", state="active",
                avatar_url=None, web_url="https://example.test/profile")


def note(ref="root", kind="issues", resolved=True):
    row = dict(id=HANDLES[kind, ref], created_at=STAMP, updated_at=STAMP, author=actor(threads.AUTHOR[ref]),
               project_id=45, noteable_id=IDS.get(kind), noteable_type=threads.KINDS[kind],
               noteable_iid=None if kind == "commits" else 1, type="DiscussionNote", imported=False,
               imported_from="none", commands_changes={}, confidential=False, internal=False, system=False,
               resolvable=kind != "commits", body=threads.text(kind, "edited" if ref == "reply" else ref))
    if kind != "commits":
        done = resolved and kind == "issues" and ref != "spare"
        row.update(resolved=done, resolved_by=actor("owner") if done else None, resolved_at=STAMP if done else None)
    return row


def discussion(resolved=True):
    return dict(id="c" * 40, individual_note=False, resolvable=True, resolved=resolved,
                notes=[note(resolved=resolved), note("reply", resolved=resolved)])


def capture():
    data = dict(format_version=1, ce_sha=ledger.CE, driver_dirty=False, driver_sha="2" * 40,
                source_sha_declared="3" * 40, binary_sha256="4" * 64, postgres="17.12", commit="5" * 40,
                stage="finished", outcome="local_match", paired=False, blocked_legs=list(ledger.LEGS),
                behavioral_passes=0, unchanged=True, request_plan_sha256=threads.digest(),
                routes=list(threads.ROUTES), mode=threads.MODE)
    for phase in ("initial", "reloaded"):
        rows = data[phase] = []
        for req in threads.requests(phase == "reloaded"):
            rows.append(threads.project(req, req["expected"], True, [], True,
                                        True if req["expected"] in (200, 201) else None,
                                        True if threads.cross_check(req) else None))
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, thread_scope=True, **options)


class Discussions(TestCase):
    def test_schedule(self):
        plan = list(threads.requests(False))
        restart = list(threads.requests(True))
        self.assertEqual((len(threads.ROUTES), len(plan), len(restart)), (22, 150, 78))
        self.assertEqual(set(threads.ROUTES), {r["id"] for r in plan if r["expected"] < 300})
        self.assertEqual(plan[-len(restart):], restart)
        self.assertEqual(sum(map(threads.cross_check, restart)), 12)
        self.assertTrue(all(r["id"].startswith("GET ") for r in restart))
        self.assertEqual(len(plan), len({(r["id"], r["step"], r["role"]) for r in plan}))
        for action in ("list", "show", "create", "resolve", "reply"):
            self.assertNotIn(threads.route("merge_requests", action), threads.ROUTES)
        for req in plan:
            method, path = threads.target(req, IDS, HANDLES)
            self.assertTrue(req["id"].startswith(method + " "))
            self.assertNotIn(":", path)
        cases, links = replay(capture())
        self.assertEqual((len(cases), len(links)), (88, 228))
        self.assertEqual(len(list(ledger.plan_steps(cases))), 228 * len(ledger.LEGS))
        self.assertEqual(binding.route_gaps(links), {})

    def test_f01_exact_roles_and_domain(self):
        cases, _ = replay(capture())
        for route, slug in threads.ROUTES.items():
            domain = "W04" if "/issues/" in route else "W05" if "/merge_requests/" in route else "W03"
            row = dict(id=route, kind="rest", domain=domain, suite="T02", route_catalog=rest.CAPTURE,
                       disposition="required", exclusion=None, required_legs=list(ledger.LEGS),
                       fixture=None, roles=[], data_states=[], scenario_ids=[], clients=[])
            group = [c for c in cases if c["case_id"].startswith(f"t02.{slug}.")]
            patch_row = binding.bind(row, group, route)
            self.assertEqual(patch_row["roles"], sorted(threads.ROLES))
            with self.assertRaises(ValueError):
                binding.bind(row | patch_row, group, route)
            with self.assertRaises(ValueError):
                binding.bind(row, group[:-1], route)
            with self.assertRaises(ValueError):
                binding.bind(dict(row, domain="W06"), group, route)

    def test_distinct_parents_and_discussions(self):
        def path(*args, **kwargs):
            return threads.target(select("note", *args, **kwargs), IDS, HANDLES)[1]

        self.assertEqual(path("other.thread"), f"/api/v4/projects/45/issues/1/discussions/{'d' * 40}/notes/13")
        self.assertIn("/projects/46/issues/1/", path("other.parent"))
        self.assertIn("/projects/45/repository/commits/" + "a" * 40, path("other.parent", kind="commits"))
        self.assertIn("/projects/45/repository/commits/" + "b" * 40, path("root", kind="commits"))
        self.assertIn("t02-issuable-reactions%2Fsample/merge_requests/1/", path("reply", "reporter", "merge_requests"))
        self.assertEqual(valid(select("note", "other.thread"), note("reply")), (True, True))
        self.assertEqual(valid(select("note", "other.thread"), note("spare")), (False, True))

    def test_parent_ids_actor_text_and_order(self):
        req = select("notes", "root")
        self.assertEqual(valid(req, [note(), note("reply")]), (True, True))
        self.assertEqual(valid(req, [note("reply"), note()]), (False, True))
        for change in (dict(noteable_iid=21), dict(noteable_id=1), dict(project_id=46),
                       dict(noteable_type="MergeRequest"), dict(author=actor("owner")),
                       dict(internal=True), dict(system=True), dict(type="DiffNote"),
                       dict(body=threads.text("issues", "reply")), dict(updated_at="2025-01-01T00:00:00Z")):
            self.assertEqual(valid(req, [note(), note("reply") | change]), (False, True))
        for bad in ([note()], [note(), None], [note(), note("reply"), note("trash")], {}):
            self.assertEqual(valid(req, bad), (False, False))

    def test_exact_pinned_note_fields(self):
        req = select("note", "root")
        for change in (dict(noteable_iid=True), dict(project_id=45.0), dict(imported=1),
                       dict(author=dict(actor("owner"), avatar_url=0)), dict(created_at="invalid"),
                       dict(commands_changes=[]), dict(extra=1), dict(resolved_by="owner")):
            self.assertFalse(valid(req, note() | change)[1])
        for absent in ("imported", "imported_from", "commands_changes", "resolved_at"):
            self.assertFalse(valid(req, {key: value for key, value in note().items() if key != absent})[1])

    def test_commit_note_is_neither_a_resolvable_nor_a_diff_note(self):
        req = select("note", "root", kind="commits")
        row = note(kind="commits")
        self.assertEqual(valid(req, row), (True, True))
        self.assertEqual(valid(req, dict(row, commit_id=HANDLES["reaction"])), (True, False))
        for change in (dict(noteable_id=1), dict(noteable_iid=1), dict(resolved=False),
                       dict(commit_id=HANDLES["main"]), dict(resolved_by=None)):
            self.assertEqual(valid(req, row | change), (False, False))

    def test_resolution_and_reopen_apply_to_every_member(self):
        for step in ("resolve", "retry", "reopen", "again"):
            req = select("resolve", step)
            done = step != "reopen"
            row = discussion(done)
            self.assertEqual(valid(req, row), (True, True))
            for change in (dict(id="d" * 40), dict(individual_note=True), dict(resolved=not done),
                           dict(notes=[note(resolved=done), note("reply", resolved=not done)]),
                           dict(notes=[note(resolved=done), dict(note("reply", resolved=done), resolved_by=actor("reporter"))])):
                self.assertEqual(valid(req, row | change), (False, True))
        self.assertFalse(valid(select("show", "root"), discussion(False))[0])
        self.assertEqual(valid(select("show", "still.open"), discussion(False)), (True, True))
        self.assertEqual(valid(select("show", "still.open"), discussion(True)), (False, True))
        early = dict(note(), resolved_at="2025-01-01T00:00:00Z")
        self.assertEqual(valid(select("note", "root"), early), (False, True))

    def test_flat_comment_and_sha(self):
        req = select("comment", "flat.first", kind="commits")
        self.assertTrue(threads.target(req, IDS, HANDLES)[1].endswith("/" + HANDLES["main"] + "/comments"))
        row = dict(note=req["payload"]["note"], author=actor("owner"), path=None, line=None,
                   line_type=None, created_at=STAMP)
        self.assertEqual(valid(req, row), (True, True))
        self.assertEqual(valid(req, dict(row, line=7)), (False, True))
        self.assertEqual(valid(req, dict(row, line=True)), (False, False))
        self.assertEqual(valid(req, dict(row, created_at="wrong")), (True, False))

    def test_denial_errors_and_empty_deletion(self):
        for req, correct in (
            (select("delete", "retry"), dict(message="404 Not found")),
            (select("reply", "other.parent"), dict(message="404 Discussion Not Found")),
            (select("notes", "other.parent"), dict(message="404 Notes Not Found")),
            (select("reply", "missing.body"), dict(error="body is missing")),
            (select("resolve", "missing.resolved"), dict(error="resolved is missing")),
            (select("resolve", "not.author", "reporter"), dict(message="403 Forbidden")),
            (select("create", "denied", "outsider"), dict(message="404 Project Not Found")),
            (select("delete", "denied", "anonymous"), dict(message="401 Unauthorized")),
        ):
            self.assertEqual(valid(req, correct), (True, None))
            self.assertEqual(valid(req, dict(message="404 Not Found")), (False, None))
            self.assertEqual(valid(req, dict(correct, extra=1)), (False, None))
        delete = select("delete", "remove")
        self.assertEqual(threads.valid(delete, b"", IDS, HANDLES), (True, None))
        self.assertEqual(threads.valid(delete, b"{}", IDS, HANDLES), (False, None))

    def test_handle_collisions(self):
        req = select("create", "seed.root")
        for thread_id, note_id in (("x" * 40, 100), ("d" * 40, 100), ("e" * 40, True), ("e" * 40, 11)):
            with self.assertRaises(ValueError):
                threads.remember(req, dict(id=thread_id, notes=[dict(id=note_id)]), HANDLES.copy())
        with self.assertRaises(ValueError):
            threads.remember(req, dict(id="e" * 40, notes=[]), HANDLES.copy())

    def test_pagination_must_preserve_project_and_parent(self):
        req = select("list", "page.1", "reporter", "commits")
        path = threads.target(req, IDS, HANDLES)[1]
        base = "http://127.0.0.1:21111"
        url = base + path.split("?")[0] + "?per_page=1&id=t02-issuable-reactions%2Fsample&noteable_id=" + "b" * 40
        link = ", ".join(f'<{url}&page={page}>; rel="{rel}"' for page, rel in ((1, "first"), (2, "last"), (2, "next")))
        headers = {"link": link, "x-page": "1", "x-per-page": "1", "x-total": "2",
                   "x-next-page": "2", "x-prev-page": "", "x-total-pages": "2"}
        self.assertEqual(threads.pagination(req, headers, base, path, IDS, HANDLES), [])
        for bad in (link.replace("noteable_id", "iid"), link.replace("b" * 40, "a" * 40),
                    link.replace("&page=", "&note_id=14&page="), link.replace("21111", "22222")):
            self.assertEqual(threads.pagination(req, dict(headers, link=bad), base, path, IDS, HANDLES), ["link"])
        self.assertEqual(valid(select("list", "page.3"), []), (True, True))
        self.assertFalse(valid(select("list", "page.3"), [discussion()])[0])

    def test_alternate_get_checks_the_edited_reply(self):
        req = select("notes", "root", "reporter")
        for change in ({}, dict(author=actor("owner")), dict(body=threads.text("issues", "reply"))):
            response = 200, {"content-type": "application/json"}, ledger.encode(note("reply") | change)
            with patch.object(threads, "exchange", return_value=response) as http:
                self.assertEqual(threads.alternate(None, "", req, IDS, HANDLES)[0], not change)
                http.assert_called_once_with(None, "", "GET",
                    "/api/v4/projects/t02-issuable-reactions%2Fsample/issues/1/notes/13", None)

    def test_commit_comment_readback_is_ordered_and_bound_to_the_commit(self):
        for step, branch, names in (("root", "reaction", ("root", "spare", "reply")),
                                    ("spare", "main", ("first", "second"))):
            req = select("notes", step, kind="commits")
            rows = [dict(note=threads.text("commits", "edited" if ref == "reply" else ref),
                         author=actor(role), path=None, line=None, line_type=None, created_at=STAMP)
                    for ref, role in zip(names, ("owner", "reporter", "reporter"))]
            changed = [dict(rows[0], author=rows[1]["author"]), *rows[1:]]
            for values in (rows, changed, rows[::-1], rows[:-1]):
                response = 200, {"content-type": "application/json"}, ledger.encode(values)
                with patch.object(threads, "exchange", return_value=response) as http:
                    self.assertEqual(threads.alternate(None, "", req, IDS, HANDLES)[0], values == rows)
                    http.assert_called_once_with(None, "", "GET",
                        f"/api/v4/projects/45/repository/commits/{HANDLES[branch]}/comments", None)

    def test_http_200_wrong_actor_is_a_role_specific_gap(self):
        data = capture()
        req = select("note", "reply", "reporter")
        index = list(threads.requests(True)).index(req)
        body, shape = valid(req, dict(note("reply"), author=actor("owner")))
        data["reloaded"][index] = threads.project(req, 200, True, [], body, shape, None)
        data["outcome"] = "difference"
        with self.assertRaises(ValueError):
            replay(data)
        data["unchanged"] = False
        _, links = replay(data)
        self.assertEqual(binding.route_gaps(links), {
            req["id"]: {"reloaded": {"t02.discussion.issues.note.reporter": ["reloaded.reply"]}}})
        data["reloaded"][index]["differences"] = []
        with self.assertRaises(ValueError):
            replay(data)

    def test_http_200_alternate_gap_survives_replay(self):
        data = capture()
        req = select("notes", "spare", kind="commits")
        index = list(threads.requests(True)).index(req)
        data["reloaded"][index] = threads.project(req, 200, True, [], True, True, False)
        data.update(unchanged=False, outcome="difference")
        _, links = replay(data)
        self.assertEqual(binding.route_gaps(links), {
            req["id"]: {"reloaded": {"t02.discussion.commits.notes.owner": ["reloaded.spare"]}}})
        for bad in (None, 1):
            with self.assertRaises(ValueError):
                threads.project(req, 200, True, [], True, True, bad)

    def test_reject_incomplete_or_unpinned_replays(self):
        self.assertEqual(threads.digest(), binding.DISCUSSIONS)
        with patch.object(rest, "git_blob", return_value=b"changed CE resource"):
            with self.assertRaises(ValueError):
                threads.check_ce(None)
        with self.assertRaises(ValueError):
            replay(dict(capture(), request_plan_sha256="0" * 64))
        with self.assertRaises(ValueError):
            replay(capture(), award_scope=True)
        for phase in ("initial", "reloaded"):
            data = capture()
            data[phase].pop()
            with self.assertRaises(ValueError):
                replay(data)
