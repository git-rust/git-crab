"""W06 discussion and emoji controls on two private snippets."""
from unittest import TestCase

import ledger
import rest_snippet_notes as sn
import rest_tag_bindings as binding

IDS = dict(project=45, owner=6, reporter=19, outsider=20)
DID = "f"*40
HANDLES = dict(main=10, spare=11, plain=17, root=18, reply=19, topic=DID,
               award=5, reaction=5, trash=27, single=28, other="d"*40, award_old=6, reaction_old=6)
STAMP = "2026-01-02T03:04:05.001Z"


def select(name, step, role="owner"):
    return next(req for req in sn.requests(False)
                if (req["name"], req["step"], req["role"]) == (name, step, role))


def row(ref, author):
    return dict(id=HANDLES[ref], created_at=STAMP, updated_at=STAMP,
                author=dict(id=IDS[author], username=sn.USERS[author]),
                project_id=45, noteable_id=10, noteable_type="Snippet", noteable_iid=None,
                type=None if ref == "plain" else "DiscussionNote", system=False, resolvable=False,
                body=sn.TEXT[ref])


def capture():
    data = dict(
        format_version=1,
        ce_sha=ledger.CE,
        driver_dirty=False,
        driver_sha="2" * 40,
        source_sha_declared="3" * 40,
        binary_sha256="4" * 64,
        postgres="17.12",
        commit="5" * 40,
        stage="finished",
        outcome="local_match",
        paired=False,
        blocked_legs=list(ledger.LEGS),
        behavioral_passes=0,
        unchanged=True,
        request_plan_sha256=sn.digest(),
        routes=list(sn.ROUTES),
        mode=sn.MODE,
    )
    for phase in ("initial", "reloaded"):
        rows = data[phase] = []
        for req in sn.requests(phase == "reloaded"):
            check = req["expected"] in (200, 201)
            rows.append(sn.project(req, req["expected"], True, [], True, True if check else None))
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, note_scope=True, **options)


