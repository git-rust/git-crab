"""Controls for the private W05 Git and detached pipeline schedule."""

from unittest import TestCase
from unittest.mock import Mock, patch

import ledger
import rest
import rest_merge_actions as m
import rest_merge_cancellations as cancel
import rest_tag_bindings as binding

BASE = "http://127.0.0.1:21111"
STAMP = "2026-01-02T03:04:05Z"
IDS = dict(project=42, topic=4, manual=5, conflict=6, owner=11, maintainer=12, reporter=13)
SHA = {k: str(i) * 40 for i, k in enumerate((*m.FILES, "new", "preview"), 1)}


def select(name, step, role="owner"):
    return next(req for req in m.requests(False)
                if (req["name"], req["step"], req["role"]) == (name, step, role))


def valid(req, row, handles=SHA):
    return m.valid(req, ledger.encode(row), IDS, handles, BASE)


def handles():
    return dict(SHA, automatic=(21, 1, STAMP), sync=(23, 2, STAMP)) | {"async": (24, 3, STAMP)}


def pipeline(key):
    pid, iid, at = handles()[key]
    role = m.ACTOR[key]
    return dict(id=pid, iid=iid, created_at=at, updated_at=at, sha=SHA["manual"], project_id=IDS["project"],
                source="merge_request_event", ref="refs/merge-requests/2/head", status="manual",
                web_url=f"{BASE}/{m.PATH}/-/pipelines/{pid}", before_sha="0" * 40, archived=False, tag=False,
                user=dict(id=IDS[role], username=m.personal.USERS[role]), detailed_status=dict(group="manual"),
                started_at=None, finished_at=None, queued_duration=None, duration=None, committed_at=None,
                coverage=None, yaml_errors=None)


def commit_reader(*, revision="preview", parents=("main", "new"), mode="100644", changed=False):
    pairs = {k: v for key in ("base", "main", "old") for k, v in m.FILES[key].items()}
    blobs = {str(i) * 40: (name, blob) for i, (name, blob) in enumerate(pairs.items())}

    def git(command, *args):
        if command == "cat-file":
            return b"other" if changed else blobs[args[1]][1]
        if SHA[revision] not in args:
            raise RuntimeError("unknown commit")
        if command == "show":
            return (" ".join(SHA[key] for key in parents) + "\n").encode()
        if command == "ls-tree":
            return b"".join(f"{mode} blob {oid}\t{name}\0".encode() for oid, (name, _) in blobs.items())
        raise AssertionError
    return git


def capture():
    data = dict(format_version=1, ce_sha=ledger.CE, driver_dirty=False, driver_sha="2" * 40,
                source_sha_declared="3" * 40, binary_sha256="4" * 64, postgres="17.12", commit="5" * 40,
                stage="finished", outcome="local_match", paired=False, blocked_legs=list(ledger.LEGS),
                behavioral_passes=0, unchanged=True, request_plan_sha256=m.digest(),
                routes=list(m.ROUTES), mode=m.MODE)
    for phase in ("initial", "reloaded"):
        rows = data[phase] = []
        for req in m.requests(phase == "reloaded"):
            check = True if m.checkpoint(req) else None
            rows.append(m.project(req, req["expected"], True, [], True, True if req["expected"] == 200 else None,
                                  check, check, True if req["expected"] == 202 else None))
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, action_scope=True, **options)


