"""Private ref mutations, role boundaries and asynchronous cleanup evidence."""
import subprocess
from unittest import TestCase
from unittest.mock import Mock, patch

import ledger
import rest
import rest_protections as refs
import rest_registry_rules as registry
import rest_tag_bindings as binding

BASE = "http://127.0.0.1:21111"
HANDLES = dict(old="a" * 40, tip="b" * 40)
IDS = dict(project=45)


def select(kind, action, step, role="owner"):
    return next(req for req in refs.requests(False)
                if (req["kind"], req["action"], req["step"], req["role"]) == (kind, action, step, role))


def valid(req, row, handles, orders=None):
    return refs.valid(req, ledger.encode(row), handles, {} if orders is None else orders, BASE)


def entity(kind="branch", name=refs.ALPHA, *, protected=False, can_push=True):
    tip = refs.TIPS[kind][name]
    sha = HANDLES[tip]
    project = BASE + "/" + refs.PATH
    commit = dict(id=sha, short_id=sha[:8], title=f"Fixture {tip} [skip ci]", message="Fixture",
                  parent_ids=[] if tip == "old" else [HANDLES["old"]], author_name="test", author_email="test",
                  committer_name="test", committer_email="test", created_at="2025-01-01T00:00:00Z",
                  authored_date="2025-01-01T00:00:00Z", committed_date="2025-01-01T00:00:00Z",
                  web_url=project + "/-/commit/" + sha)
    row = dict(name=name, protected=protected, commit=commit)
    if kind == "tag":
        return dict(row, message=None, target=sha, release=None, created_at=None)
    return dict(row, merged=tip == "old", default=False, can_push=can_push,
                developers_can_push=protected and name == refs.BETA, developers_can_merge=protected and name == refs.ALPHA,
                web_url=project + "/-/tree/" + name)


def rule(kind, name, force=False):
    index = refs.NAMES.index(name)
    row = dict(name=name)
    if kind == "guard":
        row.update(id=index + 10, allow_force_push=force)
    for field, value in refs.levels(kind, name).items():
        row[field + "s"] = [dict(id=index + 100, access_level=value, access_level_description=refs.LABEL[value])]
        if field != "merge_access_level":
            row[field + "s"][0]["deploy_key_id"] = None
    return row


def seed(kind):
    handles = HANDLES.copy()
    for name in (refs.ALPHA, refs.BETA):
        role = "owner" if name == refs.ALPHA else "maintainer"
        req = select(kind, "create", name.split("/")[1], role)
        if valid(req, rule(kind, name), handles) != (True, True):
            raise ValueError("invalid test fixture")
    return handles


def listing(mapping):
    return "".join(sha + "\t" + name + "\n" for name, sha in mapping.items())


def capture():
    data = dict(format_version=1, ce_sha=ledger.CE, driver_dirty=False, driver_sha="2" * 40,
                source_sha_declared="3" * 40, binary_sha256="4" * 64, postgres="17.12", commit="5" * 40,
                stage="finished", outcome="local_match", paired=False, blocked_legs=list(ledger.LEGS),
                behavioral_passes=0, unchanged=True, request_plan_sha256=refs.digest(),
                routes=list(refs.ROUTES), mode=refs.MODE)
    for phase in ("initial", "reloaded"):
        rows = data[phase] = []
        for req in refs.requests(phase == "reloaded"):
            rows.append(refs.project(req, req["expected"], True, [], True,
                                     True if req["expected"] in (200, 201) else None,
                                     True if "refs" in req else None, True if refs.cross_check(req) else None))
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, protection_scope=True, **options)


