"""Driver boundary and inventory binding controls."""
from pathlib import Path
import tempfile
import unittest

import ingest
import ledger
from test_ledger import fixture


class Ingest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.run, self.scope, self.profile, self.events = fixture()
        self.plan = dict(kind="rest", id="PUT /projects/:id", exclusion=None, disposition="required",
                         scenario_ids=["move.project"], required_legs=["A", "B"])
        self.prepare()

    def prepare(self):
        raw = ledger.encode(self.plan)
        self.scope.update(counts={"rest": 1}, approved=True, blockers={}, plan_sha256=ledger.digest(raw))
        self.run.update(plan_sha256=self.scope["plan_sha256"],
                        scope_sha256=ledger.digest(ledger.encode(self.scope)),
                        profile_sha256=ledger.digest(ledger.encode(self.profile)))
        (self.root / "inventory.jsonl").write_bytes(raw)
        for key, value in (("scope.lock", self.scope), ("run", self.run), ("profile", self.profile)):
            (self.root / (key + ".json")).write_bytes(ledger.encode(value))

    def pack(self, *batches):
        paths = []
        for i, batch in enumerate(batches):
            path = self.root / str(i)
            path.write_bytes(ledger.encode(batch))
            paths.append(path)
        return ingest.pack(self.root, self.root / "run.json", self.root / "profile.json",
                           paths, self.root / "out")

    def test_combine_independent_shards(self):
        receipt = self.pack(*(ingest.shard(self.run, "contract", self.events[start:start+4])
                              for start in (0, 4)))
        run, scope, profile, events = ledger.verify(self.root / "out", receipt)
        self.assertEqual((run, scope, profile, events), (self.run, self.scope, self.profile, self.events))

    def test_missing_shard(self):
        with self.assertRaisesRegex(ValueError, "missing"):
            self.pack(ingest.shard(self.run, "contract", self.events[:4]))

    def test_mixed_runs_and_drivers(self):
        for run, driver in ((dict(self.run, fixture_seed="seed-2"), "contract"),
                            (self.run, "browser")):
            with self.assertRaises(ValueError):
                list(ingest.collect(self.run, self.profile, [ingest.shard(run, driver, self.events)]))

    def test_e8_diagnostics_and_conversions_are_separate(self):
        for driver in ("e8_direct", "e8_converted"):
            self.profile[0]["driver"] = driver
            self.prepare()
            with self.assertRaises(ValueError):
                list(ingest.collect(self.run, self.profile, [ingest.shard(self.run, driver, self.events)]))

    def test_changed_inventory_and_omitted_legs(self):
        self.plan["required_legs"].append("C")
        self.prepare()
        with self.assertRaisesRegex(ValueError, "leg"):
            ledger.check_inventory(self.root, self.profile)
        self.plan["required_legs"].remove("C")
        self.prepare()
        self.plan["id"] = "GET /projects/:id"
        (self.root / "inventory.jsonl").write_bytes(ledger.encode(self.plan))
        with self.assertRaisesRegex(ValueError, "inventory"):
            ledger.check_inventory(self.root, self.profile)

    def test_unmapped_case_cannot_fill_a_sealed_scope(self):
        self.plan["scenario_ids"] = ["other"]
        self.prepare()
        with self.assertRaisesRegex(ValueError, "incomplete"):
            ledger.check_inventory(self.root, self.profile)

    def test_reject_measurement_coercion_and_wrong_origin(self):
        for kind, body in (
            ("measurement", dict(operation="get", start_ns=0, duration_ns=True,
                                 completed=True, warmup=False)),
            ("transfer", dict(origin="gitcrab", stage="copy", checkpoint_sha256="a"*64,
                              copy_sha256="b"*64, confirmed=True)),
        ):
            self.profile[0]["steps"][0]["kind"] = kind
            with self.assertRaises(ValueError):
                ledger.validate_payloads(self.profile, [(dict(self.events[0][0], leg="B"), body)])

    def test_evidence_from_all_driver_families(self):
        cases, rows = [], []
        for driver in ledger.DRIVERS:
            leg = {"e8_direct": "C", "e8_converted": "converted_reverse"}.get(driver, "A")
            cases.append(dict(self.profile[0], case_id=driver, driver=driver, legs=[leg],
                              steps=[dict(id="sample", kind="transfer" if driver.startswith("e8")
                                          else "measurement" if driver == "capacity" else "read")]))
            data = {"source": driver}
            if driver.startswith("e8"):
                data = dict(origin="gitcrab", stage="copy", checkpoint_sha256="7"*64,
                            copy_sha256="8"*64, confirmed=False)
            elif driver == "capacity":
                data = dict(operation="issue", start_ns=20, duration_ns=8, completed=True, warmup=False)
            for side in ledger.SIDES:
                rows.append((dict(self.events[0][0], case_id=driver, side=side, leg=leg,
                                  step="sample"), data))
        self.profile[:] = cases
        self.plan.update(scenario_ids=["contract"], required_legs=["A"])
        self.prepare()
        self.scope.update(approved=False, blockers={"needs_disposition": 1})
        self.run.update(scope_sha256=ledger.digest(ledger.encode(self.scope)))
        (self.root / "scope.lock.json").write_bytes(ledger.encode(self.scope))
        (self.root / "run.json").write_bytes(ledger.encode(self.run))
        batches = [ingest.shard(self.run, driver, rows[i*2:i*2+2])
                   for i, driver in enumerate(ledger.DRIVERS)]
        receipt = self.pack(*batches)
        self.assertEqual(ledger.verify(self.root / "out", receipt)[3], rows)


if __name__ == "__main__":
    unittest.main()
