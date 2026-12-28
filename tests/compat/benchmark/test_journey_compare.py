"""Independent controls for R00 focused versus extended measurements."""
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import contributor as c
import journey_compare as compare
import ledger


def pair():
    base = dict.fromkeys(compare.PINS, "fixed")
    base.update(c.start("none"))
    base.update(driver_dirty=False, stage="finished", outcome="local_match", with_lfs=True,
                target_iid=2, mr_iid=1, attachment_sha256="b"*64, graph_sha256="1"*64,
                verified=["merged", "reloaded", "after_restart", "after_revoked"],
                no_ci=["initial", "restart", "revoked"],
                steps=[dict(selector="read", role="developer", status=200)],
                git=[dict(selector="clone", exit=0), dict(selector="denied", exit=128)],
                commits=dict(base="2"*40, topic="3"*40, merged="4"*40))
    extended = deepcopy(base)
    extended["commits"]["merged"] = "5"*40
    extended["graph_sha256"] = "6"*64
    extended["publication"] = dict(merge_sha="5"*40, sha256="b"*64)
    return base, extended


class JourneyComparison(unittest.TestCase):
    def test_graph_identity_is_local_to_one_database(self):
        compare.validate_shared(*pair())

    def test_merged_tag_cannot_reference_the_other_experiment(self):
        base, extended = pair()
        extended["publication"]["merge_sha"] = base["commits"]["merged"]
        with self.assertRaisesRegex(c.Handoff, "release_revision"):
            compare.validate_shared(base, extended)

    def test_artifact_must_come_from_the_same_lfs_object(self):
        base, extended = pair()
        extended["publication"]["sha256"] = "d"*64
        with self.assertRaisesRegex(c.Handoff, "artifact_identity"):
            compare.validate_shared(base, extended)

    def test_input_changes_invalidate_an_experiment(self):
        for key in compare.PINS:
            base, extended = pair()
            extended[key] = "changed"
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "input drift"):
                compare.validate_shared(base, extended)

    def test_different_topic_is_a_fixture_error(self):
        base, extended = pair()
        extended["commits"]["topic"] = "a"*40
        with self.assertRaisesRegex(ValueError, "fixture revision"):
            compare.validate_shared(base, extended)

    def test_dirty_partial_or_credited_runs_cannot_match(self):
        for key, value in (("driver_dirty", True), ("stage", "partial"), ("outcome", "difference"),
                           ("paired", True), ("component_votes", 1), ("behavioral_passes", 1)):
            for position in range(2):
                sides = pair()
                sides[position][key] = value
                with self.subTest(key=key, position=position), self.assertRaises(ValueError):
                    compare.validate_shared(*sides)

    def test_identical_empty_traces_are_invalid(self):
        for key in ("git", "steps"):
            base, extended = pair()
            base[key] = extended[key] = []
            with self.assertRaisesRegex(ValueError, "missing observations"):
                compare.validate_shared(base, extended)

    def test_equal_status_on_the_wrong_role_fails(self):
        base, extended = pair()
        extended["steps"][0]["role"] = "owner"
        with self.assertRaisesRegex(c.Handoff, "changed_steps"):
            compare.validate_shared(base, extended)

    def test_order_and_removal_are_observable(self):
        for key in ("verified", "no_ci", "git"):
            base, extended = pair()
            extended[key].reverse()
            with self.subTest(key=key), self.assertRaisesRegex(c.Handoff, "changed_"+key):
                compare.validate_shared(base, extended)

    def test_observers_receive_same_object_in_order(self):
        result = []
        obj = object()
        compare.compose(lambda x: result.append(("a", x)), lambda x: result.append(("b", x)))(obj)
        self.assertEqual(result, [("a", obj), ("b", obj)])

    def test_failure_retains_the_original_owner_and_no_votes(self):
        with patch.object(compare, "experiment", side_effect=c.Handoff("W04", "issue")):
            result = compare.execute(SimpleNamespace(fault="none"))
        self.assertEqual(result["failure"], {"owner": "W04", "step": "issue"})
        self.assertEqual(result["outcome"], "difference")
        self.assertEqual((result["behavioral_passes"], result["component_votes"]), (0, 0))

    def test_unrelated_failure_cannot_satisfy_an_injected_fault(self):
        with patch.object(compare, "experiment", side_effect=c.Handoff("W04", "issue")):
            result = compare.execute(SimpleNamespace(fault="wrong-issue"))
        self.assertFalse(result["control_matched"])
        self.assertEqual(result["outcome"], "blocked")

    def test_only_one_specific_fault_in_a_complete_timeline_counts(self):
        rows = [dict(selector=selector, differences=[], status=200)
                for selector in compare.gql.q.selectors()]
        self.assertFalse(compare.checked_control(rows))
        target = next(row for row in rows if row["selector"] == "reloaded.developer.R00Project")
        target["differences"] = ["W04.issue"]
        self.assertTrue(compare.checked_control(rows))
        rows[0]["differences"] = ["W04.issue"]
        self.assertFalse(compare.checked_control(rows))
        with self.assertRaises(ValueError):
            compare.checked_control(rows[1:])

    def test_matching_partial_timelines_do_not_pass(self):
        def partial(_args, report, **_kwargs):
            report.update(pair()[0])
            report["steps"][0]["route"] = "GET /user"
        with patch.object(compare.lab, "run", partial), patch.object(compare.publish, "anchors"), \
                patch.object(compare.gql.q, "documents", return_value=({}, {})):
            result = compare.execute(SimpleNamespace(fault="none", scope=None, ce_source=None))
        self.assertEqual(result["failure"]["step"], "incomplete_http")

    def test_lab_errors_do_not_publish_exception_messages(self):
        with patch.object(compare, "experiment", side_effect=ValueError("private sample")):
            result = compare.execute(SimpleNamespace(fault="none"))
        self.assertEqual(result["outcome"], "blocked")
        self.assertNotIn(b"private sample", ledger.encode(result))


if __name__ == "__main__":
    unittest.main()
