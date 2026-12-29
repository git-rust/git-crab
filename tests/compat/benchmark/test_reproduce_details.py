"""R03. Audit the R01 HTTP drill-down against a two-step, two-run acceptance fixture."""
from collections import Counter
import csv
import unittest
from unittest.mock import patch

import ledger
import publication
import report_details
import reproduce
from reproduce_details import Dashboard
import test_reproduce


COLUMNS = ("key", "case", "owner", "role", "client", "leg", "attempt", "step", "side",
           "result", "diagnostic", "field", "path_key", "reference", "candidate", "selector")


def alias(value):
    return "key-" + ledger.digest(ledger.encode(value))


def expected_rows(spec):
    """Independently enumerate the intended failures and join them to verified event digests."""
    run, _, profile, _ = ledger.verify(spec.bundle, spec.receipt)
    events = ledger.decode(ledger.read_file(spec.bundle, "events.json"))
    refs = {(e["case_id"], e["leg"], e["attempt"], e["step"], e["side"]):
            "sha256-" + e["artifact_sha256"] for e in events}
    rows = []

    def add(case, leg, attempt, step, result, why, path=None, side="comparison"):
        name = profile[case]["case_id"]
        selector = [run["profile_sha256"], name, leg, attempt, step]
        key = alias([name, "owner", "private", "full"])
        addresses = [refs[name, leg, attempt, step, direction] if step else "unavailable"
                     for direction in ("reference", "candidate")]
        rows.append((key, alias(name), "W02", "owner", "rest", leg, str(attempt or "all"),
                     alias(step) if step else "unavailable", side, result, why,
                     "/body/*" if path else "unspecified", alias(path) if path else "unavailable",
                     *addresses, alias(selector)))

    for attempt in (1, 2):
        add(0, "A", attempt, "reload", "difference", "value", "/body/saved")
        for step in ("write", "reload"):
            for side in ("reference", "candidate"):
                add(0, "B", attempt, step, "blocked", "incomplete", side=side)
        add(1, "B", attempt, "reload", "invalid_oracle", "identity", "/body/id")
        for case in (0, 1):
            # The HTTP-only adapter supplies no transactional probes.
            add(case, "C", attempt, None, "lab_error", "probes")
    add(1, "A", 1, "write", "difference", "value", "/body/role")
    add(1, "A", None, None, "flaky", "mixed_attempts")
    return Counter(rows)


def audit(spec):
    expected = expected_rows(spec)
    with (spec.report / "differences.csv").open(newline="", encoding="utf-8") as handle:
        reader = csv.reader(handle)
        ledger.require(tuple(next(reader)) == COLUMNS, "unexpected columns")
        ledger.require(Counter(map(tuple, reader)) == expected, "CSV disagrees with primary evidence")
    dashboard = Dashboard()
    dashboard.feed(ledger.read_file(spec.report, "details.html").decode())
    dashboard.close()
    for entry in dashboard.entries:
        ledger.fields(entry, COLUMNS)
    displayed = Counter(tuple(row[k] for k in COLUMNS) for row in dashboard.entries)
    ledger.require(displayed == expected, "dashboard disagrees with primary evidence")
    # Keep side, step, selector and multiplicity. Artifact digests are bound to different run IDs.
    return Counter(row[:13] + row[15:] for row in expected.elements())


