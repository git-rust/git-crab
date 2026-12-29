"""D06. Controls for the portable issue round trip and its independent witnesses."""
from copy import deepcopy
import io
import tarfile
import unittest
from unittest.mock import patch

import ledger
import migration_roundtrip as trip
import snapshot

TIME = "2024-01-02T03:04:05.123456+00:00"
ACTORS = {"alice": 1, "bob": 2}


def fixture(receiver=False):
    users = {"alice": 2, "bob": 1} if receiver else ACTORS.copy()
    rows, exported = [], []
    for iid, author, commenter in ((1, "alice", "bob"), (2, "bob", "alice")):
        origin = 3-iid
        note = iid+20 if receiver else origin
        issue = iid+10 if receiver else iid
        times = dict(created_at=TIME, updated_at=TIME)
        fields = dict(iid=iid, title=f"Topic {iid}", description=f"Details {iid}")
        rows.append(dict(fields, **times, id=issue, author=author, note=note, commenter=commenter,
                         body=f"Comment {iid}", posted=TIME, edited=TIME, source=iid, source_note=origin,
                         parent=iid, fingerprint=str(iid)*64))
        comment = dict(times, id=note, noteable_id=issue, noteable_type="Issue", project_id=42,
                       author_id=users[commenter], note=f"Comment {iid}", system=False, internal=False)
        exported.append(dict(fields, **times, id=issue, project_id=42, author_id=users[author],
                             state="opened", confidential=False, notes=[comment]))
    member = dict(id=users["bob"], user_id=users["bob"], user={"id": users["bob"], "username": "bob"},
                  access_level=30, source_id=42, source_type="Project", expires_at=None, created_at=TIME)
    return dict(users=users, issues=rows, joined=TIME, grant=2), exported, member


def sample(receiver=False):
    return trip.projection(*fixture(receiver))


def details():
    rows = []
    for kind, source, target, iid in (("issues", 1, 11, 1), ("issues", 2, 12, 2),
                                      ("issue_notes", 1, 22, None), ("issue_notes", 2, 21, None),
                                      ("project_members", 2, 1, None)):
        row = dict(object=kind, source_id=str(source), target=dict(id=str(target)),
                   action="verified", reason="matched")
        if iid:
            row["target"]["iid"] = iid
        if kind != "project_members":
            row["source_sha256"] = str(source)*64 if iid else "a"*64
        rows.append(row)
    return rows


