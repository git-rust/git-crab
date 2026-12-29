"""Synthetic C object projections, including counterexamples to a readiness-only check."""
import base64
from copy import deepcopy
import unittest

import direct_c_objects as objects
import ledger
import test_direct_c


def populate(cases, replay):
    project = dict(id=0, path_with_namespace=objects.workload.FULL_PATH, visibility="private",
                   description=objects.workload.DESCRIPTION, jobs_enabled=False, builds_access_level="disabled")
    label = dict(id=0, name=objects.workload.LABEL, color="#336699")
    fields = dict(id=0, iid=0, project_id=0, state="opened", confidential=False)
    issue = dict(fields, title="Verify guide", labels=[objects.workload.LABEL])
    mr = dict(fields, title="Review guide", source_branch="topic", target_branch="main")
    for kind, row in (("projects", project), ("labels", label), ("issues", issue), ("mr", mr)):
        for action in ("create", "read", "repeat", "allowed"):
            key = kind + "." + action
            if key in cases:
                cases[key]["body"] = deepcopy(row)
    reporter = dict(id=0, access_level=20, created_by=dict(id=0, username="<redacted>"))
    cases["projects.members"]["body"] = [dict(id=0, access_level=50), reporter]
    if not replay:
        cases["projects.grant"]["body"] = deepcopy(reporter)
    for key, name in (("main", "main"), ("topic", "topic"), ("tag", "v1.0")):
        cases["git.api." + key]["body"] = dict(name=name)
    data = objects.git_ops.TOPIC
    cases["git.api.file"]["body"] = dict(file_path=objects.git_ops.GUIDE, encoding="base64", ref="topic",
                                         size=len(data), content=base64.b64encode(data).decode())
    cases["issues.page.1"]["body"] = [deepcopy(issue)]
    second = dict(fields, title="Check permissions", labels=[])
    third = dict(fields, title="Retest permissions", labels=[])
    cases["issues.next"]["body"] = deepcopy(third if replay else second)
    cases["issues.page.2"]["body"] = [second]
    if replay:
        cases["issues.page.3"]["body"] = [third]
    for key, parent in (("issues.note", "Issue"), ("mr.note", "MergeRequest")):
        old = dict(id=0, noteable_id=0, noteable_iid=0, noteable_type=parent, system=False,
                   author=dict(username="<redacted>"), body=objects.OLD)
        new = dict(old, body=objects.NEW)
        cases[key + ".add"]["body"] = deepcopy(new if replay else old)
        cases[key + ".list"]["body"] = [new, dict(system=True), old] if replay else [old]
        if replay:
            cases[key + ".inherited"]["body"] = [deepcopy(old)]


