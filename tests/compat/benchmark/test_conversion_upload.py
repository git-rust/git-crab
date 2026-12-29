"""D05. Project-upload controls across SQL COPY, the CE archive and native readback."""
from copy import deepcopy
from datetime import datetime
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import conversion_keys as keys
import conversion_upload as uploads
import ledger
import test_conversion_copies as inputs


DATA = b"attachment bytes\n"
SECRET = "a"*32
NAME = "attachment.txt"
PREFIX = "gitlab-rails/uploads/" + inputs.repository(11).decode().split()[1]
MEMBER = f"{PREFIX}/{SECRET}/{NAME}"


def record():
    return dict(id=20, size=len(DATA), model_id=11, uploaded_by_user_id=1, organization_id=r"\N",
                namespace_id=r"\N", project_id=11, created_at="2026-01-03 02:05:08.123456", store=1, version=1,
                path=f"{SECRET}/{NAME}", checksum=ledger.digest(DATA), model_type="Project", uploader="FileUploader",
                mount_point=r"\N", secret=SECRET)


def dump(*rows):
    return ("COPY public.project_uploads (" + ", ".join(record()) + ") FROM stdin;\n" +
            "".join("\t".join(str(row[key]) for key in record()) + "\n" for row in rows) + "\\.\n").encode()


def fixture(folder, sql=None):
    pins, raw = inputs.fixture(folder)
    state = raw["rounds"]["A"]["state"]["ce"]
    state["supplemental"]["uploads"] = dict(passed=True, statuses=[201, 200])
    tar = inputs.storage_archive("./ce.tar", (inputs.MEMBERS["./ce.tar"], inputs.PAYLOAD), (MEMBER, DATA))
    (folder/"ce.tar").write_bytes(tar)
    index = raw["exchange"]["checkpoint"]["sha256"]
    index["./ce.tar"] = ledger.digest(tar)
    (folder/"SHA256SUMS").write_text(inputs.sums(index))
    if sql is None:
        sql = dump(record())
    (folder/"direct/ce.sql").write_bytes(sql)
    hashes = {"ce.sql": ledger.digest(sql), "forge.sql": ledger.digest((folder/"direct/forge.sql").read_bytes())}
    raw["exchange"]["ce_to_forge"]["direct"]["source_sha256"] = hashes["ce.sql"]
    (folder/"direct/SHA256SUMS").write_text(inputs.sums(hashes))
    return pins, raw


