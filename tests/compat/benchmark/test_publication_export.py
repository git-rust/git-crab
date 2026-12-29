"""R01. Check public HTTP outputs as a reader, independent of the scoring and rendering code."""

from collections import Counter
import csv
from decimal import Decimal, ROUND_DOWN
from html import unescape
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import unquote

import ledger
import test_ledger
import test_reproduce
from test_reproduce_details import Dashboard, alias


LEGS = ("A", "B", "C", "converted_forward", "converted_reverse", "rollback")
CANARY_HEADER = "synthetic-token-725"
CANARY_SESSION = "synthetic-cookie-384"
EMAIL = "reader927@example.invalid"
PHONE = "+1-202-555-0148"
LABEL = "private-label"
STEP = "private-field"
MARKERS = (CANARY_HEADER, CANARY_SESSION, EMAIL, PHONE, LABEL, STEP, "private-actor", "private-client", "private-run")
DOMAINS = ("W02", "W02", "D01", LABEL)


def fixture(root, mode, *, previous=False):
    """Two clients share one outcome. Fail different sides and legs without changing the plan."""
    root.mkdir()
    run, scope, _, _ = test_ledger.fixture()
    run["run_id"] = "private-run-old" if previous else "private-run-new"
    if previous:
        run.update(gitcrab_sha="6" * 40, binary_sha256="7" * 64)
        scope["gitcrab_sha"] = run["gitcrab_sha"]
    cases, inventory, rules, records = [], [], {}, []
    for i, domain in enumerate(DOMAINS):
        name = f"private-client-{i}"
        case = dict(case_id=name, domain=domain, driver="contract", client=name, role="private-actor",
                    config="private", data_state="full", legs=["A", "B"], steps=[dict(id=STEP, kind="read")])
        cases.append(case)
        inventory.append(dict(id=name, kind="rest", exclusion=None, implementation="needs_tests",
                              disposition="required", scenario_ids=[name], roles=[case["role"]],
                              clients=[name], data_states=["full"], required_legs=case["legs"]))
        step = dict(id=STEP, status=200, effects=0, fields={f"/body/{STEP}": dict(op="expect", value=EMAIL)})
        rules[name] = dict(outcome=domain, purpose="behavior", attempts=1,
                           policy=dict(case_id=name, version=1, steps=[step]))
        for leg in case["legs"]:
            for side in ledger.SIDES:
                blocked = side == "candidate" and (mode == "boot" or (mode == "mixed" and i == 3 and leg == "B"))
                event = dict(run_id=run["run_id"], case_id=name, attempt=1, leg=leg, step=STEP,
                             side=side, state="blocked" if blocked else "observed")
                wrong = mode == "mixed" and (i, leg, side) in ((2, "B", "candidate"), (3, "A", "reference"))
                data = dict(transport=True, fixture_ok=True, status=200, effects=[],
                            body={STEP: PHONE if wrong else EMAIL, "phone": PHONE},
                            headers={"Authorization": f"Bearer {CANARY_HEADER}", "Set-Cookie": f"id={CANARY_SESSION}"})
                if blocked:
                    data = dict(stage="boot", reason="startup_refused", detail=dict(user=EMAIL, token=CANARY_HEADER))
                records.append((event, data))
    raw = b"".join(ledger.encode(row) for row in inventory)
    scope.update(counts={"rest": len(cases)}, approved=True, blockers={}, plan_sha256=ledger.digest(raw))
    run.update(profile_sha256=ledger.digest(ledger.encode(cases)), scope_sha256=ledger.digest(ledger.encode(scope)),
               plan_sha256=scope["plan_sha256"])
    (root / "inventory.jsonl").write_bytes(raw)
    (root / "scope.lock.json").write_bytes(ledger.encode(scope))
    (root / "rules").write_bytes(ledger.encode(rules))
    receipt = ledger.seal(root / "ledger", run, scope, cases, records)
    return run, dict(ledger=root / "ledger", receipt=receipt, scope=root, rules=root / "rules",
                     lock=ledger.digest(ledger.encode([run, rules])))