class PortableRoundTrip(unittest.TestCase):
    def test_reissued_ids_and_original_parent_relationships(self):
        self.assertEqual(sample(), sample(True))
        self.assertEqual(len(sample()), 5)
        self.assertEqual(len(set(sample().values())), 5)

    def test_the_same_numeric_author_can_mean_a_different_person(self):
        sql, issues, member = fixture(True)
        for row, issue in zip(sql["issues"], issues, strict=True):
            row["commenter"] = row["author"]
            issue["notes"][0]["author_id"] = sql["users"][row["author"]]
        self.assertEqual([x["notes"][0]["author_id"] for x in issues],
                         [x["notes"][0]["author_id"] for x in fixture()[1]])
        observed = trip.projection(sql, issues, member)
        result = trip.relations.compare(42, sample(), observed)
        self.assertEqual(len(result["records"]), 5)
        self.assertIs(result["exact"], False)
        self.assertEqual([r["relation"] for r in result["records"] if r["disposition"] != "restored"],
                         ["issue_notes", "issue_notes"])

    def test_misplaced_notes_keep_both_source_ids_but_change_two_digests(self):
        sql, issues, member = fixture(True)
        issues[0]["notes"], issues[1]["notes"] = issues[1]["notes"], issues[0]["notes"]
        a, b = sql["issues"]
        for field in ("note", "commenter", "body", "source_note", "parent"):
            a[field], b[field] = b[field], a[field]
        for issue in issues:
            issue["notes"][0]["noteable_id"] = issue["id"]
        changed = trip.projection(sql, issues, member)
        expected = sample()
        self.assertEqual(changed.keys(), expected.keys())
        self.assertEqual({key for key in expected if changed[key] != expected[key]},
                         {("issue_notes", 1), ("issue_notes", 2)})

    def test_archive_cannot_disagree_with_native_rows(self):
        for kind, key, value in (("issue", "author_id", 1), ("issue", "created_at", TIME[:-7]+"0+00:00"),
                                 ("issue", "iid", True), ("issue", "description", None), ("note", "noteable_id", 1),
                                 ("note", "note", "other"), ("note", "internal", True), ("member", "access_level", 40),
                                 ("member", "id", 2), ("member", "source_id", 43)):
            sql, issues, member = fixture(True)
            {"issue": issues[0], "note": issues[0]["notes"][0], "member": member}[kind][key] = value
            with self.subTest(kind=kind, key=key), self.assertRaises(snapshot.CheckpointError):
                trip.projection(sql, issues, member)

    def test_receipt_identity_digest_and_target_must_be_complete(self):
        state = fixture(True)[0]
        self.assertEqual(len(trip.check_details(state, details(), set())), 4)
        for index, key, value in ((0, "source_sha256", "9"*64), (1, "target", dict(id="12", iid=True)),
                                  (2, "target", dict(id="21")), (3, "action", "changed"),
                                  (4, "target", dict(id="2"))):
            rows = details()
            rows[index][key] = value
            with self.subTest(index=index), self.assertRaises(snapshot.CheckpointError):
                trip.check_details(state, rows, set())
        for value in ("", "b"*63, "Z"*64, None):
            invalid = details()
            invalid[2]["source_sha256"] = value
            with self.assertRaises(ValueError):
                trip.check_details(state, invalid, set())
        missing = details()
        del missing[2]["source_sha256"]
        for rows in (missing, details()[:-1], details()+details()[:1], [details()[0]]+details()[:-1]):
            with self.assertRaises(snapshot.CheckpointError):
                trip.check_details(state, rows, set())

    def test_changed_rows_require_specific_strict_audit_findings(self):
        rows = details()
        for row in rows[2:4]:
            row.update(action="changed", reason="live_content_differs")
        changed = {("issue_notes", 1), ("issue_notes", 2)}
        trip.check_details(fixture(True)[0], rows, changed)
        for bad in (details(), rows[:3]+details()[3:]):
            with self.assertRaises(snapshot.CheckpointError):
                trip.check_details(fixture(True)[0], bad, changed)
        rows[2]["reason"] = "no_import_receipt"
        with self.assertRaises(snapshot.CheckpointError):
            trip.check_details(fixture(True)[0], rows, changed)

    def test_only_digests_and_dispositions_leave_the_private_lab(self):
        observed = deepcopy(sample())
        observed["issue_notes", 1] = None
        result = trip.relations.compare(42, sample(), observed)
        self.assertIs(result["exact"], False)
        for text in (b"alice", b"bob", b"Topic", b"Details", b"Comment"):
            self.assertNotIn(text, ledger.encode(result))

    def test_counterexample_is_limited_to_the_planned_damage(self):
        state = fixture(True)[0]
        before = deepcopy(state)
        for case in (None, "wrong_link", "wrong_author"):
            expected = trip.expected_state(state, case)
            self.assertEqual(state, before)
            if case == "wrong_link":
                self.assertEqual([r["source_note"] for r in expected["issues"]], [1, 2])
                self.assertEqual([r["parent"] for r in expected["issues"]], [2, 1])
                self.assertEqual([r["note"] for r in expected["issues"]], [22, 21])
            elif case == "wrong_author":
                self.assertEqual([r["commenter"] for r in expected["issues"]], ["alice", "bob"])
                self.assertEqual([r["body"] for r in expected["issues"]], ["Comment 1", "Comment 2"])
            else:
                self.assertEqual(state, expected)

    def test_manifest_projects_each_identity_namespace_independently(self):
        data = ledger.decode(trip.manifest(sample()))
        project, = data["projects"]
        self.assertEqual(project["source_project"], 42)
        for kind in ("issues", "issue_notes"):
            self.assertEqual(project["relations"][kind], dict(records=2, identities_sha256=ledger.digest(b"1\n2\n")))
        self.assertEqual(project["relations"]["project_members"],
                         dict(records=1, identities_sha256=ledger.digest(b"2\n")))

    def test_http_reads_validate_the_new_account_and_parent_ids(self):
        state = fixture(True)[0]

        def actor(name):
            return dict(id=state["users"][name], username=name)

        def get(origin, token, path):
            return dict(status=200, body=responses[path])

        responses = {trip.PROJECT: dict(id=42, path_with_namespace="alice/press", visibility="private"),
                     trip.PROJECT+"/members/1": dict(actor("bob"), access_level=30)}
        for row in state["issues"]:
            common = dict(project_id=42, created_at=TIME, updated_at=TIME)
            path = trip.PROJECT+"/issues/"+str(row["iid"])
            responses[path] = dict(common, id=row["id"], iid=row["iid"], title=row["title"], state="opened",
                                   description=row["description"], confidential=False, author=actor(row["author"]))
            responses[path+"/notes"] = [dict(common, id=row["note"], noteable_id=row["id"], noteable_iid=row["iid"],
                                             body=row["body"], system=False, internal=False,
                                             author=actor(row["commenter"]))]
        with patch.object(trip.client, "exchange", side_effect=get):
            trip.check_api(None, None, state)
            note, = responses[trip.PROJECT+"/issues/1/notes"]
            for key, value in (("author", actor("alice")), ("noteable_id", 1), ("noteable_iid", 2),
                               ("created_at", "2024-01-02T03:04:05.123Z")):
                original = note[key]
                note[key] = value
                with self.subTest(key=key), self.assertRaises(snapshot.CheckpointError):
                    trip.check_api(None, None, state)
                note[key] = original

    def test_archive_rejects_duplicate_missing_indirect_or_extra_members(self):
        def pack(entries):
            result = io.BytesIO()
            with tarfile.open(fileobj=result, mode="w:gz") as archive:
                for name, value in entries:
                    entry = tarfile.TarInfo(name)
                    if value is None:
                        entry.type = tarfile.SYMTYPE
                        entry.linkname = "elsewhere"
                        archive.addfile(entry)
                    else:
                        entry.size = len(value)
                        archive.addfile(entry, io.BytesIO(value))
            return result.getvalue()

        files = [(name, b"example") for name in sorted(trip.FILES)]
        self.assertEqual(trip.contents(pack(files)), dict(files))
        for entries in (files+files[:1], files[1:], [(files[0][0], None)]+files[1:],
                        files+[("../other", b"extra")], files+[("extra", b"extra")]):
            with self.assertRaises(snapshot.CheckpointError):
                trip.contents(pack(entries))
