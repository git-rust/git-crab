"""Replay controls for the four fixed T01 native QA cases, with no Ruby or lab."""

from copy import deepcopy
from pathlib import Path
import unittest

import ledger
import qa_native_bindings as bindings
import rspec_file_bridge as files
import rspec_repository_local as repo
import rspec_users as users
import rspec_users_native as driver

KEYS = [*users.MAPPING, repo.FILE_ID]
COMMON = dict(
    postgres="170012",
    ruby="3.4.5",
    stage="done",
    source_sha="a" * 40,
    binary_sha256="b" * 64,
    ce_sha=ledger.CE,
    paired=False,
    behavioral_passes=0,
    scope_approved=False,
    scope_receipt="c" * 64,
    plan_sha256="d" * 64,
    qa_bundle_loaded=False,
    blocked_legs=list(ledger.LEGS),
    packages={"gem": "e" * 64},
    driver_sha256=ledger.digest(Path(driver.__file__).read_bytes()),
    harness_sha256=ledger.digest(driver.HARNESS.read_bytes()),
)


def reports():
    result = {}
    for changed, key in ((False, "users"), (True, "users_altered"), (False, "file"), (True, "altered")):
        row = dict(deepcopy(COMMON), outcome="difference" if changed else "local_match", change=changed)
        if key.startswith("users"):
            row.update(
                mode="native_users_with_local_transport",
                role="non_admin",
                source_blobs={**driver.RUNTIME, users.SOURCE[2:]: driver.USERS_BLOB},
                requests=[
                    dict(id=k, line=line, changed=changed and action == "known", status=200)
                    for k, (action, line, _) in users.MAPPING.items()
                ],
            )
            row["examples"] = [
                dict(id=r["id"], line=r["line"], result="failed" if r["changed"] else "passed")
                for r in row["requests"]
            ]
        else:
            blob, line, title = repo.SPECS[repo.FILE_ID]
            steps = zip(
                repo.FILE_STEPS,
                ("POST", "POST", "GET", "DELETE", "GET", "DELETE"),
                (201, 201, 200, 204, 200, 202),
                strict=True,
            )
            row.update(
                mode="native_file_with_local_transport",
                role="non_admin_owner",
                state="fresh_account",
                source_blobs={**driver.RUNTIME, repo.FILE_ID[2:].split("[")[0]: blob},
                bridge_sha256=ledger.digest(Path(files.__file__).read_bytes()),
                selected=repo.FILE_ID,
                expected=title,
                examples=[dict(id=repo.FILE_ID, line=line, result="failed" if changed else "passed")],
                requests=[
                    dict(step=k, method=m, status=s, changed=changed and k == "read", matched=True)
                    for k, m, s in steps
                ][: 3 if changed else 6],
            )
        result[key] = row
    return result


def qa():
    return {
        key: dict(
            kind="qa",
            id=key,
            suite="T01",
            domain="W03" if key == repo.FILE_ID else "W01",
            ce_blob=repo.SPECS[repo.FILE_ID][0] if key == repo.FILE_ID else driver.USERS_BLOB,
            ce_source="qa/" + key[2:].split("[")[0] + "#L1",
            disposition="required",
            exclusion=None,
            required_legs=list(ledger.LEGS),
            fixture=None,
            roles=[],
            clients=[],
            data_states=[],
            scenario_ids=[],
        )
        for key in KEYS
    }


