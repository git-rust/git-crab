"""CE work item visibility under the shipped, disabled experimental API flag."""
from unittest import TestCase
import ledger
import rest_work_items as wi
import rest_tag_bindings as binding

IDS = dict(project=42, group=9)
HANDLES = dict(rows=[dict(id=n+300, iid=n, title=title, global_id=f"gid://gitlab/WorkItem/{n+300}")
                     for n, title in enumerate(("same", "other", "same"), 1)],
               discussion_id="a"*40, note_id=71)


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
        request_plan_sha256=wi.digest(),
        routes=list(wi.ROUTES),
        mode=wi.MODE,
    )
    for phase in ("initial", "reloaded"):
        rows = data[phase] = []
        for req in wi.requests(phase == "reloaded"):
            check = req["expected"] == 200
            rows.append(wi.project(req, req["expected"], True, [], True, True if check else None))
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, work_scope=True, **options)


class WorkItemTests(TestCase):
    def test_flag_is_not_a_blanket_denial(self):
        plan = list(wi.requests(False))
        restart = list(wi.requests(True))
        self.assertEqual(len(wi.ROUTES), 93)
        self.assertEqual({r["id"] for r in plan}, set(wi.ROUTES))
        self.assertEqual(plan[-len(restart):], restart)
        self.assertTrue(all(r["id"].startswith("GET ") for r in restart))
        self.assertEqual(len(plan), len({(r["id"], r["step"], r["role"]) for r in plan}))
        for route in wi.ROUTES:
            batch = [r for r in plan if r["id"] == route]
            self.assertEqual({r["role"] for r in batch}, set(wi.ROLES))
            if route.startswith("GET ") and route.endswith("/work_items"):
                self.assertEqual({r["expected"] for r in batch}, {200, 400, 404, 405})
            else:
                self.assertTrue(all(r["expected"] == (401 if r["role"] == "anonymous" else 404) for r in batch))

    def test_real_issue_and_thread_identifiers(self):
        paths = []
        for req in wi.requests(False):
            if req["step"] != "flag":
                continue
            path = wi.target(req, IDS, HANDLES)
            self.assertNotIn(":", path)
            paths.append(path)
        self.assertIn("/api/v4/projects/42/-/work_items/1/children/302", paths)
        self.assertIn(f"/api/v4/namespaces/{wi.GROUP}%2Fsample/-/work_items/1/discussions/{'a'*40}/notes/71", paths)
        self.assertIn("/api/v4/groups/9/-/work_items/1", paths)

    def test_order_and_identity(self):
        req = wi.listing("projects", "owner", "first")
        expected = HANDLES["rows"][:2]
        self.assertEqual(wi.valid(req, ledger.encode(expected), HANDLES), (True, True))
        self.assertEqual(wi.valid(req, ledger.encode(expected[::-1]), HANDLES), (False, True))
        self.assertEqual(wi.valid(req, ledger.encode([HANDLES["rows"][2], expected[1]]), HANDLES), (False, True))
        self.assertEqual(wi.valid(req, ledger.encode([dict(expected[0], iid=True), expected[1]]), HANDLES), (False, False))

    def test_strict_flag_envelopes(self):
        for req in wi.requests(False):
            if req["step"] != "flag":
                continue
            expected = "401 Unauthorized" if req["role"] == "anonymous" else "404 Not Found"
            self.assertEqual(wi.valid(req, ledger.encode(dict(message=expected)), HANDLES), (True, None))
            for bad in (b"", b"{}", b'{"message":"Not found"}', b'{"message":"404 Project Not Found"}'):
                self.assertEqual(wi.valid(req, bad, HANDLES), (False, None))

    def test_missing_cursor_is_not_page_two(self):
        with self.assertRaises(ValueError):
            wi.target(wi.listing("projects", "owner", "next"), IDS, HANDLES)

    def test_explicit_error_and_absent_totals(self):
        for step, error in (("offset", "Explicitly setting offset pagination is not supported."),
                            ("malformed", "cursor cannot be decoded"),
                            ("zero", "per_page does not have a valid value")):
            req = wi.listing("projects", "owner", step)
            self.assertEqual(wi.valid(req, ledger.encode(dict(error=error)), HANDLES), (True, None))
            self.assertEqual(wi.valid(req, ledger.encode(dict(message=error)), HANDLES), (False, None))
            self.assertEqual(wi.pagination(req, {"x-total": "3"}, "", "", IDS), ["x-total"])

    def test_cursor_link_contract(self):
        req = wi.listing("projects", "owner", "first")
        path = wi.target(req, IDS, HANDLES)
        base = "http://127.0.0.1:12345"
        token = "YWJj"
        link = f'<{base}{path}&id=42&pagination=keyset&cursor={token}>; rel="next"'
        headers = {"x-next-cursor": token, "link": link}
        def gaps(change):
            return wi.pagination(req, headers | change, base, path, IDS)
        self.assertEqual(gaps({}), [])
        for bad in (link.replace("12345", "12344"), link.replace("42", "41"), link.replace("YWJj", "QQ"),
                    link.replace("asc", "desc"), link.replace("42", "42&id=42"), link + ", " + link):
            self.assertEqual(gaps(dict(link=bad)), ["link"])
        self.assertEqual(gaps({"x-prev-cursor": "QQ"}), ["x-prev-cursor"])
        self.assertEqual(gaps({"x-next-cursor": "bad cursor"}), ["link", "x-next-cursor"])
        self.assertEqual(gaps({"x-page": "1"}), ["x-page"])

    def test_cursor_stays_on_route(self):
        req = wi.listing("namespaces", "reporter", "next")
        self.assertTrue(wi.target(req, IDS, HANDLES, "MQ==").endswith("cursor=MQ%3D%3D"))
        for bad in (None, "", "http://localhost", "a&b", "X"*1025, "a\n", 12):
            with self.assertRaises(ValueError):
                wi.target(req, IDS, HANDLES, bad)

    def test_case_identity(self):
        cases, links = replay(capture())
        self.assertEqual(wi.digest(), binding.WORK_ITEMS)
        self.assertEqual(len(cases), 372)
        self.assertEqual(len(links), 672)
        self.assertEqual(len(list(ledger.plan_steps(cases))), 4032)
        self.assertEqual(sum(row["domain"] == "W05" for row in cases), 24)
        self.assertEqual(sum(link["phase"] == "reloaded" for link in links), 252)

    def test_status_and_schema_cannot_be_substituted(self):
        req = wi.listing("groups", "reporter", "all")
        with self.assertRaises(ValueError):
            wi.project(req, 404, True, [], False, True)
        with self.assertRaises(ValueError):
            wi.project(req, 200, True, [], True, None)
        with self.assertRaises(ValueError):
            wi.project(req, 200, True, ["fake"], True, True)

    def test_reloaded_single_role(self):
        data = capture()
        value = next(r for r in data["reloaded"] if r["id"] == wi.route("projects", "list")
                     and r["step"] == "first" and r["role"] == "reporter")
        value.update(body_ok=False, differences=["body"])
        with self.assertRaises(ValueError):
            replay(data)
        data.update(outcome="difference", unchanged=False)
        _, links = replay(data)
        self.assertEqual(binding.route_gaps(links), {value["id"]: {"reloaded": {
            "t02.work-items.projects.list.reporter": ["reloaded.first"]}}})

    def test_reject_omitted_writes_or_reordered_reads(self):
        data = capture()
        for changed in (dict(driver_dirty=True), dict(paired=True), dict(behavioral_passes=1),
                        dict(request_plan_sha256="b"*64), dict(initial=data["reloaded"]),
                        dict(reloaded=data["reloaded"][::-1]), dict(routes=data["routes"][:-1])):
            with self.assertRaises(ValueError):
                replay(data | changed)
        with self.assertRaises(ValueError):
            replay(data, template_scope=True)

    def test_denial_changes_one_mutation(self):
        data = capture()
        row = next(r for r in data["initial"] if r["id"] == wi.route("namespaces", "edit-reply")
                   and r["role"] == "anonymous")
        row.update(status=404, differences=["status", "body"], body_ok=False)
        data["outcome"] = "difference"
        _, links = replay(data)
        self.assertEqual(binding.route_gaps(links), {row["id"]: {"initial": {
            "t02.work-items.namespaces.edit-reply.anonymous": ["initial.flag"]}}})
        row["differences"] = ["body"]
        with self.assertRaises(ValueError):
            replay(data)

    def test_ce_flag_change_or_moved_authentication_is_blocking(self):
        from unittest.mock import patch
        source = b"before { authenticate! }\n      before { check_work_item_rest_api_feature_flag! }"
        def blob(repo, sha, path):
            if path == wi.FILES[0]:
                return repo["flag"]
            if path == "lib/api/work_items/delete.rb":
                return repo["delete"]
            if path == "lib/api/work_items/list.rb":
                return repo["list"]
            return source
        with patch.object(wi.rest, "git_blob", side_effect=blob):
            state = {"flag": b"default_enabled: false", "delete": source, "list": b""}
            digest = wi.source_digest(state)
            with patch.object(wi, "SOURCE_DIGEST", digest):
                wi.check_ce(state)
                for bad in (dict(flag=b"default_enabled: true"), dict(delete=source.splitlines()[1]),
                            dict(list=source), dict(delete=source + b"\n# altered")):
                    with self.assertRaises(ValueError):
                        wi.check_ce(state | bad)
