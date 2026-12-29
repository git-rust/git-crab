"""Private W03 write schedule, alternate readbacks and Git object controls."""

from unittest import TestCase
from unittest.mock import Mock, patch

import ledger
import rest
import rest_commit_actions as writes
import rest_tag_bindings as binding

BASE = "http://127.0.0.1:21111"
STAMP = "2026-01-02T03:04:05Z"
IDS = {"project": 47}
SHA = {k: format(i, "x") * 40 for i, k in enumerate((
    "base", "topic", "conflict", "module", "create", "update", "delete", "batch", "link", "publish", "retry"), 1)}


def select(name, step, role="owner"):
    return next(req for req in writes.requests(False)
                if (req["name"], req["step"], req["role"]) == (name, step, role))


def valid(req, row, handles=SHA):
    return writes.valid(req, ledger.encode(row), IDS, handles, BASE)


def commit(key):
    return dict(id=SHA[key], short_id=SHA[key][:8], title=writes.MESSAGES[key], parent_ids=[SHA["base"]],
                created_at=STAMP, committed_date=STAMP, authored_date=STAMP, message=writes.MESSAGES[key],
                author_name="Owner", author_email="owner@example.invalid", committer_name="Owner",
                committer_email="owner@example.invalid", trailers={}, extended_trailers={},
                web_url=f"{BASE}/{writes.PATH}/-/commit/{SHA[key]}", project_id=IDS["project"],
                stats=dict(additions=2, deletions=2, total=4), last_pipeline=None, status=None)


def git_metadata(key):
    row = commit(key)
    return dict({k: v for k, v in row.items()
                 if k not in ("web_url", "project_id", "stats", "last_pipeline", "status", "trailers", "extended_trailers")},
                tree=SHA["topic"])


def capture():
    data = dict(format_version=1, ce_sha=ledger.CE, driver_dirty=False, driver_sha="2" * 40,
                source_sha_declared="3" * 40, binary_sha256="4" * 64, postgres="17.12", commit="5" * 40,
                stage="finished", outcome="local_match", paired=False, blocked_legs=list(ledger.LEGS),
                behavioral_passes=0, unchanged=True, request_plan_sha256=writes.digest(),
                routes=list(writes.ROUTES), mode=writes.MODE)
    for phase in ("initial", "reloaded"):
        rows = data[phase] = []
        for req in writes.requests(phase == "reloaded"):
            rows.append(writes.project(req, req["expected"], True, [], True,
                                       True if req["expected"] in (200, 201) else None,
                                       True, True if writes.cross_check(req) else None,
                                       1 if req["name"] == "publish" and writes.cross_check(req) else None))
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, write_scope=True, **options)


