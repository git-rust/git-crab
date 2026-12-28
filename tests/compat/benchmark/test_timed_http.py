"""Exercise P02 issue persistence and GraphQL metadata using deterministic clocks."""
import unittest

import ledger
import test_memory_trace
import timed_http as timed


def sample(name=timed.ISSUES):
    spec = timed.plan(name)
    records = []
    memory = test_memory_trace.trial()["raw"]
    for frame in memory["frames"]:
        del frame["members"]["worker"]
    for index, row in enumerate(spec):
        payload = dict(status=201, json=True, identity=ledger.digest(str(index).encode()),
                       projection=True, iid=index + 1)
        if name == timed.GRAPHQL:
            payload = dict(status=200, json=True, errors=0, projection=row["expected"])
        if name == timed.WIKI:
            payload = dict(status=200, json=True, projection=row["expected"])
        start = (index - 8) * 50 + 500
        records.append(dict(serial=row["serial"], stage=row["stage"], request=row["body_sha256"],
                            start_ns=start, end_ns=start + 40, observed=payload))
    for index, frame in enumerate(memory["frames"]):
        guest = frame["members"]["app"]
        guest.update(start_ns=495 + index * 1000, end_ns=498 + index * 1000)
    checks = []
    if name == timed.ISSUES:
        for i, row in enumerate(records):
            checks.append(dict(serial=i+1, start_ns=5000+i*10, end_ns=5004+i*10,
                               observed=dict(row["observed"], status=200)))
    return dict(rows=records, checks=checks, memory=memory)