class ObjectEvidence(unittest.TestCase):
    def setUp(self):
        fixture = test_direct_c.RailsEvidence()
        fixture.setUp()
        self.archive = fixture.raw
        self.receiver = fixture.c
        self.seed = self.archive["runs"]["rust"]["cases"]
        self.replay = self.receiver["cases"]
        populate(self.seed, False)
        populate(self.replay, True)

    def report(self, extractor=objects.extract):
        data = ledger.encode(self.archive)
        return extractor(data, ledger.digest(data), test_direct_c.REVISION)

    def test_exact_projection_independent_of_phase_b(self):
        report = self.report()
        self.assertIs(report["supported_evidence_complete"], True)
        self.assertEqual(report["object_states"], {"observed": 8})
        self.assertEqual(report["numeric_identity"], "masked")
        self.assertEqual(report["behavioral_passes"], 0)
        self.assertIs(report["phase_c_verified"], False)
        for obj in objects.OBJECTS:
            for replay, phase in ((True, "replay"), (False, "seed")):
                names = objects.required(obj, replay)
                self.assertEqual(len(names), len(set(names)))
                self.assertFalse(set(names) - set(objects.direct_c.EXPECTED[phase]))

    def test_old_note_can_disappear_while_new_note_is_visible(self):
        for obj in ("issues.note", "mr.note"):
            with self.subTest(obj=obj):
                rows = self.replay[obj + ".list"]["body"]
                old = rows.pop()
                self.assertIs(self.report(objects.direct_c.extract)["supported_evidence_complete"], True)
                report = self.report()
                self.assertIs(report["supported_evidence_complete"], False)
                self.assertEqual(report["objects"][obj]["receiver"],
                                 dict(state="difference", reason="old_after_missing"))
                rows.append(old)

    def test_duplicate_wrong_parent_and_prior_attempt(self):
        rows = self.replay["mr.note.list"]["body"]
        initial = self.replay["mr.note.inherited"]["body"]
        for target, row, why in ((rows, rows[0], "added_duplicate"), (rows, rows[-1], "old_after_duplicate"),
                                 (initial, rows[0], "new_present_before_write")):
            with self.subTest(reason=why):
                target.append(deepcopy(row))
                self.assertEqual(self.report()["objects"]["mr.note"]["receiver"]["reason"], why)
                target.pop()
        rows[-1]["noteable_type"] = "Issue"
        self.assertEqual(self.report()["objects"]["mr.note"]["receiver"]["reason"], "old_after_relation_mismatch")

    def test_page_two_replaced_without_changing_sequence_or_page_three(self):
        self.replay["issues.page.2"]["body"] = deepcopy(self.replay["issues.page.3"]["body"])
        self.assertIs(self.report(objects.direct_c.extract)["supported_evidence_complete"], True)
        self.assertEqual(self.report()["objects"]["issues.second"]["receiver"]["reason"], "second_issue_not_retained")

    def test_seed_count_shortfall_despite_positive_copy_witness(self):
        self.receiver["witness"]["issues"] = 1
        self.assertIs(self.report(objects.direct_c.extract)["supported_evidence_complete"], True)
        report = self.report()
        self.assertEqual(report["copy_counts"]["issues"], "below_seed")
        self.assertEqual(report["receiver_gate"], "copy_count_shortfall")
        self.assertEqual(report["object_states"], {"blocked": 8})
        self.assertIs(report["supported_evidence_complete"], False)

    def test_extra_copy_rows_require_attribution(self):
        self.receiver["witness"]["projects"] = 2
        report = self.report()
        self.assertEqual(report["copy_counts"]["projects"], "extra")
        self.assertEqual(report["object_states"], {"observed": 8})
        self.assertIs(report["supported_evidence_complete"], False)

    def test_seed_is_checked_before_interpreting_receiver(self):
        self.seed["issues.note.list"]["body"] = []
        report = self.report()
        self.assertEqual(report["objects"]["issues.note"]["seed"]["reason"], "added_missing")
        self.assertEqual(report["objects"]["issues.note"]["receiver"],
                         dict(state="blocked", reason="invalid_seed_projection"))
        self.assertIs(report["supported_evidence_complete"], False)

    def test_typed_fields_roles_content_and_refs(self):
        for obj, case, patch in (("project", "projects.allowed", dict(jobs_enabled=0)),
                                 ("project", "projects.members", []),
                                 ("issues", "issues.read", dict(labels=[])),
                                 ("mr", "mr.repeat", dict(target_branch="topic")),
                                 ("label", "labels.read", dict(id=False)),
                                 ("git", "git.api.file", dict(content="PrivateText")),
                                 ("git", "git.api.tag", dict(name="different"))):
            with self.subTest(case=case):
                original = self.replay[case]["body"]
                self.replay[case]["body"] = original | patch if isinstance(patch, dict) else patch
                report = self.report()
                self.assertEqual(report["objects"][obj]["receiver"]["state"], "difference")
                self.assertNotIn(b"PrivateText", ledger.encode(report))
                self.assertIs(report["supported_evidence_complete"], False)
                self.replay[case]["body"] = original

    def test_missing_selector_is_not_evidence_of_lost_data(self):
        del self.replay["mr.note.list"]
        self.replay["git.ssh.preserved"] = dict(kind="skip")
        self.assertEqual(self.report()["objects"]["mr.note"]["receiver"],
                         dict(state="incomplete", selectors=["mr.note.list"]))
        self.assertEqual(self.report()["objects"]["git"]["receiver"]["state"], "incomplete")
        self.replay["fixture.ids"]["ok"] = False
        self.assertEqual(self.report()["object_states"], {"incomplete": 6, "blocked": 2})

    def test_unverified_parent_blocks_attributing_discussion(self):
        self.seed["issues.read"]["body"]["title"] = "Unrelated"
        self.replay["mr.inherited"]["ok"] = False
        result = self.report()
        for key in ("issues.note", "mr.note"):
            self.assertEqual(result["objects"][key]["receiver"], dict(state="blocked", reason="unverified_parent"))

    def test_copy_and_rollback_probes_cannot_be_bypassed_by_readback(self):
        self.receiver["probes"]["write"] = ["PrivateText", "SQLSTATE 42703"]
        report = self.report()
        self.assertEqual(report["receiver_gate"], "write_probe")
        self.assertEqual(report["object_states"], {"blocked": 8})
        self.assertEqual(report["write_probe"]["diagnostics"]["sqlstates"], ["42703"])
        self.assertNotIn(b"PrivateText", ledger.encode(report))
        del self.receiver["witness"]
        self.assertEqual(self.report()["receiver_gate"], "copy")

    def test_receiver_errors_block_completeness_even_with_all_fields(self):
        self.receiver["errors"] = ["ActiveRecord::StatementInvalid"]
        report = self.report()
        self.assertEqual(report["input_gate"], "receiver_errors_clear")
        self.assertIs(report["supported_evidence_complete"], False)
        self.assertEqual(report["diagnostics"]["classes"], ["ActiveRecord::StatementInvalid"])


if __name__ == "__main__":
    unittest.main()