def ratio(part, total):
    text = "N/A"
    if total:
        value = (Decimal(part * 100) / total).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        text = format(value, "f").rstrip("0").rstrip(".") + "%"
    return dict(numerator=part, denominator=total, percent=text)


def count(rows, column):
    statuses = [row[column] for row in rows if row[column] != "unplanned"]
    total, passed, diff = len(statuses), statuses.count("match"), statuses.count("difference")
    return dict(N=total, P=passed, D=diff, unresolved=total - passed - diff,
                compatibility=ratio(passed, total), coverage=ratio(passed + diff, total),
                agreement=ratio(passed, passed + diff))


def table(files, name):
    return list(csv.DictReader(io.StringIO(files[name + ".csv"])))


class Export(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.out = self.home / "report"

    def prepare(self, mode, *, history=False, performance=False):
        run, inputs = fixture(self.home / "current", mode)
        self.expected = {"cases.csv", "bindings.csv", "blockers.csv", "differences.csv",
                         "details.html", "summary.json", "compat_report.md"}
        if history:
            self.expected.add("history.csv")
            _, old = fixture(self.home / "previous", "pass", previous=True)
            inputs.update({"previous_" + k: v for k, v in old.items()})
        if performance:
            self.expected.add("performance.csv")
            inputs.update(test_reproduce.series(run, self.home, 12 if mode == "mixed" else 10,
                                                count=400, block="C" if mode == "missing" else None))
        self.inputs = inputs
        private = b"".join(p.read_bytes() for p in inputs["ledger"].rglob("*") if p.is_file())
        for marker in MARKERS:
            self.assertIn(marker.encode(), private)

    def cli(self, action):
        script = Path(__file__).with_name("publication.py").resolve()
        args = ["--out", self.out]
        for key, value in self.inputs.items():
            args.extend(["--" + key.replace("_", "-"), str(value)])
        result = subprocess.run([sys.executable, "-B", script, action, *args],
                                cwd=self.home, capture_output=True, timeout=30, text=True, check=False)
        self.assertEqual(result.stderr, "")
        self.clean(result.stdout)
        return result.returncode, json.loads(result.stdout)

    def clean(self, text):
        decoded = unquote(unescape(text)).casefold()
        for marker in MARKERS:
            self.assertNotIn(marker, decoded)

    def audit(self, files, process):
        self.assertEqual(set(files), self.expected)
        for text in files.values():
            self.clean(text)
        summary = json.loads(files["summary.json"])
        md = files["compat_report.md"]
        self.assertEqual(summary["version"], 1)
        metadata = summary["provenance"]
        run = json.loads((self.inputs["ledger"] / "run.json").read_bytes())
        self.assertEqual(metadata["driver"], "contract")
        self.assertEqual(metadata["driver_sha"], run["driver_sha"])
        for name in ("run_id", "runtime", "clock", "fixture_seed"):
            self.assertEqual(metadata[name], alias(run[name]))
            self.assertIn(metadata[name], md)
        for key in ("image_sha256", "machine_sha256", "config_sha256", "fixture_sha256", "plan_sha256"):
            self.assertEqual(metadata[key], run[key])
            self.assertIn(run[key], md)
        self.assertEqual(summary["claim"], "HTTP profile only")
        self.assertIn(f"Scope — {summary['claim']}.", md)
        self.assertEqual(summary["receipt"], self.inputs["receipt"])
        self.assertEqual(summary["lock_sha256"], self.inputs["lock"])
        self.assertIn(summary["receipt"], md)
        cases = table(files, "cases")
        bindings = table(files, "bindings")
        self.assertEqual(len(cases), 3)
        self.assertEqual(len({case["key"] for case in cases}), len(cases))
        owners = {alias(f"private-client-{i}"): alias(d) if d == LABEL else d for i, d in enumerate(DOMAINS)}
        self.assertCountEqual([row["case"] for row in bindings], owners.keys())
        review = dict.fromkeys(("mapped", "total", "reviewed"), len(bindings))
        self.assertEqual(summary["review"], {alias("rest"): review})
        keys = {alias([d, "private-actor", "private", "full"]): alias(d) if d == LABEL else d for d in DOMAINS}
        self.assertEqual(set(keys.values()), set(summary["domains"]))
        for row in bindings:
            self.assertEqual(keys[row["key"]], owners[row["case"]])
        self.assertEqual(set(keys), {case["key"] for case in cases})
        for case in cases:
            self.assertEqual(int(case["clients"]), sum(row["key"] == case["key"] for row in bindings))
            self.assertEqual([leg for leg in LEGS if case[leg] != "unplanned"], ["A", "B"])
            labels = {case[leg] for leg in LEGS} - {"unplanned"}
            self.assertTrue(labels and labels <= {"match", "difference", "unresolved"})
            expected = "difference" if "difference" in labels else "unresolved" if "unresolved" in labels else "match"
            self.assertEqual(case["status"], expected)

        full = count(cases, "status")
        directions = {leg: count(cases, leg) for leg in LEGS}
        self.assertEqual(summary["full"], full)
        self.assertEqual(summary["directions"], directions)
        totals = {"All required legs": full, **directions}
        for owner, view in summary["domains"].items():
            subset = [case for case in cases if keys[case["key"]] == owner]
            totals[owner] = count(subset, "status")
            self.assertEqual(view["full"], totals[owner])
            self.assertEqual(view["directions"], {leg: count(subset, leg) for leg in LEGS})
        rows = [tuple(part.strip() for part in line.split("|")[1:-1])
                for line in md.splitlines() if line.startswith("|")]
        expected_rows = [(key, *(str(t[k]) for k in ("N", "P", "D", "unresolved")),
                          *(t[k]["percent"] for k in ("compatibility", "coverage", "agreement")))
                         for key, t in totals.items()]
        self.assertCountEqual([r for r in rows if len(r) == 8 and r[1].isdigit()], expected_rows)
        self.details(files, summary, bindings, owners, cases)
        history = self.history(files, summary, rows, cases)
        budget = self.performance(files, summary, rows)
        matched = full["P"] == full["N"] > 0
        self.assertEqual(summary["decisions"], dict(compatibility=matched, release=False, direct=False,
                         functional=directions["A"]["P"] == directions["A"]["N"], recovery=False,
                         conversion=False, integrity=False, performance=False, service_limit=False))
        code, result = process
        self.assertEqual(result, dict(verified=True, claim="HTTP profile only", release=False,
                                     serial_budget_met=budget, unchanged_scope_pass=history,
                                     compatibility=full["compatibility"]))
        self.assertEqual(code, 0 if matched and budget is not False and history is not False else 1)
        return full

    def details(self, files, summary, bindings, owners, cases):
        blockers = table(files, "blockers")
        self.assertEqual(summary["blockers"], len(blockers))
        self.assertIn(f"Blocker records — {len(blockers)}.", files["compat_report.md"])
        diffs = table(files, "differences")
        self.assertCountEqual([(b["case"], b["leg"], b["attempt"], b["step"], b["reason"])
                               for b in blockers if b["attempt"]],
                              [(d["case"], d["leg"], d["attempt"], d["step"], d["result"]) for d in diffs])
        for row in diffs:
            self.assertIn({"key": row["key"], "case": row["case"]}, bindings)
            self.assertEqual(row["owner"], owners[row["case"]])
        for case in cases:
            for leg in ("A", "B"):
                reasons = {d["result"] for d in diffs if d["key"] == case["key"] and d["leg"] == leg}
                expected = "match" if not reasons else "difference" if "difference" in reasons else "unresolved"
                self.assertEqual(case[leg], expected)
        page = Dashboard()
        page.feed(files["details.html"])
        page.close()
        self.assertCountEqual(page.entries, diffs)
        counts = Counter(d["result"] for d in diffs)
        # One observation on each side per client and planned leg, including a bad reference.
        events = 2 * sum(int(c["clients"]) * sum(c[leg] != "unplanned" for leg in LEGS) for c in cases)
        self.assertEqual(summary["execution"], dict(expected=events, observed=events - counts["blocked"],
                                                    blocked=counts["blocked"], invalid_oracle=0,
                                                    flaky=0, lab_error=0, missing=0, skipped=0))
        self.assertCountEqual(re.findall(r"<h2>(.*?)</h2>", files["details.html"]),
                              [f"{status} ({n})" for status, n in counts.items()])

    def history(self, files, summary, rows, cases):
        if "history.csv" not in files:
            self.assertNotIn("history", summary)
            return None
        history = table(files, "history")
        self.assertIs(summary["history"]["historical"], True)
        self.assertEqual(summary["history"]["receipt"], self.inputs["previous_receipt"])
        self.assertIn(self.inputs["previous_receipt"], files["compat_report.md"])
        self.assertCountEqual([(r["key"], r["current"]) for r in history],
                              [(c["key"], c["status"]) for c in cases])
        for row in history:
            self.assertEqual(row["historical"], "match")
            self.assertEqual(row["previous_definition"], row["current_definition"])
            self.assertEqual(row["transition"], {"match": "still_matching", "difference": "regressed",
                                                 "unresolved": "inconclusive"}[row["current"]])
        totals = Counter(row["transition"] for row in history)
        self.assertEqual(summary["history"]["counts"], totals)
        self.assertCountEqual([row for row in rows if len(row) == 2 and row[1].isdigit()],
                              [(name, str(n)) for name, n in totals.items()])
        passed = set(totals) == {"still_matching"}
        self.assertIs(summary["history"]["unchanged_scope_pass"], passed)
        return passed

    def performance(self, files, summary, rows):
        stats = summary["performance"]
        if "performance.csv" not in files:
            self.assertEqual(stats, "not_evaluated")
            self.assertIn("No performance series supplied.", files["compat_report.md"])
            return None
        data = table(files, "performance")
        self.assertEqual(stats["receipt"], self.inputs["serial_receipt"])
        self.assertEqual(stats["lock"], self.inputs["serial_lock"])
        self.assertIs(stats["release"], False)
        self.assertIs(stats["capacity_verified"], False)
        self.assertEqual(set(stats["legs"]), {"A", "B", "C"})
        self.assertCountEqual([(r["leg"], r["metric"]) for r in data],
                              [(leg, name) for leg, info in stats["legs"].items()
                               for name in info["metrics"] or [""]])
        for row in data:
            leg, name = row["leg"], row["metric"]
            info = stats["legs"][leg]
            self.assertEqual(row["status"], info["status"])
            self.assertEqual(row["blockers"], ",".join(info["blockers"]))
            if not name:
                self.assertEqual(row["status"], "blocked")
                self.assertFalse(any(value for key, value in row.items() if key not in {"leg", "status", "blockers"}))
                continue
            # These synthetic trials repeat a constant pair, so the median delta is exact.
            before, after = Decimal(row["baseline"]), Decimal(row["candidate"])
            self.assertEqual(Decimal(row["delta"]), after - before)
            self.assertEqual(Decimal(row["change_pct"]), (after - before) * 100 / before)
            self.assertEqual(row["status"], "not_met" if row["blockers"] else "met")
            metric = info["metrics"][name]
            for key in ("baseline", "candidate", "delta", "change_pct", "unstable"):
                self.assertEqual(row[key], str(metric[key]))
            self.assertEqual(row["worse_trials"], str(len(metric["worse_trials"])))
            for key, lower, upper in (("delta_median_ci95", "delta_low95", "delta_high95"),
                                      ("change_median_ci95_pct", "change_low95_pct", "change_high95_pct")):
                self.assertEqual([row[lower], row[upper]], list(map(str, metric[key])))
        self.assertCountEqual([row for row in rows if len(row) == 4 and row[0] in LEGS],
                              [(leg, " → ".join(info["pair"]), info["status"], ", ".join(info["blockers"]) or "none")
                               for leg, info in stats["legs"].items()])
        self.assertCountEqual([row for row in rows if len(row) == 6 and row[0] in LEGS],
                              [tuple(r[k] for k in ("leg", "metric", "baseline", "candidate", "delta", "change_pct"))
                               for r in data if r["metric"]])
        passed = all(row["status"] == "met" for row in data)
        self.assertIs(stats["serial_budget_met"], passed)
        return passed

    def golden(self, mode, expected, **options):
        self.prepare(mode, **options)
        written = self.cli("write")
        self.assertEqual(written[0], 0 if mode == "pass" else 1)
        self.assertEqual(written, self.cli("verify"))
        files = {path.name: path.read_text() for path in self.out.iterdir()}
        full = self.audit(files, written)
        self.assertEqual(tuple(full[k] for k in ("P", "D", "unresolved")), expected)
        return files, written

    def test_passing_bundle(self):
        _, process = self.golden("pass", (3, 0, 0), history=True, performance=True)
        self.assertTrue(process[1]["serial_budget_met"])
        self.assertTrue(process[1]["unchanged_scope_pass"])

    def test_mixed_bundle_and_tamper_controls(self):
        files, process = self.golden("mixed", (1, 1, 1), history=True, performance=True)
        self.assertIn("| A | mean_mib | 10.0 | 12.0 | 2.0 | 20.0 |", files["compat_report.md"])
        self.assertEqual(process[1]["compatibility"]["percent"], "33.33%")
        self.assertFalse(process[1]["serial_budget_met"])
        self.assertFalse(process[1]["unchanged_scope_pass"])
        for file in files:
            with self.subTest(leak=file), self.assertRaises(AssertionError):
                self.audit({**files, file: files[file] + EMAIL.replace("@", "%40")}, process)
        missing = alias("private-client-2")
        wrong = alias("private-client-1")
        for file, before, after in (("summary.json", '"P":1', '"P":5'),
                                    ("compat_report.md", "33.33%", "33.34%"),
                                    ("cases.csv", ",difference,", ",match,"),
                                    ("bindings.csv", missing, wrong),
                                    ("differences.csv", missing, wrong),
                                    ("blockers.csv", missing, wrong),
                                    ("history.csv", ",regressed,", ",resolved,"),
                                    ("performance.csv", ",met,", ",blocked,"),
                                    ("details.html", "difference (1)", "difference (2)")):
            with self.subTest(tamper=file):
                self.assertIn(before, files[file])
                with self.assertRaises(AssertionError):
                    self.audit({**files, file: files[file].replace(before, after, 1)}, process)
        with self.assertRaises(AssertionError):
            self.audit(files, (0, process[1]))

    def test_startup_refusal(self):
        files, _ = self.golden("boot", (0, 0, 3))
        self.assertEqual([row["result"] for row in table(files, "differences")], ["blocked"] * 8)

    def test_missing_series(self):
        files, (code, result) = self.golden("missing", (3, 0, 0), performance=True)
        self.assertEqual(code, 1)
        self.assertFalse(result["serial_budget_met"])
        self.assertEqual([r["leg"] for r in table(files, "performance") if r["status"] == "blocked"], ["C"])

    def test_invalid_artifact(self):
        self.golden("pass", (3, 0, 0))
        next((self.home / "current/ledger/artifacts").iterdir()).write_text(CANARY_HEADER)
        invalid = (2, {"verified": False, "release": False})
        self.assertEqual(self.cli("verify"), invalid)
        self.out = self.home / "fresh"
        self.assertEqual(self.cli("write"), invalid)
        self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
