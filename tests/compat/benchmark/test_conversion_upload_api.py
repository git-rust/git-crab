"""D05. Offline client projections for an imported attachment."""
import unittest
from unittest.mock import patch

import conversion_keys
import conversion_readers as readers
import conversion_upload as upload
import conversion_upload_api as api
import ledger

NAMES = {role: "tenant"+role for role in ("owner", "developer", "reporter", "outsider")}
IDS = {role: i for i, role in enumerate(NAMES, 12)}
MAP = "".join(f"{i}\t{name}\n" for i, name in enumerate(NAMES.values(), 1)).encode()
ITEM = upload.Upload("fixture", NAMES["owner"],
                     dict(id=19, project_id=22, filename=upload.NAME, secret="a"*32,
                          created_at="2026-01-03T02:05:08.123456Z", uploaded_by=1), upload.DATA)
TOKENS = {role: "example-"+role for role in NAMES}


class Readback(unittest.TestCase):
    def setUp(self):
        self.listing = dict(id=19, filename=upload.NAME, size=17, created_at=ITEM.metadata["created_at"],
                            uploaded_by=dict(id=12, username=NAMES["owner"], name=NAMES["owner"], public_email=None))
        self.actors = {role: dict(id=uid, username=NAMES[role]) for role, uid in IDS.items()}
        self.calls = []
        self.alter = {}
        self.deleted = False

    def request(self, _app, token, method, path, file):
        self.assertIsNone(file)
        actor = token.removeprefix("example-") if token else "anonymous"
        self.assertTrue(path.startswith("/api/v4/projects/22/uploads"))
        suffix = path.removeprefix("/api/v4/projects/22/uploads")
        self.assertIn(suffix, ("", "/19", "/25", "/"+("a"*32)+"/attachment.txt"))
        key = (actor, method, suffix)
        self.calls.append(key)
        if key in self.alter:
            return self.alter[key]
        if actor in ("outsider", "anonymous"):
            code = 401 if actor == "anonymous" and method == "DELETE" else 404
            return code, "application/json", b"{}"
        if actor != "owner" and (suffix.count("/") != 2 or method == "DELETE"):
            return 403, "application/json", b"{}"
        if not suffix:
            return 200, "application/json", ledger.encode([] if self.deleted else [self.listing])
        if self.deleted:
            return 404, "application/json", b"{}"
        if method == "DELETE":
            self.assertEqual(suffix, "/19")
            self.deleted = True
            return 204, "", b""
        return 200, "application/octet-stream", upload.DATA

    def read(self, *, removed=False, delete=False):
        def user(_app, token, path):
            self.assertEqual(path, "/user")
            return self.actors[token.removeprefix("example-")]

        with (patch.object(readers.rest_local, "api", side_effect=user),
              patch.object(api.rest_uploads, "exchange", side_effect=self.request)):
            api.check(None, TOKENS, NAMES, IDS, ITEM, 25, removed=removed, delete=delete)

    def test_owner_removes_by_source_id_and_every_alias_disappears(self):
        self.read()
        self.assertFalse(self.deleted)
        self.assertEqual(len(set(self.calls)), 20)
        self.calls.clear()
        self.read(delete=True)
        self.assertTrue(self.deleted)
        self.assertEqual(self.calls[-1], ("owner", "DELETE", "/19"))
        self.assertEqual(sum(m == "DELETE" for _, m, _ in self.calls), 5)
        self.read(removed=True)

    def test_failed_delete_does_not_count_as_removal(self):
        self.alter["owner", "DELETE", "/19"] = (404, "application/json", b"{}")
        with self.assertRaises(ValueError):
            self.read(delete=True)
        self.assertFalse(self.deleted)

    def test_correct_upload_id_but_wrong_author_or_timestamp(self):
        for field, value in (("id", 1), ("username", NAMES["reporter"])):
            with self.subTest(field=field), patch.dict(self.listing["uploaded_by"], {field: value}), self.assertRaises(ValueError):
                self.read()
        for field, value in (("created_at", "2026-01-03T02:05:08Z"), ("size", 17.0), ("id", 25)):
            with self.subTest(field=field), patch.dict(self.listing, {field: value}), self.assertRaises(ValueError):
                self.read()

    def test_same_size_substitution_on_only_one_download(self):
        for actor, suffix in (("owner", "/19"), ("owner", "/25"), ("reporter", "/"+("a"*32)+"/attachment.txt")):
            self.alter = {(actor, "GET", suffix): (200, "application/octet-stream", b"B"+upload.DATA[1:])}
            with self.subTest(actor=actor, suffix=suffix), self.assertRaises(ValueError):
                self.read()

    def test_identity_change_precedes_any_attachment_mutation(self):
        self.actors["developer"]["id"] = IDS["reporter"]
        with self.assertRaises(ValueError):
            self.read(delete=True)
        self.assertFalse(self.calls)

    def test_removed_source_id_cannot_hide_a_remaining_native_id(self):
        self.deleted = True
        self.alter["owner", "GET", "/25"] = (200, "application/octet-stream", upload.DATA)
        with self.assertRaises(ValueError):
            self.read(removed=True)

    def test_denial_must_match_the_role_even_when_bytes_are_unchanged(self):
        self.alter["developer", "GET", "/19"] = (404, "application/json", b"{}")
        with self.assertRaises(ValueError):
            self.read()

    def test_role_map_checks_source_and_mapped_user_ids_separately(self):
        users = [[ITEM.run, i, name, IDS[role]] for i, (role, name) in enumerate(NAMES.items(), 1)]
        self.assertEqual(readers.identities(ITEM.run, ITEM.owner, ITEM.metadata["uploaded_by"], MAP, users), (NAMES, IDS))
        for index, wrong in enumerate(("another", 2, NAMES["outsider"], IDS["reporter"])):
            changed = list(users[0])
            changed[index] = wrong
            with self.subTest(index=index), self.assertRaises(ValueError):
                readers.identities(ITEM.run, ITEM.owner, ITEM.metadata["uploaded_by"], MAP, [changed, *users[1:]])

    def test_api_option_requires_the_checkpoint_upload(self):
        with self.assertRaisesRegex(ValueError, "requires project upload"):
            conversion_keys.exercise(None, None, None, None, None, None, None, upload_api=True)
