"""Offline local-driver replay controls. No live processes, databases or networks."""
from copy import deepcopy
import unittest
from unittest.mock import patch

import ledger
import memory_trace as meter
import samples
import samples_local as profile
import test_memory_trace
import test_samples

PINS = dict(binary_sha256="b"*64, source_sha="c"*40)


def example():
    perf = test_samples.Series().trial(costs={7: 3})
    perf["raw"]["target"] = "rust"
    trace = test_memory_trace.trial(perf["raw"]["pss"])
    for frame in trace["raw"]["frames"]:
        del frame["members"]["worker"]
    trace["summary"] = meter.summarize(trace["raw"], **profile.PLAN)
    return dict(scope=profile.scope(), source_sha_declared=PINS["source_sha"],
                binary_sha256=PINS["binary_sha256"], driver_dirty=False, driver_sha="d"*40,
                postgres=170012, fixture_sha256="a"*64, cycle_sha256=["a"*64]*3, performance=perf,
                memory=trace, rank_quality=profile.ranks(perf), stage="finished", no_ci=True)


def replies():
    user, project, issues, branches = deepcopy(test_samples.PAYLOADS)
    issues[0]["title"] = profile.TITLE
    branches[0]["commit"]["id"] = "a"*40
    return [user, project, issues, branches]


class Local(unittest.TestCase):
    def test_slow_branch_and_sparse_tails(self):
        record = example()
        summary = profile.verify(ledger.decode(ledger.encode(record)), **PINS)
        self.assertEqual(summary["operations"]["branches"]["latency_ns"],
                         dict(p50=1_000_000, p95=3_000_000, p99=3_000_000))
        self.assertEqual(record["rank_quality"]["branches"], dict(n=2, insufficient=["p95", "p99"]))
        self.assertFalse(record["scope"]["capacity_verified"])
        self.assertEqual(record["scope"]["blocked_legs"], list(ledger.LEGS))

    def test_wrong_rank_or_quality(self):
        for label in ("p50", "p95", "p99"):
            record = example()
            perf = record["performance"]
            perf["summary"]["operations"]["issues"]["latency_ns"][label] += 1
            with self.subTest(label=label), self.assertRaisesRegex(ValueError, "percentile"):
                profile.ranks(perf)
            with self.assertRaisesRegex(ValueError, "summary"):
                profile.verify(record, **PINS)
        record = example()
        record["rank_quality"]["branches"]["insufficient"] = []
        with self.assertRaisesRegex(ValueError, "rank quality"):
            profile.verify(record, **PINS)

    def test_identity_change_despite_successes(self):
        group = replies()
        record = example()
        record["fixture_sha256"] = profile.cycles(group * 3)[0]
        record["cycle_sha256"] = profile.cycles(group * 3)
        profile.verify(record, **PINS)
        changed = replies()
        changed[-1][0]["commit"]["id"] = "b"*40
        record["cycle_sha256"] = profile.cycles(group + changed + group)
        with self.assertRaisesRegex(ValueError, "fixture changed"):
            profile.verify(record, **PINS)

    def test_wrong_role_contents_or_issue(self):
        for index, value in ((0, {"is_admin": True}), (2, []), (2, [{"title": "different", "iid": 4,
                                  "project_id": 23}]), (3, replies()[3]*2)):
            group = replies()
            if index == 0:
                group[0].update(value)
            else:
                group[index] = value
            with self.subTest(index=index), self.assertRaises(ValueError):
                profile.cycles(group * 3)
        with self.assertRaises(ValueError):
            profile.cycles(replies())

    def test_mismatch_and_incomplete_run(self):
        record = example()
        for k, v in dict(driver_dirty=True, no_ci=False, stage="blocked", source_sha_declared="a"*40,
                         binary_sha256="a"*64, postgres=160009, cycle_sha256=["a"*64]*2,
                         scope=dict(profile.scope(), paired=True)).items():
            with self.subTest(k=k), self.assertRaises(ValueError):
                profile.verify(dict(record, **{k: v}), **PINS)

    def test_meter_must_match_raw_series(self):
        record = example()
        trace = record["memory"]
        trace["raw"]["frames"][2]["members"]["app"]["pss_bytes"] -= 1024
        trace["summary"] = meter.summarize(trace["raw"], **profile.PLAN)
        with self.assertRaisesRegex(ValueError, "PSS differs"):
            profile.verify(record, **PINS)

    def test_warmup_and_attempts_required(self):
        for index in (0, 7):
            record = example()
            raw = record["performance"]["raw"]
            raw["requests"][index]["semantic_ok"] = False
            record["performance"]["summary"] = samples.summarize(raw, target="rust", count=8)
            with self.assertRaisesRegex(ValueError, "unsuccessful"):
                profile.verify(record, **PINS)

    def test_one_loopback_trial_and_no_payloads_saved(self):
        actor, project, issues, branches = replies()
        values = dict(zip(samples.GETS.values(), (actor, project, issues, branches)))
        calls = []

        def request(origin, token, method, path, *, timeout, trace):
            self.assertEqual((origin, method, timeout), ("http://127.0.0.1:12345", "GET", samples.TIMEOUT))
            calls.append(path)
            trace["received_bytes"] = 20
            return 200, {}, values[path]

        class App:
            @staticmethod
            def poll():
                return None

        class Stub:
            raw = example()["memory"]["raw"]

            def __call__(self):
                return 1

        data = {}
        with patch.object(meter, "Probe", return_value=Stub()), patch.object(profile.local.client, "request", request):
            profile.measure(App(), 12345, "fake-local-only", data)
        self.assertEqual(calls, list(samples.GETS.values()) * 3)
        for value in (b"fake-local-only", profile.TITLE.encode(), b"swapowner"):
            self.assertNotIn(value, ledger.encode(data))


if __name__ == "__main__":
    unittest.main()
