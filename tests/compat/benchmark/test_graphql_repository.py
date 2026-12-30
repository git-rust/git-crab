"""Offline checks for T03 repository selections, Git history and replay."""
import base64
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import graphql_repository as repo
import ledger


class Repository(unittest.TestCase):
    def setUp(self):
        self.args = SimpleNamespace(source_sha="1"*40, binary_sha256="2"*64,
                                    inventory_receipt="3"*64, scope_receipt="4"*64)
        self.report = dict(plan_sha256="5"*64, local=dict(schema_sha256="6"*64), operations={})
        self.rows, self.docs, self.pins = {}, {}, {}
        for name in repo.PINS:
            text = "query "+name
            self.pins[name] = ledger.digest(text.encode())
            source = name+".graphql"
            self.report["operations"][name] = dict(domain="W03", blob="b"*40, source=source, line=4,
                roots=["Query.project"], kind="query", selection="server", source_validation="valid",
                projected=text, projected_sha256=self.pins[name])
            self.docs[name] = dict(name=name, query=text)
            self.rows[repo.review.OPS, name] = dict(kind=repo.review.OPS, id=name, domain="W03", ce_blob="b"*40,
                ce_source=source+"#L4", disposition="required", suite="T03", required_legs=list(ledger.LEGS),
                fixture=None, exclusion=None, roles=[], data_states=[], clients=[], scenario_ids=[])

    def inputs(self, name, phase="restart"):
        return ledger.decode(repo.payload(self.docs[name], phase))["variables"]

    def value(self, name, phase="restart", role="owner"):
        return repo.expected(5, phase, name, role)

    def observe(self, name, value):
        return repo.observe(name, "http://local", 200, "application/json", dict(data=dict(project=value)))

    def series(self):
        result = []
        for phase, name, role in repo.schedule():
            value = self.value(name, phase, role)
            if value and name == "getCommitList":
                for item in value["repository"]["commits"]["nodes"]:
                    item["webUrl"] = "http://local"+item["webPath"]
            result.append(repo.record(self.docs[name], phase, role, self.observe(name, value)))
        return result

    def summary(self, rows):
        return repo.summarize(self.report, self.args, self.docs, dict(project=5), rows)

    def test_domain_selection_and_projected_bytes_are_pinned(self):
        with patch.object(repo, "PINS", self.pins):
            self.assertEqual(repo.documents(self.report), self.docs)
            for change in (dict(domain="W05"), dict(roots=["Query.group"]), dict(selection="mixed"),
                           dict(source_validation="invalid"), dict(kind="mutation"), dict(projected_sha256="c"*64),
                           dict(projected="changed", projected_sha256=ledger.digest(b"changed"))):
                report = deepcopy(self.report)
                report["operations"]["getBlobInfo"].update(change)
                with self.subTest(change=change), self.assertRaises(ValueError):
                    repo.documents(report)

    def test_original_file_variables_and_conditional_projection(self):
        self.assertEqual(self.inputs("getBlobEdit"), dict(projectPath="tester/sample", filePath="notes.txt",
                                                           ref="main", refType="HEADS"))
        self.assertEqual(self.inputs("getRepositoryFile")["filePaths"], ["notes.txt"])
        self.assertEqual(self.inputs("getBlobInfo", "snapshot"), dict(projectPath="tester/sample",
                         ref="snapshot", filePath=["notes.txt"], shouldFetchRawText=False))
        self.assertNotIn("rawTextBlob", repo.blob("getBlobInfo", "owner", 0, "snapshot"))
        self.assertEqual(repo.blob("getBlobControls", "owner", 0, "snapshot")["rawTextBlob"], repo.TEXT[0])

    def test_snapshot_is_a_real_older_tree_and_file(self):
        for phase, index in (("fresh", 0), ("edited", 1), ("restart", 1), ("snapshot", 0), ("final", 1)):
            tree = self.value("getPaginatedTree", phase)["repository"]["paginatedTree"]["nodes"][0]
            entry, = tree["blobs"]["nodes"]
            item, = self.value("getRepositoryFile", phase)["repository"]["blobs"]["nodes"]
            self.assertEqual((entry["sha"], entry["mode"]), (repo.BLOBS[index], "100644"))
            self.assertEqual(item["id"], "gid://gitlab/Blob/"+entry["sha"])
            self.assertEqual(item["rawTextBlob"], repo.TEXT[index])
            self.assertEqual(item["size"], str(len(repo.TEXT[index].encode())))
            self.assertIsNone(item["storedExternally"])
            self.assertIsNone(item["externalStorage"])
        self.assertNotEqual(len(repo.TEXT[1]), len(repo.TEXT[1].encode()))

    def test_tree_permalink_and_edit_path_follow_different_references(self):
        link, = self.value("getPermalinkPath", "snapshot")["repository"]["paginatedTree"]["nodes"]
        self.assertEqual(link["permalinkPath"], "/tester/sample/-/tree/"+repo.COMMITS[0]+"/")
        edit, = self.value("getBlobEdit", "snapshot")["repository"]["blobs"]["nodes"]
        self.assertEqual(edit["editBlobPath"], "/tester/sample/-/edit/snapshot/notes.txt?ref_type=heads")
        self.assertEqual(self.inputs("getCommitListBranchNames", "snapshot")["ref"], "absent")
        self.assertEqual(self.value("getCommitListBranchNames", "snapshot")["repository"]["branchNames"], [])

    def test_containment_excludes_tipped_branches_and_tags(self):
        old = self.value("CommitReferences", "fresh")["commitReferences"]
        changed = self.value("CommitReferences")["commitReferences"]
        self.assertEqual(old["tippingBranches"]["names"], ["main", "snapshot"])
        self.assertEqual(changed["tippingBranches"]["names"], ["snapshot"])
        self.assertEqual(changed["containingBranches"]["names"], ["main"])
        self.assertEqual(changed["tippingTags"]["names"], ["baseline"])
        self.assertEqual(changed["containingTags"]["names"], ["release"])
        self.assertEqual(self.inputs("CommitContainingTags")["commitSha"], repo.COMMITS[0])
        self.assertEqual(self.inputs("CommitReferences", "snapshot")["commitSha"], repo.COMMITS[1])
        self.assertEqual(self.value("CommitReferences", "snapshot")["commitReferences"]["containingTags"]["names"], [])

    def test_commit_history_is_newest_first_and_file_blame_preserves_line_one(self):
        history = self.value("getCommitList")["repository"]["commits"]
        self.assertEqual([row["sha"] for row in history["nodes"]], list(reversed(repo.COMMITS)))
        self.assertEqual([row["tags"] for row in history["nodes"]], [["release"], ["baseline"]])
        first, = repo.blame(0)["groups"]
        self.assertEqual((first["lineno"], first["span"]), (1, 2))
        one, two = repo.blame(1)["groups"]
        self.assertEqual([one["commit"]["sha"], two["commit"]["sha"]], list(repo.COMMITS))
        self.assertIsNone(one["commitData"]["previousBlamePath"])
        self.assertIn(repo.COMMITS[0], two["commitData"]["previousBlamePath"])
        self.assertEqual(self.value("pathLastCommit")["repository"]["lastCommit"]["sha"], repo.COMMITS[1])

    def test_project_push_permission_is_distinct_from_protected_branch_push(self):
        for role, can_edit, can_push in (("owner", True, True), ("developer", True, False), ("reporter", False, False)):
            project = self.value("getBlobControls", role=role)
            node, = project["repository"]["blobs"]["nodes"]
            self.assertIs(project["userPermissions"]["pushCode"], can_edit)
            self.assertIs(node["canModifyBlob"], can_edit)
            self.assertIs(node["canCurrentUserPushToBranch"], can_push)

    def test_reporter_removal_survives_restart_but_developer_remains(self):
        for name in repo.PINS:
            self.assertIsNotNone(self.value(name, role="reporter"))
            self.assertIsNone(self.value(name, role="outsider"))
            for phase in ("revoked", "final"):
                self.assertIsNone(self.value(name, phase, "reporter"))
                self.assertIsNotNone(self.value(name, phase, "developer"))

    def test_commit_web_urls_require_the_current_origin(self):
        name = "getCommitList"
        for base in ("http://local", "http://local.other", ""):
            value = self.value(name)
            digest = ledger.digest(ledger.encode(value))
            for node in value["repository"]["commits"]["nodes"]:
                node["webUrl"] = base+node["webPath"]
            original = deepcopy(value)
            seen = self.observe(name, value)
            self.assertEqual(seen["value_sha256"] == digest, base == "http://local")
            self.assertEqual(value, original)
            self.assertNotIn(b"http://", ledger.encode(seen))

    def test_malformed_commit_keeps_original_digest(self):
        value = self.value("getCommitList")
        rows = value["repository"]["commits"]["nodes"]
        rows[0]["webUrl"] = "http://local"+rows[0]["webPath"]
        rows[1] = None
        self.assertEqual(self.observe("getCommitList", value)["value_sha256"], ledger.digest(ledger.encode(value)))

    def test_rest_read_requires_exact_bytes_and_identities(self):
        data = repo.TEXT[1].encode()
        record = dict(blob_id=repo.BLOBS[1], commit_id=repo.COMMITS[1], last_commit_id=repo.COMMITS[1], ref="main",
                      file_path=repo.FILE, file_name=repo.FILE, encoding="base64", execute_filemode=False,
                      size=len(data), content_sha256=ledger.digest(data), content=base64.b64encode(data).decode())
        repo.check_file(ledger.encode(record), "main", 1)
        for override in (dict(content=""), dict(blob_id=repo.BLOBS[0]), dict(ref="snapshot"),
                         dict(size=len(repo.TEXT[1])), dict(last_commit_id=repo.COMMITS[0])):
            with self.assertRaises(ValueError):
                repo.check_file(ledger.encode(record | override), "main", 1)

    def test_six_phases_leave_every_paired_leg_open(self):
        result = self.summary(self.series())
        self.assertEqual(result["requests_executed"], dict(ce=0, forge=360))
        self.assertEqual(result["differences"], [])
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertFalse(result["paired"])
        self.assertEqual(result["blocked_legs"], list(ledger.LEGS))

    def test_same_http_stale_file_and_access_are_differences(self):
        rows = self.series()
        index = repo.schedule().index(("restart", "getRepositoryFile", "reporter"))
        rows[index]["observation"] = self.observe("getRepositoryFile", self.value("getRepositoryFile", "fresh"))
        index = repo.schedule().index(("final", "getBlobEdit", "reporter"))
        rows[index]["observation"] = self.observe("getBlobEdit", self.value("getBlobEdit", role="reporter"))
        self.assertEqual(self.summary(rows)["differences"],
                         [dict(phase="restart", name="getRepositoryFile", role="reporter"),
                          dict(phase="final", name="getBlobEdit", role="reporter")])

    def test_replay_rejects_reordering_changed_receipts_and_unrecognized_fields(self):
        rows = self.series()
        for bad in (rows[::-1], rows[:-1], rows+rows[:1], [dict(rows[0], phase="edited"), *rows[1:]],
                    [dict(rows[0], request_sha256="0"*64), *rows[1:]], [dict(rows[0], role="reporter"), *rows[1:]],
                    [dict(rows[0], observation=rows[0]["observation"] | dict(paired=True)), *rows[1:]]):
            with self.assertRaises(ValueError):
                self.summary(bad)

    def test_plan_counts_one_atomic_push_and_one_revocation_per_leg(self):
        patches, cases = repo.propose(self.report, self.rows)
        self.assertEqual(len(cases), 60)
        self.assertEqual(len(list(ledger.plan_steps(cases))), 2172)
        self.assertEqual(len(patches), 15)
        self.assertEqual({p["kind"] for p in patches}, {"graphql_operations"})
        self.assertEqual({c["role"] for c in cases}, {"owner", "developer", "reporter", "outsider"})
        writes = [(c["role"], step["id"]) for c in cases for step in c["steps"] if step["kind"] == "write"]
        self.assertEqual(writes, [("owner", "push"), ("owner", "revoke")])

    def test_occupied_or_unverified_anchors_stop_the_proposal(self):
        for change in (dict(fixture="prior"), dict(domain="W06"), dict(ce_blob="7"*40),
                       dict(e8_assignment=dict(roles="owner, maintainer"))):
            rows = deepcopy(self.rows)
            rows[repo.review.OPS, "getCommitList"].update(change)
            with self.assertRaises(ValueError):
                repo.propose(self.report, rows)