class NativeBindings(unittest.TestCase):
    def test_complete_control_set(self):
        bindings.validate(reports(), COMMON)

    def test_missing_or_extra_attempt(self):
        for key in reports():
            data = reports()
            del data[key]
            with self.assertRaises(ValueError):
                bindings.validate(data, COMMON)
        with self.assertRaises(ValueError):
            bindings.validate(dict(reports(), old={}), COMMON)

    def test_controls_are_not_success_reports(self):
        for a, b in (("users", "users_altered"), ("file", "altered"), ("file", "users")):
            data = reports()
            data[a], data[b] = data[b], data[a]
            with self.assertRaises(ValueError):
                bindings.validate(data, COMMON)

    def test_rehashed_fields_are_insufficient(self):
        for name in reports():
            for field, value in (
                ("paired", 0),
                ("source_sha", "f" * 40),
                ("postgres", "170013"),
                ("packages", {}),
                ("harness_sha256", "f" * 64),
                ("role", "admin"),
                ("stage", "fixture"),
                ("source_blobs", {}),
                ("driver_sha256", "e" * 64),
                ("plan_sha256", "a" * 64),
                ("scope_receipt", "0" * 64),
                ("behavioral_passes", False),
                ("extra", True),
            ):
                data = reports()
                data[name][field] = value
                with self.subTest(name=name, field=field), self.assertRaises(ValueError):
                    bindings.validate(data, COMMON)

    def test_altered_example_identity_or_exit(self):
        for name in reports():
            for key, value in (("id", "bogus"), ("line", False), ("result", "pending")):
                data = reports()
                data[name]["examples"][0][key] = value
                with self.assertRaises(ValueError):
                    bindings.validate(data, COMMON)

    def test_status_and_order(self):
        for name in reports():
            data = reports()
            data[name]["requests"].reverse()
            with self.assertRaises(ValueError):
                bindings.validate(data, COMMON)
            data = reports()
            data[name]["requests"][0]["status"] = 500
            with self.assertRaises(ValueError):
                bindings.validate(data, COMMON)

    def test_changed_read_cannot_have_a_delete(self):
        data = reports()
        data["altered"]["requests"].append(data["file"]["requests"][3])
        with self.assertRaises(ValueError):
            bindings.validate(data, COMMON)

    def test_mismatched_write_or_unchanged_control(self):
        for field, value in (("changed", False), ("method", "POST"), ("matched", False)):
            data = reports()
            data["altered"]["requests"][2][field] = value
            with self.assertRaises(ValueError):
                bindings.validate(data, COMMON)

    def test_four_cases_and_six_legs_each(self):
        patches, cases, proof = bindings.propose(qa())
        self.assertEqual([p["id"] for p in patches], KEYS)
        self.assertEqual([p["scenario_ids"][0] for p in patches], [c["case_id"] for c in cases])
        self.assertEqual([p["case_id"] for p in proof], [c["case_id"] for c in cases])
        self.assertEqual(len(list(ledger.plan_steps(cases))), 54)
        self.assertEqual([s["id"] for s in cases[-1]["steps"]], list(repo.FILE_STEPS))
        self.assertTrue(all(c["legs"] == list(ledger.LEGS) for c in cases))

    def test_controls_do_not_create_another_scenario(self):
        _, cases, proof = bindings.propose(qa())
        self.assertEqual([item["changed"] for item in proof], [False, True, False, True])
        self.assertEqual(
            [item["case_id"] for item in cases],
            [
                "qa.native.users.list",
                "qa.native.users.known",
                "qa.native.users.absent",
                "qa.native.file.lifecycle",
            ],
        )

    def test_an_extra_request_in_a_passing_capture_is_not_ignored(self):
        data = reports()
        data["file"]["requests"].append(data["file"]["requests"][-1])
        with self.assertRaises(ValueError):
            bindings.validate(data, COMMON)

    def test_conflicting_inventory_keeps_prior_assignments(self):
        for key in KEYS:
            for field, value in (
                ("scenario_ids", ["old"]),
                ("roles", ["admin"]),
                ("fixture", "old"),
                ("ce_blob", "a" * 40),
                ("domain", "W11"),
                ("suite", "T02"),
                ("required_legs", ["A"]),
                ("exclusion", "skip"),
                ("ce_source", "old"),
            ):
                rows = qa()
                rows[key][field] = value
                with self.subTest(key=key, field=field), self.assertRaises(ValueError):
                    bindings.propose(rows)


if __name__ == "__main__":
    unittest.main()