class Actions(TestCase):
    def test_schedule(self):
        plan = list(m.requests(False))
        restart = list(m.requests(True))
        self.assertEqual((len(m.ROUTES), len(plan), len(restart)), (5, 53, 36))
        self.assertEqual(set(m.ROUTES), {r["id"] for r in plan if r["expected"] < 300})
        self.assertEqual(plan[-len(restart):], restart)
        self.assertTrue(all(r["id"].startswith("GET ") for r in restart))
        self.assertEqual(len(plan), len({(r["id"], r["step"], r["role"]) for r in plan}))
        for req in plan:
            method, path, _ = m.target(req, IDS)
            self.assertTrue(req["id"].startswith(method + " "))
            self.assertNotIn(":", path)
        cases, links = replay(capture())
        self.assertEqual((len(cases), len(links)), (25, 89))
        self.assertEqual(len(list(ledger.plan_steps(cases))), 89 * len(ledger.LEGS))
        self.assertEqual(binding.route_gaps(links), {})

    def test_bind_only_complete_w05_groups(self):
        cases, _ = replay(capture())
        for route, slug in m.ROUTES.items():
            row = dict(id=route, kind="rest", domain="W05", suite="T02", route_catalog=rest.CAPTURE,
                       disposition="required", exclusion=None, required_legs=list(ledger.LEGS),
                       fixture=None, roles=[], data_states=[], scenario_ids=[], clients=[])
            group = [c for c in cases if c["case_id"].startswith(f"t02.{slug}.")]
            patch_row = binding.bind(row, group, route)
            self.assertEqual(patch_row["roles"], sorted(m.ROLES))
            with self.assertRaises(ValueError):
                binding.bind(row | patch_row, group, route)
            with self.assertRaises(ValueError):
                binding.bind(row, group[:-1], route)
            with self.assertRaises(ValueError):
                binding.bind(dict(row, domain="W04"), group, route)

    def test_project_iid_and_parameter_boundaries(self):
        self.assertEqual(m.target(select("pipelines", "page.4", "reporter"), IDS),
                         ("GET", f"/api/v4/projects/{m.GROUP}%2Fsample/merge_requests/2/pipelines?page=4&per_page=1", None))
        self.assertEqual(m.target(select("rebase", "conflict", "maintainer"), IDS),
                         ("PUT", "/api/v4/projects/42/merge_requests/3/rebase", {"skip_ci": True}))
        self.assertEqual(m.target(select("rebase", "submit"), IDS)[1], "/api/v4/projects/42/merge_requests/1/rebase")
        self.assertEqual(m.target(select("create", "sync", "maintainer"), IDS)[2], {"async": False})
        self.assertEqual(m.target(select("create", "async"), IDS)[2], {"async": True})

    def test_merge_preview_checks_both_parents_full_tree_and_contents(self):
        req = select("merge_ref", "rebased")
        row = dict(commit_id=SHA["preview"])
        self.assertEqual(valid(req, row, dict(SHA, git=commit_reader())), (True, True))
        for git in (commit_reader(parents=("main", "old")), commit_reader(parents=("new", "main")),
                    commit_reader(changed=True), commit_reader(mode="100755")):
            self.assertEqual(valid(req, row, dict(SHA, git=git)), (False, True))
        for oid in (SHA["new"], SHA["main"]):
            self.assertEqual(valid(req, dict(commit_id=oid), dict(SHA, git=commit_reader())), (False, True))
        self.assertEqual(valid(req, dict(commit_id="main")), (False, False))

    def test_binary_notice_and_raw_bytes_match_the_right_git_base(self):
        raw = (b"diff --git a/data.bin b/data.bin\nBinary files /dev/null and b/data.bin differ\n"
               b"diff --git a/review.txt b/review.txt\n+early\n")
        for step, role, start, head in (("diverged", "reporter", "base", "old"), ("rebased", "owner", "main", "new")):
            git = Mock(return_value=raw)
            req = select("raw_diffs", step, role)
            args = IDS, dict(SHA, git=git), BASE
            self.assertEqual(m.valid(req, raw, *args), (True, True))
            git.assert_called_once_with(*m.DIFF, SHA[start], SHA[head], "--")
            self.assertEqual(m.valid(req, raw[:-1], *args), (False, True))
            self.assertEqual(m.valid(req, raw.replace(b"Binary files", b"GIT binary patch"), *args), (False, False))

    def test_successful_rebase_changes_exactly_the_source_head(self):
        row = dict(id=4, iid=1, project_id=42, source_branch="topic", target_branch="main", state="opened",
                   sha=SHA["new"], rebase_in_progress=False, merge_error=None, merge_when_pipeline_succeeds=False,
                   diff_refs=dict(head_sha=SHA["new"], base_sha=SHA["main"], start_sha=SHA["main"]))
        state = dict(SHA, git=commit_reader(revision="new", parents=("main",)))
        state.pop("new")
        with patch.object(m, "get", return_value=row) as get:
            self.assertTrue(m.rebased(None, None, IDS, state))
            self.assertEqual(state["new"], SHA["new"])
            for edit in (dict(sha=SHA["old"]), dict(rebase_in_progress=True), dict(merge_error="failed"),
                         dict(source_branch="manual"), dict(diff_refs=dict(row["diff_refs"], base_sha=SHA["base"]))):
                get.return_value = row | edit
                self.assertFalse(m.rebased(None, None, IDS, state))

    def test_failed_rebase_finishing_does_not_prove_correct_error(self):
        row = dict(id=6, iid=3, project_id=42, source_branch="conflict", target_branch="main", state="opened",
                   sha=SHA["conflict"], rebase_in_progress=False, merge_error=m.REBASE_ERROR, has_conflicts=True,
                   merge_when_pipeline_succeeds=False,
                   diff_refs=dict(head_sha=SHA["conflict"], base_sha=SHA["base"], start_sha=SHA["main"]))
        req = select("rebase", "conflict", "maintainer")
        with patch.object(m, "get", return_value=row) as get:
            self.assertTrue(m.conflicted(None, None, IDS, SHA))
            self.assertTrue(m.alternate(None, None, req, IDS, SHA)[0])
            get.return_value = dict(row, merge_error="other")
            self.assertTrue(m.conflicted(None, None, IDS, SHA))
            self.assertFalse(m.alternate(None, None, req, IDS, SHA)[0])
            for edit in (dict(sha=SHA["new"]), dict(rebase_in_progress=True), dict(merge_error=None)):
                get.return_value = row | edit
                self.assertFalse(m.conflicted(None, None, IDS, SHA))

    def test_bounded_wait_and_ambiguous_submissions(self):
        with patch.object(m.time, "sleep"), patch.object(m.time, "monotonic", return_value=0):
            check = Mock(return_value=False)
            self.assertFalse(m.wait(check))
            self.assertEqual(check.call_count, 48)
        with patch.object(m.time, "monotonic", side_effect=[0, 1, 13]):
            self.assertFalse(m.wait(lambda: True))
        with patch.object(m.time, "sleep"):
            self.assertTrue(m.wait(Mock(side_effect=[False, True])))
        self.assertEqual(valid(select("rebase", "submit"), {"rebase_in_progress": 1}), (False, None))
        self.assertEqual(valid(select("rebase", "submit"), {"rebase_in_progress": True}), (True, None))
        for data in (b"202", b"null", b" ", b'{"ok":true}'):
            self.assertEqual(m.valid(select("create", "async"), data, IDS, SHA, BASE), (False, None))
        self.assertEqual(m.valid(select("create", "async"), b"", IDS, SHA, BASE), (True, None))

    def test_exactly_one_pipeline_added_with_distinct_handles(self):
        rows = [pipeline(key) for key in m.ORDER]
        with patch.object(m, "get", return_value=rows) as get:
            state = handles()
            state.pop("async")
            for bad in (rows[1:], rows + [rows[1]], rows[::-1], [rows[1], *rows[1:]],
                        [dict(rows[0], iid=rows[1]["iid"]), *rows[1:]], [*rows[:2], dict(rows[2], id=7)]):
                get.return_value = bad
                self.assertFalse(m.discover(None, None, IDS, state, m.ORDER))
                self.assertNotIn("async", state)
            get.return_value = rows
            self.assertTrue(m.discover(None, None, IDS, state, m.ORDER))
            self.assertEqual(state, handles())

    def test_detached_manual_pipeline_provenance(self):
        req = select("create", "sync", "maintainer")
        row = pipeline("sync")
        self.assertEqual(valid(req, row, handles()), (True, True))
        for edit in (dict(user=pipeline("automatic")["user"]), dict(sha=SHA["main"]), dict(tag=True),
                     dict(ref="manual"), dict(status="success"), dict(source="push"), dict(archived=0),
                     dict(started_at=STAMP), dict(detailed_status={"group": "pending"})):
            self.assertEqual(valid(req, row | edit, handles()), (False, True))
        self.assertEqual(valid(req, dict(row, project_id=True), handles()), (False, False))

    def test_isolation_order_and_empty_tail(self):
        rows = [pipeline(k) for k in m.ORDER]
        for step, expected in (("all", rows), ("isolated", []), ("page.4", []), ("page.2", [rows[1]])):
            req = select("pipelines", step)
            self.assertEqual(valid(req, expected, handles()), (True, True))
            self.assertEqual(valid(req, rows[::-1], handles()), (False, True))
        self.assertEqual(valid(select("pipelines", "all"), [rows[0]] * 3, handles()), (False, True))

    def test_only_one_changed_200_survives_rollup(self):
        req = select("merge_ref", "rebased", "reporter")
        data = capture()
        i = list(m.requests(True)).index(req)
        data["reloaded"][i] = m.project(req, 200, True, [], False, True, True, True, None)
        data["outcome"] = "difference"
        with self.assertRaises(ValueError):
            replay(data)
        data["unchanged"] = False
        _, links = replay(data)
        self.assertEqual(binding.route_gaps(links), {
            req["id"]: {"reloaded": {"t02.mr_action.merge_ref.reporter": ["reloaded.rebased"]}}})
        data["reloaded"][i]["differences"] = []
        with self.assertRaises(ValueError):
            replay(data)

    def test_async_acceptance_requires_positive_settlement_and_refs(self):
        req = select("create", "async")
        data = capture()
        i = list(m.requests(False)).index(req)
        data["initial"][i] = m.project(req, 202, True, [], True, None, False, False, False)
        data["outcome"] = "difference"
        _, links = replay(data)
        self.assertEqual(links[i]["differences"], ["refs", "alternate", "settled"])
        for key in ("refs_ok", "alternate_ok", "settled_ok"):
            row = data["initial"][i]
            row[key] = None
            with self.assertRaises(ValueError):
                replay(data)
            row[key] = False

    def test_reject_incomplete_or_unpinned_replays(self):
        self.assertEqual(m.digest(), binding.ACTIONS)
        with patch.object(rest, "git_blob", return_value=b"changed CE resource"):
            with self.assertRaises(ValueError):
                m.check_ce(None)
        data = capture()
        with patch.object(m, "target", return_value=("POST", "/", None)):
            with self.assertRaises(ValueError):
                replay(data)
        with self.assertRaises(ValueError):
            replay(capture(), approval_scope=True)
        for phase in ("initial", "reloaded"):
            data = capture()
            data[phase].pop()
            with self.assertRaises(ValueError):
                replay(data)

    def test_inactive_auto_merge_controls_are_separate(self):
        plan = list(cancel.requests())
        self.assertTrue(set(m.ROUTES).isdisjoint(cancel.ROUTES))
        with self.assertRaises(ValueError):
            replay(dict(capture(), mode=cancel.MODE, routes=list(cancel.ROUTES), request_plan_sha256=cancel.digest()))
        owner = [r for r in plan if r["role"] == "owner" and r["step"] == "inactive"]
        self.assertEqual([r["expected"] for r in owner], [409, 201])
        self.assertEqual(owner[1]["error"], dict(message=cancel.MESSAGE, status="error", http_status=406))
        ids = dict(project=42, iid=1, merge_requests=43)
        row = dict(project_id=42, iid=1, id=43, source_branch="reaction", target_branch="main", state="opened",
                   merge_when_pipeline_succeeds=False, sha=SHA["old"])
        state = {}
        self.assertTrue(cancel.inactive(row, ids, state))
        for edit in (dict(sha=SHA["new"]), dict(merge_when_pipeline_succeeds=True), dict(id=1), dict(state="merged")):
            self.assertFalse(cancel.inactive(row | edit, ids, state))