class SnippetTests(TestCase):
    def match(self, req, data):
        return sn.valid(req, ledger.encode(data), IDS, HANDLES.copy())[0]

    def test_schedule(self):
        plan = list(sn.requests(False))
        replay = list(sn.requests(True))
        self.assertEqual(len(sn.ROUTES), 21)
        self.assertEqual(set(sn.ROUTES), {r["id"] for r in plan})
        self.assertEqual(len(plan), len({(r["id"], r["role"], r["step"]) for r in plan}))
        self.assertEqual(plan[-len(replay):], replay)
        self.assertTrue(all(r["id"].startswith("GET ") for r in replay))
        self.assertTrue(all(any(r["id"] == route and r["expected"] < 300 for r in plan) for route in sn.ROUTES))
        for req in plan:
            method, path = sn.target(req, IDS, HANDLES)
            self.assertNotIn(":", path)
            self.assertTrue(req["id"].startswith(method+" "))

    def test_correct_scopes(self):
        req = select("thread.show", "final")
        self.assertEqual(sn.target(req, IDS, HANDLES), ("GET",
                         f"/api/v4/projects/45/snippets/10/discussions/{DID}/notes/18"))
        self.assertIn("snippets/10/notes/17/award_emoji/5", sn.target(select("reaction.show", "final"), IDS, HANDLES)[1])
        self.assertIn("/snippets/11/", sn.target(select("note.show", "gone"), IDS, HANDLES)[1])

    def test_same_text_different_identity(self):
        req = select("note.show", "final")
        value = row("plain", "reporter")
        self.assertTrue(self.match(req, value))
        self.assertFalse(self.match(req, row("root", "owner")))
        for key, changed in (("id", True), ("noteable_id", 11), ("author", dict(id=6, username="reporter")),
                             ("noteable_type", "Issue"), ("project_id", False), ("body", "other"),
                             ("system", 0), ("updated_at", "2020-01-01T00:00:00Z")):
            self.assertFalse(self.match(req, dict(value, **{key: changed})), key)

    def test_replies_are_ordered_and_bound(self):
        req = select("discussion.show", "final")
        notes = [row("root", "owner"), row("reply", "reporter")]
        item = dict(id=DID, individual_note=False, resolvable=False, notes=notes)
        self.assertTrue(self.match(req, item))
        for bad in (dict(id="e"*40), dict(individual_note=True), dict(notes=notes[:1]),
                    dict(notes=notes[::-1]), dict(notes=notes*2)):
            self.assertFalse(self.match(req, dict(item, **bad)))

    def test_identical_reaction_must_belong_to_note(self):
        req = select("reaction.show", "final")
        data = dict(id=5, name="rocket", user=dict(id=6, username="swap-lab"), created_at=STAMP,
                    updated_at=STAMP, awardable_id=17, awardable_type="Note", url=None)
        self.assertTrue(self.match(req, data))
        self.assertFalse(self.match(req, dict(data, awardable_type="Snippet", awardable_id=10)))
        self.assertFalse(self.match(req, dict(data, awardable_id=18)))

    def test_no_error_credit_for_unimplemented_positive_request(self):
        req = select("thread.show", "final")
        self.assertFalse(self.match(req, {"message": "404 Not Found"}))
        observation = sn.project(req, 404, True, [], False, None)
        self.assertEqual(observation["differences"], ["status", "body"])

    def test_no_nonempty_delete(self):
        req = select("note.delete", "remove")
        self.assertEqual(sn.valid(req, b"", IDS, HANDLES), (True, None))
        self.assertEqual(sn.valid(req, b"{}", IDS, HANDLES), (False, None))

    def test_plan_is_pinned(self):
        self.assertEqual(sn.digest(), binding.SNIPPET_NOTES)

    def test_planned_case_per_role_and_route(self):
        cases, links = replay(capture())
        self.assertEqual(len(cases), 84)
        self.assertEqual(len(links), 181)
        self.assertEqual(len(list(ledger.plan_steps(cases))), 1086)
        for slug in sn.ROUTES.values():
            self.assertEqual({c["role"] for c in cases if c["case_id"].startswith(f"t02.{slug}.")}, set(sn.ROLES))

    def test_changed_reaction_survives_rollup(self):
        data = capture()
        value = next(r for r in data["reloaded"] if r["id"] == sn.PATHS["reaction.show"]
                     and r["step"] == "final" and r["role"] == "owner")
        value.update(body_ok=False, differences=["body"])
        with self.assertRaises(ValueError):
            replay(data)
        data.update(outcome="difference", unchanged=False)
        _, links = replay(data)
        self.assertEqual(binding.route_gaps(links), {value["id"]: {"reloaded": {
            "t02.snippet-notes.reaction.show.owner": ["reloaded.final"]}}})

    def test_scope_and_order_are_pinned(self):
        data = capture()
        for changed in (dict(driver_dirty=True), dict(paired=True), dict(behavioral_passes=1),
                        dict(request_plan_sha256="b"*64), dict(initial=data["initial"][1:])):
            with self.assertRaises(ValueError):
                replay(data | changed)
        with self.assertRaises(ValueError):
            replay(data, snippet_scope=True)

    def test_collision_and_handle_types(self):
        req = select("discussion.create", "seed.root")
        item = dict(id=DID, notes=[row("root", "owner")])
        for bad in (dict(topic=DID), dict(plain=18)):
            with self.assertRaises(ValueError):
                sn.remember(req, item, bad)
        for ident in (".", True, "../../bad", "A"*40, 4):
            with self.assertRaises(ValueError):
                sn.remember(req, dict(item, id=ident), {})

    def test_separate_upstream_schema_inconsistency(self):
        req = select("note.list", "page.3")
        value = row("plain", "reporter")
        self.assertEqual(sn.valid(req, ledger.encode([value]), IDS, HANDLES), (True, False))
        changed = dict(value, noteable_iid=7)
        self.assertEqual(sn.valid(req, ledger.encode([changed]), IDS, HANDLES), (False, True))
        self.assertFalse(self.match(req, [value, value]))

    def test_validation_key_and_duplicate_message(self):
        req = select("award.create", "missing.name")
        self.assertTrue(self.match(req, dict(error="name is missing")))
        self.assertFalse(self.match(req, dict(error="body is missing")))
        req = select("reaction.create", "duplicate")
        self.assertTrue(self.match(req, dict(message="Name has already been taken")))
        self.assertFalse(self.match(req, dict(message="404 Not Found")))
        self.assertFalse(self.match(req, dict(message="Name has already been taken", other=True)))

    def test_empty_page_after_deletion(self):
        req = select("discussion.list", "empty")
        self.assertTrue(self.match(req, []))
        self.assertFalse(self.match(req, [dict(id="f"*40)]))

    def test_independent_route_bindings_after_restart(self):
        req = select("reaction.show", "final", "reporter")
        self.assertIn("t02-conversations%2Fsample/snippets/10/notes/17/", sn.target(req, IDS, HANDLES)[1])
        self.assertFalse(self.match(req, []))
        with self.assertRaises(ValueError):
            sn.project(req, 200, True, [], True, None)

    def test_links_keep_the_reporter_path_and_parent(self):
        req = select("reaction.list", "page.1", "reporter")
        base = "http://127.0.0.1:21111"
        path = sn.target(req, IDS, HANDLES)[1]
        url = base + path.split("?")[0] + "?page=1&per_page=1&id=t02-conversations%2Fsample&snippet_id=10"
        good = f'<{url}>; rel="first", <{url}>; rel="last"'
        headers = {"link": good, "x-page": "1", "x-per-page": "1", "x-total": "1",
                   "x-next-page": "", "x-prev-page": "", "x-total-pages": "1"}
        self.assertEqual(sn.pagination(req, headers, base, path, IDS, HANDLES), [])
        for bad in (good.replace("snippet_id=10", "snippet_id=11"), good.replace("21111", "22222"),
                    good.replace("sample", "other"), good.replace("snippet_id", "note_id")):
            self.assertEqual(sn.pagination(req, dict(headers, link=bad), base, path, IDS, HANDLES), ["link"])