class Attachment(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.source = self.home/"fixture"
        self.source.mkdir()
        self.pins, self.raw = fixture(self.source)
        self.plan = keys.expected(self.source/"ce", self.raw)
        self.mapping = "".join(f"{uid}\t{user}\n" for _, uid, user in self.plan["accounts"]).encode()
        self.item = uploads.plan(self.source, self.raw, self.plan)

    def test_round_a_owner_metadata_and_unchanged_payload(self):
        raw = ledger.encode(self.raw)
        result = keys.copies.verify(self.source, (raw, ledger.digest(raw)), **self.pins)
        self.assertIs(result["inputs_match"], True)
        self.assertEqual(self.item.data, DATA)
        self.assertEqual(self.item.owner, "e8001122334455owner")
        self.assertEqual(self.item.metadata, dict(id=20, project_id=11, uploaded_by=1,
                         secret=SECRET, filename=NAME, sha256=ledger.digest(DATA),
                         created_at="2026-01-03T02:05:08.123456Z"))

    def test_rehashed_dump_cannot_hide_a_different_model_size_or_path(self):
        sql = dump(record() | dict(model_id=7, size=1, path=f"{SECRET}/{NAME}/extra"))
        (self.source/"direct/ce.sql").write_bytes(sql)
        hashes = {"ce.sql": ledger.digest(sql),
                  "forge.sql": ledger.digest((self.source/"direct/forge.sql").read_bytes())}
        self.raw["exchange"]["ce_to_forge"]["direct"]["source_sha256"] = hashes["ce.sql"]
        (self.source/"direct/SHA256SUMS").write_text(inputs.sums(hashes))
        raw = ledger.encode(self.raw)
        with (patch.object(keys.lab_driver, "sqlx_digest", return_value="1"*64),
              patch.object(keys.lab, "cluster") as cluster, self.assertRaisesRegex(ValueError, "different upload")):
            keys.exercise(self.source, self.home/"candidate", (raw, ledger.digest(raw)), **self.pins,
                          project_grants=True, project_upload=True)
        cluster.assert_not_called()

    def test_attachment_requires_its_project_and_grants(self):
        with self.assertRaisesRegex(ValueError, "requires project grants"):
            keys.exercise(self.source, None, None, **self.pins, project_upload=True)

    def test_source_owner_belongs_to_the_run(self):
        for run, uid in (("elsewhere", 1), (self.raw["run_id"], 2)):
            with self.subTest(run=run, uid=uid), self.assertRaises(ValueError):
                uploads.plan(self.source, self.raw, dict(accounts=[[run, uid, self.item.owner]]))

    def test_wrong_project_owner_and_path_or_storage(self):
        for key, value in (("id", "00"), ("id", 2**63-1), ("project_id", 9), ("model_id", 7),
                           ("uploaded_by_user_id", 2), ("model_type", "Issue"), ("size", 1), ("store", 2),
                           ("secret", "b"*32), ("secret", "../outside"), ("checksum", "c"*64),
                           ("uploader", "Other"), ("path", f"{SECRET}/{NAME}/other"),
                           ("path", f"{SECRET}/./{NAME}"), ("created_at", "2026-01-03 01:01:01+00")):
            sql = dump(record() | {key: value})
            with self.subTest(field=key), self.assertRaises(ValueError):
                uploads.metadata(io.BytesIO(sql), ledger.digest(sql), {5, 7, 11, 12}, 11, 1)

    def test_dump_requires_exactly_one_fixture_row_and_the_right_partition(self):
        sql = dump(record())
        for data in (sql[:-3], sql+sql, dump(), dump(record(), record() | dict(id=21)),
                     dump(record(), record() | dict(project_id=7, model_id=7)),
                     sql.replace(b"public.project_uploads", b"public.uploads")):
            with self.assertRaises(ValueError):
                uploads.metadata(io.BytesIO(data), ledger.digest(data), {5, 7, 11, 12}, 11, 1)

    def test_readback_cannot_use_another_round_or_a_failed_upload(self):
        for entry in (dict(passed=False, statuses=[201, 200]), dict(passed=1, statuses=[201, 200]),
                      dict(passed=True, statuses=[201, 404]), dict(passed=True, statuses=[200])):
            self.raw["rounds"]["A"]["state"]["ce"]["supplemental"]["uploads"] = entry
            with self.assertRaises(ValueError):
                uploads.plan(self.source, self.raw, self.plan)

    def test_changed_tar_or_dump_after_pinning_is_rejected(self):
        for path in (self.source/"ce.tar", self.source/"direct/ce.sql"):
            original = path.read_bytes()
            path.write_bytes(original+b"\n")
            with self.assertRaises(ValueError):
                uploads.plan(self.source, self.raw, self.plan)
            path.write_bytes(original)

    def test_archive_has_one_regular_file_with_the_correct_bytes(self):
        first = (MEMBER, DATA)
        for entries in ((), (first, first), ((MEMBER, b"X"+DATA[1:]),), ((MEMBER, "elsewhere"),),
                        ((PREFIX, "elsewhere"), first), (first, (MEMBER+".2", DATA)),
                        ((MEMBER.replace(SECRET, "b"*32), DATA),), ((MEMBER.replace(NAME, "../"+NAME), DATA),)):
            with self.assertRaises(ValueError):
                uploads.payload(io.BytesIO(inputs.archive(*entries)), self.item.metadata)

    def test_creation_time_preserves_postgresql_precision(self):
        for source, suffix in (("", ""), (".12", ".120"), (".00001", ".000010")):
            row = record() | dict(created_at="2026-03-01 02:03:04"+source)
            data = dump(row)
            result = uploads.metadata(io.BytesIO(data), ledger.digest(data), {11}, 11, 1)
            self.assertEqual(result["created_at"], "2026-03-01T02:03:04"+suffix+"Z")
            self.assertEqual(datetime.fromisoformat(result["created_at"]).replace(tzinfo=None),
                             datetime.fromisoformat(row["created_at"]))

    def test_every_native_identity_and_byte_witness_is_checked(self):
        expected = uploads.expected(self.item)
        for key, values in expected.items():
            for index in range(len(values)):
                result = deepcopy(expected)
                result[key][index] = None
                with self.subTest(key=key, index=index), self.assertRaises(ValueError):
                    uploads.reconcile(result | dict(target=21), expected, 21)

    def test_target_id_reserved_stable_and_then_removed(self):
        row = uploads.expected(self.item)
        deleted = uploads.expected(self.item, removed=True)
        self.assertEqual(uploads.reconcile(row | dict(target=21), row), 21)
        for target in (20, 21.0, 0, None, True, 22):
            with self.assertRaises(ValueError):
                uploads.reconcile(row | dict(target=target), row, 21)
        with self.assertRaises(ValueError):
            uploads.reconcile(deleted | dict(target=21), deleted)
        with self.assertRaises(ValueError):
            uploads.reconcile(row | dict(target=None), deleted)

    def replay(self, rejection):
        (self.home/"mapped-users.tsv").write_bytes(self.mapping)
        regular = uploads.expected(self.item) | dict(target=21)
        changed = uploads.expected(self.item, altered=True) | dict(target=21)
        removed = uploads.expected(self.item, removed=True) | dict(target=None)
        observations = [regular, regular, changed, changed, regular, removed, removed]
        results = [ledger.encode(dict(imported=i, matched=m, locally_deleted=d))
                   for i, m, d in ((1, 0, 0), (0, 1, 0), (0, 0, 1))]
        results.insert(2, rejection)

        def read(env, query):
            return ledger.encode(observations.pop(0)) if query == uploads.READBACK else b"1"

        with (patch.object(uploads.lab.local, "verify_database"),
              patch.object(uploads.lab.local, "pg", side_effect=read),
              patch.object(uploads.snapshot, "invoke", side_effect=results) as run):
            summary = uploads.exercise(self.home, {}, self.home/"candidate", self.item, self.mapping)
        self.assertEqual(len(observations), 0)
        self.assertEqual(run.call_count, 4)
        self.assertNotIn(SECRET, str(run.call_args_list))
        return summary

    def test_corruption_control_and_local_removal_without_private_data(self):
        result = self.replay(SimpleNamespace(returncode=1, stderr=b"stored upload bytes differ from the export"))
        self.assertIs(result["corruption_refused"], True)
        self.assertIs(result["removal_preserved"], True)
        for private in (SECRET, self.item.owner, DATA.decode().strip(), ledger.digest(DATA)):
            self.assertNotIn(private, str(result))

    def test_unrelated_failure_cannot_stand_in_for_corrupt_content(self):
        with self.assertRaises(ValueError):
            self.replay(SimpleNamespace(returncode=1, stderr=b"database unavailable"))
