"""Cross-check SQL, API and tar evidence before publishing a D05 clone."""

from pathlib import Path
import tempfile
import unittest

import conversion_copies as copies
import ledger
import test_conversion_copies as inputs


class PipelineCopies(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.source = self.home/"source"
        self.source.mkdir()
        self.pins, self.raw = inputs.fixture(self.source)
        self.state = self.raw["rounds"]["A"]["state"]["ce"]
        _, self.rows, self.traces, self.files = inputs.ci_history()

    def verify(self, *, clone=False, records=None, checksums=None, extra=()):
        if records is None:
            records = b"".join(map(ledger.encode, self.rows))
        if checksums is None:
            checksums = inputs.sums({f"{job}.log": sha for job, sha in self.traces.items()}).encode()
        files = self.raw["exchange"]["checkpoint"]["sha256"]
        tar = inputs.archive((inputs.MEMBERS["./ce.tar"], inputs.PAYLOAD), *self.files.items(), *extra)
        for name, data in (("ce/pipelines", records), ("ce/traces.sha256", checksums), ("./ce.tar", tar)):
            (self.source/name).write_bytes(data)
            files[name] = ledger.digest(data)
        (self.source/"SHA256SUMS").write_text(inputs.sums(files))
        raw = ledger.encode(self.raw)
        pin = (raw, ledger.digest(raw))
        if clone:
            return copies.clone(self.source, self.home/"clone", pin, **self.pins)
        return copies.verify(self.source, pin, **self.pins)

    def test_archived_and_live_logs_on_verified_clone(self):
        receipt = self.verify(clone=True)
        self.assertTrue(receipt["clone_verified"])
        self.assertEqual((receipt["ci_pipelines"], receipt["ci_jobs"], receipt["ci_live_traces"]), (22, 44, 22))
        self.assertFalse(receipt["conversion_verified"] or receipt["release"])
        self.assertEqual(receipt["behavioral_passes"], 0)
        self.assertNotIn(b"private-job", ledger.encode(receipt))
        self.assertNotIn(self.state["ci"]["sha"], str(receipt))

    def test_empty_exports_no_longer_publish_a_clone_even_with_fresh_checksums(self):
        with self.assertRaises(ValueError):
            self.verify(clone=True, records=b"", checksums=b"")
        self.assertFalse((self.home/"clone").exists())

    def test_pipelines_belong_to_the_observed_round(self):
        for key, edits in (
            ("ci", [dict(sha="b"*40), dict(status="running"), dict(artifact_verified=1),
                    dict(jobs=["producer"]), dict(outsider=200)]),
            ("pipelines", [dict(first=1), dict(last=2), dict(first=51.0), dict(last_artifact_sha256="b"*64)]),
        ):
            original = self.state[key]
            for changes in edits:
                self.state[key] = original | changes
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    self.verify()
            self.state[key] = original

    def test_overlapping_ids_omissions_and_bad_project(self):
        original = self.rows[1]
        for edits in (dict(id=self.rows[0]["id"]), dict(iid=self.rows[0]["iid"]), dict(project_id=11),
                      dict(project_id=5.0), dict(sha="b"*40), dict(status="pending"), dict(jobs=[]),
                      dict(user_id=True), dict(user_id=2), dict(ref="other"), dict(source=1)):
            self.rows[1] = original | edits
            with self.subTest(edits=edits), self.assertRaises(ValueError):
                self.verify()
        self.rows[1] = original
        self.rows.pop(11)
        with self.assertRaises(ValueError):
            self.verify()

    def test_job_identity_cannot_be_substituted(self):
        jobs = self.rows[0]["jobs"]
        original = jobs[0]
        for edits in (dict(id=401), dict(id=400.0), dict(type="Ci::Bridge"), dict(name="consumer"),
                      dict(stage="test"), dict(status="canceled"), dict(artifacts=[])):
            jobs[0] = original | edits
            with self.subTest(edits=edits), self.assertRaises(ValueError):
                self.verify()

    def test_every_trace_must_have_exactly_one_api_digest(self):
        checks = (self.source/"ce/traces.sha256").read_bytes()
        first, rest = checks.split(b"\n", 1)
        for altered in (rest, checks + first + b"\n", checks.rstrip(), checks.replace(b"400.log", b"0400.log"),
                        checks.replace(b"400.log", b"49999.log"), checks.replace(b"400.log", b"../400.log")):
            with self.subTest(length=len(altered)), self.assertRaises(ValueError):
                self.verify(checksums=altered)

    def test_archived_trace_cannot_disagree_with_api_or_export(self):
        artifacts = self.rows[0]["jobs"][0]["artifacts"]
        original = artifacts[2]
        for edits in (dict(id=artifacts[1]["id"]), dict(size=True), dict(store=2), dict(path="/outside"),
                      dict(sha256="b"*64), dict(filename="artifacts.zip"), dict(type=3.0)):
            artifacts[2] = original | edits
            with self.subTest(edits=edits), self.assertRaises(ValueError):
                self.verify()
        artifacts[2] = original
        self.traces[400] = "b"*64
        with self.assertRaises(ValueError):
            self.verify()

    def test_live_and_archived_bytes_are_verified_without_extraction(self):
        for suffix in ("/405.log", "/job.log", "/metadata.gz", "/artifacts.zip"):
            name = next(key for key in self.files if key.endswith(suffix))
            before = self.files.pop(name)
            with self.subTest(suffix=suffix), self.assertRaises(ValueError):
                self.verify()
            for changed in ("other", b"X" + before[1:]):
                self.files[name] = changed
                with self.subTest(suffix=suffix), self.assertRaises(ValueError):
                    self.verify()
            self.files[name] = before
            with self.assertRaises(ValueError):
                self.verify(extra=[(name, before)])
            with self.assertRaises(ValueError):
                self.verify(extra=[(name.rsplit("/", 1)[0], "other")])

    def test_consumer_trace_from_another_pipeline_cannot_survive_rehash(self):
        for index in (0, 1):
            consumer = self.rows[index]["jobs"][1]
            jid = consumer["id"]
            suffix = f"/{jid}.log" if index else "/job.log"
            name = next(key for key in self.files if key.endswith(suffix) and
                        (index or f"/{jid}/" in key))
            before = self.files[name]
            previous = self.traces[jid]
            self.files[name] = next(data for path, data in self.files.items() if path.endswith("/416.log"))
            self.traces[jid] = ledger.digest(self.files[name])
            if not index:
                consumer["artifacts"][0].update(sha256=self.traces[jid], size=len(self.files[name]))
            with self.subTest(index=index), self.assertRaises(ValueError):
                self.verify(clone=True)
            self.assertFalse((self.home/"clone").exists())
            self.files[name] = before
            self.traces[jid] = previous
            if not index:
                consumer["artifacts"][0].update(sha256=previous, size=len(before))

    def test_rehashed_producer_archive_and_index_must_describe_this_pipeline(self):
        items = self.rows[0]["jobs"][0]["artifacts"]
        for index, suffix in enumerate(("artifacts.zip", "metadata.gz")):
            name = next(key for key in self.files if key.endswith(suffix))
            before = self.files[name]
            other = next(data for key, data in self.files.items() if key != name and key.endswith(suffix))
            for changed in (other, before[:21]):
                self.files[name] = changed
                items[index].update(sha256=ledger.digest(changed), size=len(changed))
                with self.subTest(suffix=suffix), self.assertRaises(ValueError):
                    self.verify()
            items[index].update(sha256=ledger.digest(before), size=len(before))
            self.files[name] = before

    def test_split_consumer_digest_in_live_log(self):
        job = self.rows[1]["jobs"][1]["id"]
        path = next(name for name in self.files if name.endswith(f"/{job}.log"))
        self.files[path] = b"." * 65500 + self.files[path]
        self.traces[job] = ledger.digest(self.files[path])
        self.assertEqual(self.verify()["ci_jobs"], 44)

    def test_second_warmup_push_is_bound_to_its_own_receipt(self):
        proof = dict(source="push", branch="e8-proof-a", sha=self.state["ci"]["sha"],
                     iid=2, deliveries=1, passed=True)
        self.rows[1].update(source=1, ref="e8-proof-a")
        with self.assertRaises(ValueError):
            self.verify()
        extra = self.state["supplemental"]
        extra["standalone_push"] = proof
        self.assertTrue(self.verify()["inputs_match"])
        for change in (dict(iid=24), dict(deliveries=True), dict(branch="e8-proof-b"),
                       dict(source="api"), dict(sha="b"*40), dict(passed=1)):
            extra["standalone_push"] = proof | change
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.verify()
        extra["standalone_push"] = proof
        self.rows[1].update(source=5, ref="main")
        with self.assertRaises(ValueError):
            self.verify()

    def test_no_trailing_or_oversized_export_can_hide_extra_jobs(self):
        raw = (self.source/"ce/pipelines").read_bytes()
        self.assertGreater(len(raw), copies.LIMIT)
        for data in (raw.rstrip(), raw + b"{}\n", raw.rstrip() + b" " * copies.PIPELINE_LIMIT + b"\n"):
            with self.subTest(length=len(data)), self.assertRaises(ValueError):
                self.verify(records=data)