class Protections(TestCase):
    def test_schedule(self):
        plan = list(refs.requests(False))
        restart = list(refs.requests(True))
        self.assertEqual((len(refs.ROUTES), len(plan), len(restart)), (16, 149, 51))
        self.assertEqual(set(refs.ROUTES), {r["id"] for r in plan if r["expected"] < 300})
        self.assertEqual(plan[-len(restart):], restart)
        self.assertEqual(sum(map(refs.cross_check, restart)), 15)
        self.assertTrue(all(r["id"].startswith("GET ") for r in restart))
        self.assertEqual(len(plan), len({(r["id"], r["step"], r["role"]) for r in plan}))
        for req in plan:
            method, path = refs.target(req, IDS)
            self.assertTrue(req["id"].startswith(method + " "))
            self.assertNotIn(":", path)
        cases, links = replay(capture())
        self.assertEqual((len(cases), len(links)), (80, 200))
        self.assertEqual(len(list(ledger.plan_steps(cases))), 200 * len(ledger.LEGS))
        self.assertEqual(binding.route_gaps(links), {})

    def test_repository_cases_cannot_shadow_registry_tag_deletion(self):
        cases, _ = replay(capture())
        existing = {f"t02.{slug}.{role}" for slug in registry.ROUTES.values() for role in refs.ROLES}
        self.assertFalse(existing.intersection(case["case_id"] for case in cases))

    def test_bind_only_complete_w03_groups(self):
        cases, _ = replay(capture())
        for route, slug in refs.ROUTES.items():
            row = dict(id=route, kind="rest", domain="W03", suite="T02", route_catalog=rest.CAPTURE,
                       disposition="required", exclusion=None, required_legs=list(ledger.LEGS),
                       fixture=None, roles=[], data_states=[], scenario_ids=[], clients=[])
            group = [c for c in cases if c["case_id"].startswith(f"t02.{slug}.")]
            patch_row = binding.bind(row, group, route)
            self.assertEqual(patch_row["roles"], sorted(refs.ROLES))
            with self.assertRaises(ValueError):
                binding.bind(row | patch_row, group, route)
            with self.assertRaises(ValueError):
                binding.bind(row, group[:-1], route)
            with self.assertRaises(ValueError):
                binding.bind(dict(row, domain="W05"), group, route)

    def test_encoded_paths_and_distinct_same_name_refs(self):
        req = select("guard", "edit", "disable", "maintainer")
        self.assertEqual(refs.target(req, IDS),
                         ("PATCH", "/api/v4/projects/t02-protections%2Fsample/protected_branches/guard%2Falpha"))
        req = select("branch", "unprotect", "clear")
        self.assertEqual(refs.target(req, IDS), ("PUT", "/api/v4/projects/45/repository/branches/guard%2Ftemporary/unprotect"))
        for kind, tip in (("branch", "old"), ("tag", "tip")):
            req = select(kind, "create", "alpha")
            self.assertEqual(refs.payload(req, HANDLES)["ref"], HANDLES[tip])
            self.assertEqual(req["payload"]["ref"], tip)

    def test_branch_checks_ancestor_target_flags_and_links(self):
        req = select("branch", "create", "alpha")
        row = entity()
        self.assertEqual(valid(req, row, HANDLES), (True, True))
        for change in (dict(merged=False), dict(name=refs.BETA), dict(protected=True), dict(default=True),
                       dict(can_push=False), dict(web_url="https://example.test/other"),
                       dict(commit=dict(row["commit"], parent_ids=[HANDLES["tip"]])),
                       dict(commit=dict(row["commit"], id=HANDLES["tip"]))):
            self.assertEqual(valid(req, row | change, HANDLES), (False, True))
        self.assertEqual(valid(req, dict(row, merged=1), HANDLES), (False, False))
        self.assertEqual(valid(req, dict(row, extra=None), HANDLES), (True, False))

    def test_lightweight_tag(self):
        req = select("tag", "create", "alpha")
        row = entity("tag")
        self.assertEqual(valid(req, row, HANDLES), (True, True))
        for change in (dict(target=HANDLES["old"]), dict(protected=True), dict(created_at="2025-01-01"),
                       dict(commit=dict(row["commit"], parent_ids=[])), dict(message="annotated")):
            self.assertEqual(valid(req, row | change, HANDLES), (False, True))
        self.assertEqual(valid(req, dict(row, release={}), HANDLES), (False, False))

    def test_legacy_protection_changes_and_retries(self):
        row = entity(name=refs.TEMP)
        for role in refs.ADMINS:
            req = select("branch", "protect", "change", role)
            expected = dict(row, protected=True, developers_can_push=role == "owner", developers_can_merge=role != "owner")
            self.assertEqual(valid(req, expected, HANDLES), (True, True))
            self.assertEqual(valid(req, dict(expected, developers_can_merge=role == "owner"), HANDLES), (False, True))
            self.assertEqual(valid(select("branch", "unprotect", "clear", role), row, HANDLES), (True, True))

    def test_rule_ids_and_permissions(self):
        handles = seed("guard")
        row = rule("guard", refs.ALPHA, True)
        req = select("guard", "show", "alpha")
        self.assertEqual(valid(req, row, handles), (True, True))
        for change in (dict(allow_force_push=False), dict(name=refs.BETA),
                       dict(merge_access_levels=row["push_access_levels"])):
            self.assertEqual(valid(req, row | change, handles), (False, "merge_access_levels" not in change))
        for wrong in (True, 11, 42):
            self.assertEqual(valid(req, dict(row, id=wrong), handles), (True, False))
        access = row["push_access_levels"][0]
        self.assertEqual(valid(req, dict(row, push_access_levels=[dict(access, id=101)]), handles), (True, False))
        self.assertEqual(valid(req, dict(row, push_access_levels=[dict(access, deploy_key_id=101)]), handles), (False, True))
        self.assertEqual(valid(req, dict(row, push_access_levels=[access, access]), handles), (False, False))
        self.assertEqual(valid(req, dict(row, push_access_levels=[dict(access, access_level=True)]), handles), (False, False))

    def test_full_set_and_pages(self):
        handles = seed("release")
        orders = {}
        rows = [rule("release", name) for name in (refs.BETA, refs.ALPHA)]
        full = select("release", "list", "all")
        first = select("release", "list", "page.1")
        self.assertEqual(valid(first, rows[:1], handles, orders), (False, False))
        self.assertEqual(valid(full, [rows[0], rows[0]], handles, orders), (False, False))
        self.assertEqual(valid(full, rows, handles, orders), (True, True))
        self.assertEqual(valid(first, rows[:1], handles, orders), (True, True))
        self.assertEqual(valid(first, rows[1:], handles, orders), (False, False))
        self.assertEqual(valid(select("release", "list", "page.2"), rows[1:], handles, orders), (True, True))
        self.assertEqual(valid(select("release", "list", "page.3"), [], handles, orders), (True, True))
        self.assertEqual(valid(select("release", "list", "page.1", "maintainer"), rows[:1], handles, orders), (False, False))

    def test_exact_errors_and_delete_retry(self):
        for req, correct in (
            (select("guard", "create", "duplicate"), dict(message="Protected branch 'guard/alpha' already exists")),
            (select("release", "create", "duplicate"), dict(message=["Name has already been taken"])),
            (select("guard", "create", "missing.name"), dict(error="name is missing")),
            (select("branch", "create", "missing.ref"), dict(error="ref is missing")),
            (select("branch", "delete", "retry"), dict(message="404 Branch Not Found")),
            (select("tag", "delete", "retry"), dict(message="404 Tag Not Found")),
            (select("release", "show", "denied", "reporter"), dict(message="403 Forbidden")),
            (select("guard", "edit", "denied", "anonymous"), dict(message="404 Project Not Found")),
            (select("branch", "cleanup", "prune"), dict(message="202 Accepted")),
        ):
            self.assertEqual(valid(req, correct, HANDLES), (True, None))
            self.assertEqual(valid(req, dict(correct, extra=1), HANDLES), (False, None))
            self.assertEqual(valid(req, dict(message="404 Not Found"), HANDLES), (False, None))
        delete = select("branch", "delete", "remove")
        self.assertEqual(refs.valid(delete, b"", HANDLES, {}, BASE), (True, None))
        self.assertEqual(refs.valid(delete, b"{}", HANDLES, {}, BASE), (False, None))

    def test_legacy_readback_validates_both_access_levels(self):
        req = select("guard", "show", "legacy")
        row = rule("guard", refs.TEMP)
        access = row["push_access_levels"][0]
        self.assertEqual(valid(req, row, HANDLES), (False, True))
        access.update(access_level=30, access_level_description="Developers + Maintainers")
        self.assertEqual(valid(req, row, HANDLES), (True, True))
        later = select("guard", "show", "legacy", "maintainer")
        self.assertEqual(valid(later, row, HANDLES), (False, True))

    def test_ref_readback_rejects_moved_sha_duplicate_and_extra_refs(self):
        expected = refs.expected_refs(select("guard", "list", "all")["refs"], HANDLES)
        self.assertEqual(len(expected), 7)
        raw = listing(expected)
        self.assertTrue(refs.observe(lambda _: raw, expected)[0])
        for bad in (raw.replace(HANDLES["old"], HANDLES["tip"]), raw + raw, raw + "broken\n",
                    raw + HANDLES["old"] + "\trefs/heads/extra\n", raw.replace("refs/tags/", "refs/heads/")):
            self.assertFalse(refs.observe(lambda _: bad, expected)[0])

    def test_cleanup_waits_only_for_selected_ancestors(self):
        req = select("branch", "cleanup", "prune")
        start = refs.expected_refs(req["before"], HANDLES)
        end = refs.expected_refs(req["refs"], HANDLES)
        self.assertEqual(start.keys() - end.keys(), {"refs/heads/obsolete/owner", "refs/heads/obsolete/second"})
        partial = start.copy()
        del partial["refs/heads/obsolete/owner"]
        observe = Mock(side_effect=[listing(start), listing(partial), listing(end)])
        with patch.object(refs.time, "sleep"):
            self.assertTrue(refs.observe(observe, end, pending=start)[0])
        self.assertEqual(observe.call_count, 3)
        lost = start.copy()
        del lost["refs/heads/guard/alpha"]
        for snapshots in ([lost], [dict(start, extra=HANDLES["old"])], [partial, start]):
            observe = Mock(side_effect=list(map(listing, snapshots + [end])))
            with patch.object(refs.time, "sleep"):
                self.assertFalse(refs.observe(observe, end, pending=start)[0])
            self.assertEqual(observe.call_count, len(snapshots))

    def test_cleanup_deadline_bounds_git_and_polling(self):
        start = {"old": HANDLES["old"], "main": HANDLES["tip"]}
        end = {"main": HANDLES["tip"]}
        stalled = Mock(return_value=listing(start))
        with patch.object(refs.time, "monotonic", side_effect=[100, 101, 102, 102, 104]), patch.object(refs.time, "sleep"):
            self.assertFalse(refs.observe(stalled, end, pending=start, timeout=4)[0])
        stalled.assert_called_once_with(3)
        expired = Mock(side_effect=subprocess.TimeoutExpired("git", 1))
        self.assertFalse(refs.observe(expired, end, pending=start)[0])
        expired.assert_called_once()
        with patch.object(refs.time, "monotonic", side_effect=[100, 101, 105]):
            self.assertFalse(refs.observe(lambda _: listing(end), end, pending=start, timeout=4)[0])
        stalled.reset_mock()
        with patch.object(refs.time, "sleep"):
            self.assertFalse(refs.observe(stalled, end, pending=start)[0])
        self.assertEqual(stalled.call_count, 40)

    def test_alternate_get_checks_role_policy_and_tag_message(self):
        for kind, role, row, change in (
            ("guard", "reporter", entity(protected=True, can_push=False), dict(can_push=True)),
            ("guard", "maintainer", entity(protected=True), dict(developers_can_merge=False)),
            ("release", "owner", dict(entity("tag", protected=True), message=""), dict(message=None)),
            ("release", "owner", dict(entity("tag", protected=True), message=""), dict(target=HANDLES["old"])),
        ):
            req = select(kind, "show", "alpha", role)
            for value in (row, row | change):
                response = 200, {"content-type": "application/json"}, ledger.encode(value)
                with patch.object(refs, "exchange", return_value=response) as http:
                    self.assertEqual(refs.alternate(Mock(base=BASE), "", req, IDS, HANDLES)[0], value == row)
                    method, path, body = http.call_args.args[2:]
                    self.assertEqual((method, body), ("GET", None))
                    self.assertTrue(path.endswith("/guard%2Falpha"))
                    self.assertIn("/repository/branches/" if kind == "guard" else "/repository/tags/", path)

    def test_filter_and_pagination_preserve_encoded_project(self):
        req = select("guard", "list", "filtered", "reporter")
        path = refs.target(req, IDS)[1]
        url = BASE + path.split("?")[0] + "?id=t02-protections%2Fsample&search=beta&per_page=1&page=1"
        link = ", ".join(f'<{url}>; rel="{rel}"' for rel in ("first", "last"))
        headers = {"link": link, "x-total": "1", "x-page": "1", "x-per-page": "1",
                   "x-next-page": "", "x-prev-page": "", "x-total-pages": "1"}

        def gaps(value):
            return refs.branches.resource_pagination(dict(req, kind="project"), dict(headers, link=value),
                                                      BASE, path, dict(project=refs.project_key(req, IDS)))

        self.assertEqual(gaps(link), [])
        for bad in (link.replace("beta", "alpha"), link.replace("21111", "21112"),
                    link.replace("&search=", "&extra=1&search=")):
            self.assertEqual(gaps(bad), ["link"])

    def test_wrong_reporter_flag_at_http_200_survives_rollup(self):
        data = capture()
        req = select("guard", "show", "alpha", "reporter")
        index = list(refs.requests(True)).index(req)
        data["reloaded"][index] = refs.project(req, 200, True, [], True, True, None, False)
        data["outcome"] = "difference"
        with self.assertRaises(ValueError):
            replay(data)
        data["unchanged"] = False
        _, links = replay(data)
        self.assertEqual(binding.route_gaps(links), {
            req["id"]: {"reloaded": {"t02.ref_protection.guard.show.reporter": ["reloaded.alpha"]}}})
        data["reloaded"][index]["differences"] = []
        with self.assertRaises(ValueError):
            replay(data)

    def test_accepted_cleanup_cannot_hide_a_remaining_ref(self):
        data = capture()
        req = select("branch", "cleanup", "prune", "maintainer")
        index = list(refs.requests(False)).index(req)
        data["initial"][index] = refs.project(req, 202, True, [], True, None, False, None)
        data["outcome"] = "difference"
        _, links = replay(data)
        self.assertEqual(binding.route_gaps(links), {
            req["id"]: {"initial": {"t02.ref_protection.branch.cleanup.maintainer": ["initial.prune"]}}})
        for bad in (None, 1):
            with self.assertRaises(ValueError):
                refs.project(req, 202, True, [], True, None, bad, None)

    def test_reject_incomplete_or_unpinned_replays(self):
        self.assertEqual(refs.digest(), binding.PROTECTIONS)
        with patch.object(rest, "git_blob", return_value=b"changed CE resource"):
            with self.assertRaises(ValueError):
                refs.check_ce(None)
        with self.assertRaises(ValueError):
            replay(dict(capture(), request_plan_sha256="0" * 64))
        with self.assertRaises(ValueError):
            replay(capture(), thread_scope=True)
        for phase in ("initial", "reloaded"):
            data = capture()
            data[phase].pop()
            with self.assertRaises(ValueError):
                replay(data)