class ReviewDetails(unittest.TestCase):
    def setUp(self):
        fixture = self.fixture = test_reproduce.Reproduce()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.prepare(attempts=2, legs=["A", "B", "C"])
        for case in fixture.cases:
            case["steps"] = [dict(id="write", kind="write"), dict(id="reload", kind="readback")]
            policy = fixture.rules[case["case_id"]]["policy"]
            policy["steps"] = [
                dict(id="write", status=201, effects=0, fields={
                    "/body/id": dict(op="bind", name="issue", domain="issue"),
                    "/body/role": dict(op="expect", value="owner")}),
                dict(id="reload", status=200, effects=0, fields={
                    "/body/id": dict(op="ref", name="issue"),
                    "/body/saved": dict(op="expect", value=True)})]

    def records(self, run_id):
        for index, case in enumerate(self.fixture.cases):
            for leg in case["legs"]:
                for attempt in (1, 2):
                    for step in ("write", "reload"):
                        for side in ledger.SIDES:
                            event = dict(case_id=case["case_id"], run_id=run_id, leg=leg, attempt=attempt,
                                         step=step, side=side, state="observed")
                            if leg == "B" and index == 0:
                                event["state"] = "blocked"
                                yield event, dict(reason="private-diagnostic")
                                continue
                            body = dict(id=17 + int(side == "candidate"), role="owner", saved=True)
                            if side == "candidate" and leg == "A":
                                if index == 0 and step == "reload":
                                    body["saved"] = False
                                if index == 1 and attempt == 1 and step == "write":
                                    body["role"] = "private-wrong-role"
                            if leg == "B" and index == 1:
                                # Bad reference on step two takes precedence over a candidate difference on step one.
                                if side == "reference" and step == "reload":
                                    body["id"] += 1
                                if side == "candidate" and step == "write":
                                    body["role"] = "private-wrong-role"
                            yield event, dict(body=body, status=201 if step == "write" else 200,
                                              transport=True, fixture_ok=True, headers={}, effects=[])

    def capture(self, name):
        f = self.fixture
        run = dict(f.run, run_id=name, profile_sha256=ledger.digest(ledger.encode(f.cases)))
        records = list(self.records(name))
        bundle = f.home / (name + "-ledger")
        receipt = ledger.seal(bundle, run, f.lock, f.cases, records if name == "one" else records[::-1])
        lock = ledger.digest(ledger.encode([run, f.rules]))
        report = f.home / (name + "-report")
        report.mkdir()
        for filename, raw in publication.rebuild(bundle, receipt, f.scope, f.rules, lock).items():
            (report / filename).write_bytes(raw)
            self.assertNotIn(b"private-", raw)
        return reproduce.Experiment(bundle, receipt, lock, report)

    def test_correct_diagnostics_reproduce_despite_run_bound_digests(self):
        left, right = self.capture("one"), self.capture("two")
        outcome = reproduce.compare(left, right, self.fixture.scope, self.fixture.rules)
        self.assertIs(outcome["report_reproducible"], True)
        for flag in ("benchmark_ready", "product_ready", "release"):
            self.assertIs(outcome[flag], False)
        for experiment in ("first", "second"):
            self.assertEqual(outcome[experiment]["counts"], dict(N=2, P=0, D=1, unresolved=1))
            self.assertEqual(outcome[experiment]["execution"]["blocked"], 8)
            self.assertEqual(outcome[experiment]["execution"]["expected"], 48)
        self.assertNotEqual(ledger.read_file(left.report, "differences.csv"),
                            ledger.read_file(right.report, "differences.csv"))
        rows = audit(left)
        self.assertEqual(rows, audit(right))
        self.assertEqual(rows.total(), 18)

    def test_consistent_exporter_defects_do_not_pass_semantic_review(self):
        original = report_details.Capture.rows

        def faulty(capture, verified, report):
            rows = original(capture, verified, report)
            if mutation == "drop":
                return rows[1:]
            if mutation == "duplicate":
                return rows + rows[:1]
            if mutation == "swap":
                rows[0][13], rows[0][14] = rows[0][14], rows[0][13]
            if mutation == "cross_attempt":
                rows[0][13] = rows[1][13]
            if mutation == "role":
                rows[0][3] = "guest"
            if mutation == "selector":
                rows[0][-1] = rows[-1][-1]
            return rows

        for mutation in ("drop", "duplicate", "swap", "cross_attempt", "role", "selector"):
            with self.subTest(mutation=mutation), patch.object(report_details.Capture, "rows", faulty):
                pair = [self.capture(name + mutation) for name in ("left", "right")]
                for spec in pair:
                    # The same faulty exporter can reproduce each file byte-for-byte.
                    publication.check(spec.report, publication.rebuild(
                        spec.bundle, spec.receipt, self.fixture.scope, self.fixture.rules, spec.lock))
                    with self.assertRaisesRegex(ValueError, "CSV disagrees"):
                        audit(spec)
                with self.assertRaisesRegex(reproduce.Rejected, r"^first\.diagnostics$"):
                    reproduce.compare(*pair, self.fixture.scope, self.fixture.rules)

    def test_dashboard_can_omit_a_row_despite_correct_csv(self):
        page = report_details.page
        with patch.object(report_details, "page", lambda rows: page(rows[1:])):
            spec = self.capture("without-first-entry")
            other = self.capture("also-incomplete")
            with self.assertRaisesRegex(reproduce.Rejected, r"^first\.diagnostics$"):
                reproduce.compare(spec, other, self.fixture.scope, self.fixture.rules)
        with self.assertRaisesRegex(ValueError, "dashboard disagrees"):
            audit(spec)

    def test_summary_cannot_change_role_while_preserving_the_detail_fields(self):
        page = report_details.page
        with patch.object(report_details, "page", lambda rows: page(rows).replace(b"owner", b"guest", 1)):
            pair = [self.capture(name) for name in ("one", "two")]
            with self.assertRaisesRegex(reproduce.Rejected, r"^first\.diagnostics$"):
                reproduce.compare(*pair, self.fixture.scope, self.fixture.rules)

    def test_cli_rejects_repeated_selector_mismatch_without_disclosing_inputs(self):
        f = self.fixture
        (f.home / "rules").write_bytes(ledger.encode(f.rules))
        original = report_details.Capture.rows

        def faulty(capture, verified, report):
            rows = original(capture, verified, report)
            if verified[0]["run_id"] == "two":
                rows[-1][-1] = alias("private-wrong-selector")
            return rows

        with patch.object(report_details.Capture, "rows", faulty):
            data = f.cli(self.capture("one"), self.capture("two"), 2)
            self.assertEqual(data["rejection"], "second.diagnostics")


if __name__ == "__main__":
    unittest.main()
