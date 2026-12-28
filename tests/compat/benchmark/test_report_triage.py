"""Independent controls for R01 failure ownership and cascade review."""

from contextlib import redirect_stdout
import csv
import io
from pathlib import Path
import tempfile
import unittest

import ledger
import report_triage as triage
import test_publication_export as samples


class Triage(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.review = self.home / "annotations.json"
        self.out = self.home / "public"
        self.prepare("mixed")

    def prepare(self, mode, previous=False):
        root = self.home / (mode + ("-previous" if previous else ""))
        _, self.args = samples.fixture(root, mode, previous=previous)
        self.flags = [v for k, item in self.args.items() for v in ("--" + k, str(item))]

    def cli(self, mode, *extra):
        buf = io.StringIO()
        with redirect_stdout(buf):
            status = triage.main([mode, *self.flags, "--out", str(self.review if mode == "template" else self.out),
                                  *extra])
        for marker in samples.MARKERS:
            self.assertNotIn(marker, buf.getvalue())
        return status

    def template(self):
        self.assertEqual(self.cli("template"), 0)
        return ledger.decode(self.review.read_bytes())

    def pin(self, review):
        raw = ledger.encode(review)
        self.review.write_bytes(raw)
        return ["--review", str(self.review), "--review-receipt", ledger.digest(raw)]

    def test_passing_report_does_not_invent_diagnostics(self):
        self.prepare("pass")
        flags = self.pin(self.template())
        self.assertEqual(self.cli("write", *flags), 0)
        self.assertEqual(self.cli("verify", *flags), 0)
        self.assertEqual(ledger.decode((self.out / "triage.json").read_bytes())["rows"], [])

    def test_unclassified_attempts_stay_visible(self):
        flags = self.pin(self.template())
        self.assertEqual(self.cli("write", *flags), 1)
        self.assertEqual(self.cli("verify", *flags), 1)
        data = ledger.decode((self.out / "triage.json").read_bytes())
        self.assertEqual(data["unclassified"], 3)
        self.assertEqual(len(data["groups"]), 3)
        self.assertFalse(data["release"])
        self.assertCountEqual([row["result"] for row in data["rows"]], ["difference", "invalid_oracle", "blocked"])

    def test_cascades_retain_every_attempt_and_its_artifacts(self):
        review = self.template()
        first, second, third = review["rows"]
        first.update(cause="contract", component="product", issue=123, error_class="ActiveRecord::RecordNotFound")
        second.update(cause="fixture", component="harness", error_class="23503", issue=456)
        third.update(parent=second["id"])
        flags = self.pin(review)
        self.assertEqual(self.cli("write", *flags), 1)
        data = ledger.decode((self.out / "triage.json").read_bytes())
        self.assertEqual([len(g["members"]) for g in data["groups"]], [1, 2])
        self.assertEqual(data["unclassified"], 0)
        with (self.out / "triage.csv").open() as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), 3)
        self.assertEqual(len({r["selector"] for r in rows}), 3)
        self.assertEqual(rows[1]["group"], rows[2]["group"])
        self.assertEqual(rows[0]["issue"], "123")
        self.assertEqual(rows[2]["issue"], "456")
        self.assertNotEqual(rows[1]["reference"], rows[2]["reference"])
        for path in self.out.iterdir():
            for value in samples.MARKERS:
                self.assertNotIn(value, path.read_text())

    def test_changed_evidence_with_same_profile_cannot_inherit_review(self):
        flags = self.pin(self.template())
        self.prepare("mixed", previous=True)
        self.assertEqual(self.cli("write", *flags), 2)
        self.assertFalse(self.out.exists())

    def test_bad_review_digest(self):
        flags = self.pin(self.template())
        self.review.write_bytes(self.review.read_bytes() + b"\n")
        self.assertEqual(self.cli("write", *flags), 2)

    def test_no_free_text_or_unreviewed_cause(self):
        review = self.template()
        for patch in (dict(component="product"), dict(component="client", cause="network", issue=True),
                      dict(cause="unexpected"), dict(error_class="private message"),
                      dict(url="https://example.invalid"), dict(issue=0), dict(component="=x")):
            with self.subTest(patch=patch):
                original = review["rows"][0]
                review["rows"][0] = original | patch
                self.assertEqual(self.cli("write", *self.pin(review)), 2)
                self.assertFalse(self.out.exists())
                review["rows"][0] = original

    def test_incomplete_or_duplicated_set(self):
        review = self.template()
        for entries in (review["rows"][1:], review["rows"][:-1] + [review["rows"][0]]):
            self.assertEqual(self.cli("write", *self.pin(dict(review, rows=entries))), 2)

    def test_no_cycles_chains_or_unreviewed_parents(self):
        review = self.template()
        first, second, third = review["rows"]
        first.update(parent=second["id"])
        self.assertEqual(self.cli("write", *self.pin(review)), 2)
        second.update(parent=first["id"])
        self.assertEqual(self.cli("write", *self.pin(review)), 2)
        second.update(parent=third["id"])
        third.update(component="environment", cause="network")
        self.assertEqual(self.cli("write", *self.pin(review)), 2)

    def test_changed_output_or_ledger_is_rejected(self):
        flags = self.pin(self.template())
        self.assertEqual(self.cli("write", *flags), 1)
        target = self.out / "triage.csv"
        raw = target.read_bytes()
        target.write_bytes(raw[:-10])
        self.assertEqual(self.cli("verify", *flags), 2)
        target.write_bytes(raw)
        event = self.args["ledger"] / "events.json"
        event.write_bytes(event.read_bytes() + b"\n")
        self.assertEqual(self.cli("verify", *flags), 2)


if __name__ == "__main__":
    unittest.main()