class HTTP(unittest.TestCase):
    def test_issue_plan_complete_write_and_readback(self):
        result = timed.assess(timed.ISSUES, **sample())
        self.assertEqual((result["successful"], result["persisted"], result["warmup"]), (80, 88, 8))
        self.assertEqual(result["latency_ns"]["p95"], 40)
        self.assertEqual(result["sparse"], ["p99"])
        self.assertEqual(result["differences"], [])
        self.assertFalse(result["performance_approved"])

    def test_issue_identity_and_title_are_required(self):
        body = dict(id=731, iid=9, author={"id": 17}, project_id=22, state="opened", title="P02-0009")
        def observe(**changes):
            return timed.issue(9, 17, 22, 201, True, body | changes)
        self.assertTrue(observe()["projection"])
        for drift in (dict(iid=True), dict(project_id=23), dict(author={"id": 18}), dict(title="canary"),
                      dict(state="closed"), dict(id=False)):
            self.assertFalse(observe(**drift)["projection"])
            self.assertNotIn(b"canary", ledger.encode(observe(**drift)))

    def test_duplicate_identity_despite_new_iid(self):
        data = sample()
        for key in ("rows", "checks"):
            data[key][19]["observed"]["identity"] = data[key][0]["observed"]["identity"]
        result = timed.assess(timed.ISSUES, **data)
        self.assertIn("20.duplicate", result["differences"])

    def test_lost_acknowledgement_is_not_a_persisted_success(self):
        data = sample()
        data["rows"][19]["observed"]["status"] = 500
        result = timed.assess(timed.ISSUES, **data)
        self.assertEqual(result["successful"], 79)
        self.assertEqual(result["persisted"], 87)
        self.assertIn("20.write", result["differences"])

    def test_wrong_readback_is_attributed_to_the_exact_write(self):
        data = sample()
        data["checks"][7]["observed"]["identity"] = "0"*64
        result = timed.assess(timed.ISSUES, **data)
        self.assertEqual(result["differences"], ["8.readback"])
        self.assertEqual(result["persisted"], 87)

    def test_warmup_refusal_cannot_be_hidden_by_clean_timing(self):
        data = sample()
        data["rows"][0]["observed"]["projection"] = False
        result = timed.assess(timed.ISSUES, **data)
        self.assertEqual(result["successful"], 80)
        self.assertIn("1.write", result["differences"])

    def test_reject_omitted_client_operations(self):
        for key in ("rows", "checks"):
            data = sample()
            data[key].pop(0)
            with self.assertRaises(ValueError):
                timed.assess(timed.ISSUES, **data)

    def test_wiki_order_digest_and_no_graphql_fields(self):
        data = sample(timed.WIKI)
        self.assertEqual(timed.assess(timed.WIKI, **data)["successful"], 80)
        data["rows"][10]["observed"]["projection"] = None
        self.assertEqual(timed.assess(timed.WIKI, **data)["differences"], ["11.wiki"])
        data["rows"][10]["observed"]["errors"] = 0
        with self.assertRaises(ValueError):
            timed.assess(timed.WIKI, **data)

    def test_graphql_projection_and_error_envelope(self):
        data = sample(timed.GRAPHQL)
        self.assertEqual(timed.assess(timed.GRAPHQL, **data)["differences"], [])
        data["rows"][8]["observed"]["errors"] = 1
        data["rows"][87]["observed"]["projection"] = "0" * 64
        result = timed.assess(timed.GRAPHQL, **data)
        self.assertEqual(result["differences"], ["9.graphql", "88.graphql"])

    def test_reject_out_of_window_probes_and_early_readback(self):
        data = sample()
        data["checks"][0]["start_ns"] = 4490
        with self.assertRaises(ValueError):
            timed.assess(timed.ISSUES, **data)
        data = sample()
        data["memory"]["frames"][2]["members"]["app"]["end_ns"] += 50
        with self.assertRaises(ValueError):
            timed.assess(timed.ISSUES, **data)

    def test_reject_substituted_request_and_non_integer_clocks(self):
        for key, value in (("request", "0"*64), ("start_ns", True), ("serial", True), ("stage", "timed")):
            data = sample()
            data["rows"][0][key] = value
            with self.assertRaises(ValueError):
                timed.assess(timed.ISSUES, **data)


    def test_verify_recomputes_summary_and_pins(self):
        from argparse import Namespace
        data = sample()
        args = Namespace(profile=timed.ISSUES, source_sha="a"*40, binary_sha256="b"*64)
        trial = dict(profile=args.profile, profile_sha256=timed.workload_profiles.PINS[args.profile],
                     binary_sha256=args.binary_sha256, source_sha_declared=args.source_sha, postgres=170012,
                     driver_sha="d"*40, driver_dirty=False, stage="finished", no_ci=True,
                     summary=timed.assess(args.profile, **data), **data)
        self.assertEqual(timed.verify(trial, args)["persisted"], 88)
        for key, value in (("driver_dirty", True), ("stage", "postcheck"), ("no_ci", False),
                           ("profile_sha256", "d"*64), ("postgres", 180000), ("profile", timed.GRAPHQL),
                           ("source_sha_declared", "d"*40), ("binary_sha256", "f"*64)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                timed.verify(trial | {key: value}, args)
        trial["summary"]["persisted"] = 87
        with self.assertRaises(ValueError):
            timed.verify(trial, args)

    def test_failure_retains_all_latency_samples(self):
        data = sample(timed.GRAPHQL)
        data["rows"][-1]["observed"]["json"] = False
        data["rows"][-1]["end_ns"] += 4
        report = timed.assess(timed.GRAPHQL, **data)
        self.assertEqual((report["attempts"], report["successful"], report["latency_ns"]["p99"]), (80, 79, 44))

    def test_no_readback_on_graphql_and_no_content_in_receipts(self):
        data = sample(timed.GRAPHQL)
        data["checks"] = sample()["checks"]
        with self.assertRaises(ValueError):
            timed.assess(timed.GRAPHQL, **data)
        data = sample()
        data["rows"][13]["observed"]["body"] = "unexpected"
        with self.assertRaises(ValueError):
            timed.assess(timed.ISSUES, **data)


if __name__ == "__main__":
    unittest.main()
