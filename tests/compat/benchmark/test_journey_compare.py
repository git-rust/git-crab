"""Independent controls for R00 focused versus extended measurements."""
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import contributor as c
import journey_compare as compare
import ledger
import test_journey_scope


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


def lab_control(_args, result, *, observer=None):
    core = test_journey_scope.contributor()
    result.update(pair()[0])
    result["steps"] = core["steps"]
    result["attachment_sha256"] = ledger.digest(compare.lab.ARTIFACT)
    result["git"] = []
    for row in core["git"]:
        result["git"].append(row)
        name = row["selector"]
        if name == "initial.clone" or name.endswith("_clone"):
            added = "initial.upload" if name == "initial.clone" else name.removesuffix("_clone")+"_lfs_pull"
            result["git"].append(dict(selector=added, expected_denial=False, exit=0))
    c.finish(result)
    if observer:
        for label in result["verified"]:
            observer(label, SimpleNamespace(result=result))


def publication_control(observer, label, journey):
    pub = compare.publish
    phase = observer.labels[label]
    summary = journey.result.setdefault("publication", dict(
        steps=[], fault=observer.fault, verified=[], linked_sha256={}, tag_name=pub.TAG, metadata_only=True,
        merge_sha=journey.result["commits"]["merged"], bytes=len(compare.lab.ARTIFACT),
        sha256=journey.result["attachment_sha256"]))
    names = pub.CREATED if phase == "published" else pub.REJECT if phase in ("removed", "revoked") else ()
    for name in (*names, *pub.READ):
        status = 201 if name in pub.CREATED else 403 if name in pub.REJECT else 200
        package = name in ("upload", "baseline", "packages", "files", "by_name", "by_id", "linked_file", "denied_upload")
        role = c.DEV if name in ("upload", "baseline", *pub.REJECT) else c.OWNER
        summary["steps"].append(dict(selector="publish."+phase+"."+name, role=role, owner="W08" if package else "W09",
                                     route=pub.GENERIC if package else pub.RELEASES, status=status))
        if name in pub.BINDINGS:
            summary["steps"][-1]["binding"] = True
    target = pub.BASELINE if observer.fault == "wrong-asset" else pub.BINARY
    files = {pub.BASELINE: compare.lab.git.MAIN, pub.BINARY: compare.lab.ARTIFACT}
    observer.publication = SimpleNamespace(target=target, files=files, summary=summary)
    summary["linked_sha256"][phase] = ledger.digest(files[target])
    pub.validate_link(pub.BINARY, target, files[pub.BINARY], files[target])
    summary["verified"].append(phase)


def graphql_control(_queries, report):
    def record(label, _journey):
        for selector in compare.gql.q.selectors():
            if selector.startswith(label+"."):
                report["steps"].append(dict(selector=selector, status=200, differences=[]))
    return record


class ReleaseContrast(unittest.TestCase):
    def experiment(self, edit=None):
        def run(*args, **kwargs):
            lab_control(*args, **kwargs)
            if edit:
                edit(args[1])

        with patch.object(compare.lab, "run", run), patch.object(compare.publish, "anchors", side_effect=lambda _: {"ce": 1}), \
                patch.object(compare.publish.Observer, "__call__", publication_control), \
                patch.object(compare.gql.q, "documents", return_value=({}, {})), \
                patch.object(compare.gql, "observer", graphql_control):
            return compare.execute(SimpleNamespace(fault="wrong-asset", scope=None, ce_source=None))

    def test_only_the_release_link_fails_after_complete_controls(self):
        report = self.experiment()
        self.assertEqual(report["outcome"], "difference")
        self.assertTrue(report["control_matched"])
        self.assertEqual(report["failure"], dict(owner="W09", step="release_to_package"))
        self.assertEqual(report["focused"]["outcome"], "local_match")
        healthy = report["publication_control"]
        actual = report["composed"]
        self.assertEqual(healthy["outcome"], "local_match")
        self.assertEqual(actual["failure"], report["failure"])
        self.assertEqual(len(healthy["publication"]["steps"]), 50)
        self.assertEqual(healthy["publication"]["steps"], actual["publication"]["steps"])
        self.assertEqual(actual["publication"]["verified"], [])
        self.assertEqual(actual["graphql"]["observed"], 24)
        self.assertEqual(actual["graphql"]["fault"], "none")
        for trace in (report, report["focused"], healthy, actual):
            self.assertEqual((trace["component_votes"], trace["behavioral_passes"], trace["paired"]), (0, 0, False))
            self.assertEqual(trace["blocked_legs"], list(ledger.LEGS))

    def test_graphql_or_publication_drift_cannot_substitute_for_the_fault(self):
        for change in (
            lambda side: side["graphql"]["steps"][0].update(differences=["W04.issue"]),
            lambda side: side["graphql"]["steps"][0].update(status=503),
            lambda side: side["graphql"].update(component_votes=1),
            lambda side: side["publication"].update(component_votes=1),
            lambda side: side["publication"]["steps"].pop(),
            lambda side: side["publication"]["steps"][0].update(role=c.OWNER),
            lambda side: side["publication"]["steps"][-1].update(owner="W08"),
            lambda side: side["publication"]["steps"][-1].update(status=404),
            lambda side: side["publication"]["verified"].append("reloaded"),
            lambda side: side["publication"]["linked_sha256"].update(revoked="0"*64),
            lambda side: side["publication"]["failed_links"].pop(),
            lambda side: side["publication_sources"].clear(),
        ):
            def contaminate(side, mutate=change):
                if "graphql" in side:
                    mutate(side)

            with self.subTest(change=change):
                report = self.experiment(contaminate)
                self.assertEqual(report["outcome"], "blocked")
                self.assertFalse(report["control_matched"])

    def test_incomplete_or_credited_publication_control_cannot_pass(self):
        for change in (
            lambda side: side["publication"]["verified"].pop(),
            lambda side: side["publication"]["linked_sha256"].update(reloaded="0"*64),
            lambda side: side["publication"].update(merge_sha="c"*40),
            lambda side: side.update(component_votes=1),
            lambda side: side.update(behavioral_passes=False),
            lambda side: side.update(blocked_legs=[]),
            lambda side: side.update(binary_sha256="changed"),
        ):
            def contaminate(side, mutate=change):
                if "publication" in side and "graphql" not in side:
                    mutate(side)

            with self.subTest(change=change):
                self.assertEqual(self.experiment(contaminate)["outcome"], "blocked")

    def test_matching_misattribution_is_still_wrong(self):
        def wrong_both(side):
            for row in side.get("publication", {}).get("steps", []):
                if row["selector"].endswith(".asset"):
                    row["owner"] = "W08"
        self.assertEqual(self.experiment(wrong_both)["outcome"], "blocked")

    def test_equal_timelines_without_an_owner_binding_cannot_pass(self):
        def drop_binding(side):
            for row in side.get("publication", {}).get("steps", []):
                if row["selector"] == "publish.revoked.release_detail":
                    row.pop("binding")
        report = self.experiment(drop_binding)
        self.assertEqual(report["failure"], dict(owner="W09", step="missing_release_binding"))
        self.assertFalse(report.get("control_matched"))

    def test_early_failure_with_right_name_cannot_satisfy_the_control(self):
        with patch.object(compare, "experiment", side_effect=c.Handoff("W09", "release_to_package")):
            report = compare.execute(SimpleNamespace(fault="wrong-asset"))
        self.assertEqual(report["outcome"], "blocked")
        self.assertFalse(report["control_matched"])


if __name__ == "__main__":
    unittest.main()