class CommitActions(TestCase):
    def test_schedule(self):
        plan = list(writes.requests(False))
        restart = list(writes.requests(True))
        self.assertEqual((len(writes.ROUTES), len(plan), len(restart)), (9, 88, 36))
        self.assertEqual(set(writes.ROUTES), {r["id"] for r in plan if r["expected"] < 300})
        self.assertEqual(plan[-len(restart):], restart)
        self.assertEqual(len(plan), len({(r["id"], r["step"], r["role"]) for r in plan}))
        for req in plan:
            method, path, data = writes.target(req, IDS, SHA)
            self.assertNotIn(":", path)
            if req in restart:
                self.assertEqual((method, data), ("GET", None))
            else:
                self.assertTrue(req["id"].startswith(method + " "))
        cases, links = replay(capture())
        self.assertEqual((len(cases), len(links)), (45, 124))
        self.assertEqual(len(list(ledger.plan_steps(cases))), 124 * len(ledger.LEGS))
        self.assertEqual(binding.route_gaps(links), {})

    def test_bind_only_complete_w03_groups(self):
        cases, _ = replay(capture())
        for route, slug in writes.ROUTES.items():
            row = dict(id=route, kind="rest", domain="W03", suite="T02", route_catalog=rest.CAPTURE,
                       disposition="required", exclusion=None, required_legs=list(ledger.LEGS),
                       fixture=None, roles=[], data_states=[], scenario_ids=[], clients=[])
            group = [c for c in cases if c["case_id"].startswith(f"t02.{slug}.")]
            patch_row = binding.bind(row, group, route)
            self.assertEqual(patch_row["roles"], sorted(writes.ROLES))
            with self.assertRaises(ValueError):
                binding.bind(row | patch_row, group, route)
            with self.assertRaises(ValueError):
                binding.bind(row, group[:-1], route)
            with self.assertRaises(ValueError):
                binding.bind(dict(row, domain="W04"), group, route)

    def test_project_and_file_encoding(self):
        method, path, data = writes.target(select("update", "write", "maintainer"), IDS, SHA)
        self.assertEqual((method, path), (
            "PUT", f"/api/v4/projects/{writes.GROUP}%2Fsample/repository/files/docs%2Fr%C3%A9vision%20%2B%201.txt"))
        self.assertEqual(data["last_commit_id"], SHA["create"])
        self.assertEqual(data["encoding"], "base64")
        self.assertTrue(data["execute_filemode"])
        self.assertEqual(writes.target(select("delete", "stale", "maintainer"), IDS, SHA)[2]["last_commit_id"], SHA["create"])
        self.assertEqual(writes.target(select("delete", "write"), IDS, SHA)[2]["last_commit_id"], SHA["update"])
        self.assertTrue(writes.target(select("update", "stored.update"), IDS, SHA)[1].endswith("/" + SHA["update"]))
        self.assertTrue(writes.target(select("delete", "stored.delete"), IDS, SHA)[1].endswith("/files"))

    def test_file_creation_and_deletion_boundary(self):
        req = select("create", "write")
        self.assertEqual(valid(req, dict(file_path=writes.FILE, branch="files")), (True, True))
        self.assertEqual(valid(req, dict(file_path=writes.FILE, branch="main")), (False, True))
        self.assertEqual(valid(req, dict(file_path=writes.FILE)), (False, False))
        self.assertEqual(writes.valid(select("delete", "write"), b"", IDS, SHA, BASE), (True, None))
        self.assertEqual(valid(select("delete", "write"), {}), (False, None))

    def test_binary_readback_and_revision_are_independent(self):
        state = dict(SHA, git=Mock(return_value=(SHA["topic"] + "\n").encode()))
        projection = writes.file_projection(writes.FILE, SHA["update"], "update", state, BASE)
        self.assertEqual(projection["content_sha256"], ledger.digest(writes.BIN))
        self.assertTrue(projection["execute_filemode"])
        req = select("update", "stored.update")
        callback = Mock(base=BASE)
        with patch.object(writes, "exchange") as get:
            for edit in ({}, dict(commit_id=SHA["create"]), dict(execute_filemode=False), dict(size=1),
                         dict(content="dGV4dA=="), dict(blob_id=SHA["update"]), dict(file_path="other")):
                get.return_value = (200, {"content-type": "application/json"}, ledger.encode(projection | edit))
                self.assertEqual(writes.alternate(req, callback, None, IDS, state)[0], not edit)

    def test_changed_commit_body_fails_despite_valid_schema(self):
        req = select("batch", "write", "maintainer")
        row = commit("batch")
        with patch.object(writes, "metadata", side_effect=lambda *args: git_metadata("batch")), \
                patch.object(writes, "stats", return_value=row["stats"]):
            state = dict(SHA, git=None)
            self.assertEqual(valid(req, row, state), (True, True))
            for edit in (dict(parent_ids=[SHA["topic"]]), dict(message="elsewhere"), dict(stats=dict(row["stats"], total=3)),
                         dict(project_id=99), dict(author_name="Other"), dict(id=SHA["create"]), dict(committed_date="bad")):
                self.assertEqual(valid(req, row | edit, state), (False, True))
            for edit in (dict(project_id=True), dict(last_pipeline={}), dict(stats=dict(row["stats"], total=True))):
                self.assertEqual(valid(req, row | edit, state), (False, False))
            self.assertEqual(valid(req, git_metadata("batch"), state), (False, False))

    def test_commit_tree_and_parent_must_be_the_ones_planned(self):
        data = git_metadata("create")
        state = dict(SHA, git=None, trees={"create": data["tree"]})
        state["parent", "create"] = SHA["base"]
        state["actor", "create"] = "Owner"
        with patch.object(writes, "metadata") as get:
            for edit in ({}, dict(parent_ids=[SHA["topic"]]), dict(tree=SHA["module"]),
                         dict(committer_name="Other"), dict(message="Wrong")):
                get.return_value = data | edit
                self.assertEqual(writes.effect("create", state), not edit)
        self.assertFalse(writes.effect("move", state))

    def test_gitlink_is_a_commit_entry_not_a_file(self):
        req = select("module", "write")
        _, path, data = writes.target(req, IDS, SHA)
        self.assertTrue(path.endswith("/submodules/vendor%2Flocal"))
        self.assertEqual(data["commit_sha"], SHA["topic"])
        self.assertEqual(writes.trees(BASE, SHA)["link"][writes.MODULE], ("160000", SHA["topic"]))
        ref = dict(id=SHA["topic"], name="local", path=writes.MODULE, mode="160000", type="commit")
        with patch.object(writes, "exchange") as get:
            for edit in ({}, dict(id=SHA["base"]), dict(mode="100644"), dict(type="blob"), dict(path="local")):
                get.return_value = (200, {"content-type": "application/json"}, ledger.encode([ref | edit]))
                self.assertEqual(writes.alternate(req, None, None, IDS, SHA)[0], not edit)

    def test_dry_runs_are_separate_from_actual_commits(self):
        for name in writes.TRANSPLANTS:
            dry = select(name, "dry", "maintainer")
            wet = select(name, "write")
            self.assertTrue(writes.target(dry, IDS, SHA)[2]["dry_run"])
            self.assertFalse(writes.target(wet, IDS, SHA)[2]["dry_run"])
            self.assertEqual(valid(dry, dict(dry_run="success")), (True, True))
            self.assertEqual(valid(wet, dict(dry_run="success")), (False, False))
            self.assertEqual(valid(select(name, "stored." + name), commit("batch")), (False, True))
            conflict = select(name, "conflict")
            self.assertEqual(valid(conflict, conflict["error"]), (True, None))
            self.assertEqual(valid(conflict, dict(conflict["error"], error_code="empty")), (False, None))

    def test_atomic_failure_and_untouched_refs(self):
        req = select("batch", "rollback")
        data = writes.target(req, IDS, SHA)[2]
        self.assertEqual([x["action"] for x in data["actions"]], ["create", "update", "delete"])
        self.assertEqual(data["actions"][-1]["file_path"], "missing.txt")
        state = dict(git=Mock(return_value=SHA["base"].encode()), wanted=dict(batch=SHA["base"]))
        refs = SHA["base"] + "\trefs/heads/batch\n"
        self.assertTrue(writes.observe(req, state, lambda _: refs)[0])
        self.assertFalse(writes.observe(req, state, lambda _: refs + SHA["topic"] + "\trefs/heads/extra\n")[0])
        self.assertFalse(writes.observe(req, state, lambda _: refs.replace(SHA["base"], SHA["topic"]))[0])

    def test_release_notes_include_one_trailer_and_exact_commit(self):
        req = select("preview", "included")
        row = dict(notes=writes.notes(BASE, SHA))
        self.assertIn("### Added (1 change)", row["notes"])
        self.assertIn(SHA["topic"], row["notes"])
        self.assertNotIn(SHA["base"], row["notes"])
        self.assertEqual(valid(req, row), (True, True))
        self.assertEqual(valid(req, dict(notes=row["notes"].replace(SHA["topic"], SHA["base"]))), (False, True))
        filtered = select("preview", "filtered")
        self.assertEqual(valid(filtered, row), (False, True))
        self.assertEqual(valid(filtered, dict(notes=writes.notes(BASE, SHA, True))), (True, True))
        self.assertEqual(writes.target(select("publish", "write", "maintainer"), IDS, SHA)[2],
                         writes.target(select("publish", "retry"), IDS, SHA)[2])

    def test_retry_cannot_move_a_branch_or_taint_an_unrelated_read(self):
        state = dict(SHA, wanted=dict(notes=SHA["publish"], source=SHA["topic"]),
                     git=Mock(return_value=SHA["retry"].encode()))
        observed = SHA["retry"] + "\trefs/heads/notes\n" + SHA["topic"] + "\trefs/heads/source\n"
        self.assertFalse(writes.observe(select("publish", "retry"), state, lambda _: observed)[0])
        self.assertFalse(writes.observe(select("publish", "stored.publish"), state, lambda _: observed)[0])
        state["git"].return_value = SHA["topic"].encode()
        self.assertTrue(writes.observe(select("preview", "included"), state, lambda _: observed)[0])
        self.assertFalse(writes.observe(select("preview", "included"), state, lambda _: observed.replace(
            SHA["retry"], SHA["base"]))[0])
        self.assertEqual(state["wanted"]["notes"], SHA["publish"])

    def test_duplicate_release_is_a_distinct_failure(self):
        req = select("publish", "retry")
        chapter = writes.notes(BASE, SHA).encode()
        git = Mock(return_value=chapter)
        self.assertEqual(writes.release_count(req, dict(git=git)), 1)
        git.return_value = chapter + b"\n" + chapter
        self.assertEqual(writes.release_count(req, dict(git=git)), 2)
        data = capture()
        i = list(writes.requests(False)).index(req)
        data["initial"][i] = writes.project(req, 200, True, [], True, True, True, True, 2)
        data["outcome"] = "difference"
        self.assertEqual(replay(data)[1][i]["differences"], ["sections"])
        for value in (True, None, -1):
            with self.assertRaises(ValueError):
                writes.project(req, 200, True, [], True, True, True, True, value)

    def test_only_one_changed_200_survives_rollup(self):
        req = select("preview", "included", "reporter")
        data = capture()
        i = list(writes.requests(True)).index(req)
        data["reloaded"][i] = writes.project(req, 200, True, [], False, True, True, None, None)
        data["outcome"] = "difference"
        with self.assertRaises(ValueError):
            replay(data)
        data["unchanged"] = False
        _, links = replay(data)
        self.assertEqual(binding.route_gaps(links), {
            req["id"]: {"reloaded": {"t02.repo_write.preview.reporter": ["reloaded.included"]}}})
        data["reloaded"][i]["differences"] = []
        with self.assertRaises(ValueError):
            replay(data)

    def test_missing_ref_or_alternate_cannot_be_hidden(self):
        req = select("publish", "retry")
        data = capture()
        i = list(writes.requests(False)).index(req)
        data["initial"][i] = writes.project(req, 200, True, [], True, True, False, False, 1)
        data["outcome"] = "difference"
        _, links = replay(data)
        self.assertEqual(links[i]["differences"], ["refs", "alternate"])
        for key in ("refs_ok", "alternate_ok"):
            row = data["initial"][i]
            row[key] = None
            with self.assertRaises(ValueError):
                replay(data)
            row[key] = False

    def test_reject_incomplete_or_unpinned_replays(self):
        self.assertEqual(writes.digest(), binding.WRITES)
        with patch.object(rest, "git_blob", return_value=b"changed CE resource"):
            with self.assertRaises(ValueError):
                writes.check_ce(None)
        data = capture()
        with patch.object(writes, "payload", return_value={}):
            with self.assertRaises(ValueError):
                replay(data)
        with self.assertRaises(ValueError):
            replay(capture(), action_scope=True)
        for phase in ("initial", "reloaded"):
            data = capture()
            data[phase].pop()
            with self.assertRaises(ValueError):
                replay(data)
