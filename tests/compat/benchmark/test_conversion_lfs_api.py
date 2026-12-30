"""D05. Offline controls for client reads of a converted LFS project."""
from contextlib import contextmanager
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import conversion_keys
import conversion_lfs
import conversion_lfs_api as api
import conversion_readers as readers
import ledger

NAMES = {role: "fixture"+role for role in readers.ROLES}
IDS = {role: i for i, role in enumerate(readers.ROLES, 11)}
TOKENS = {role: "example-"+role for role in readers.ROLES}
BASE = "http://127.0.0.1:1234"
PATH = "/fixtureowner/fixture-registry.git"
REMOTE = BASE + PATH
CONTENT = b"x"*65536
OID = ledger.digest(CONTENT)
ITEM = conversion_lfs.Source([7, "fixture", 7, NAMES["owner"], "fixture-registry"], None, "a"*40, OID, CONTENT)


class Client(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.app = api.rest_local.Local(BASE, Mock(poll=lambda: None))
        self.project = dict(id=7, visibility="private", http_url_to_repo=REMOTE, default_branch="main", lfs_enabled=True)
        self.link = dict(href=REMOTE+"/info/lfs/objects/"+OID)
        self.obj = dict(oid=OID, size=len(CONTENT), actions=dict(download=self.link))
        self.actions = dict(transfer="basic", hash_algo="sha256", objects=[self.obj])
        self.seen = []
        self.denial = None

    def serve(self, app, token, path):
        self.assertIs(app, self.app)
        role = token.removeprefix("example-")
        if path == "/user":
            return dict(id=IDS[role], username=NAMES[role])
        self.assertEqual(path, "/projects/7")
        self.assertIn(role, api.ALLOWED)
        return self.project

    def reply(self, app, path, name, token, body, status):
        self.assertIs(app, self.app)
        role = token.removeprefix("example-") if token else "anonymous"
        self.assertEqual(name, NAMES.get(role))
        suffix = OID if body is None else "batch"
        self.assertEqual(path, PATH+"/info/lfs/objects/"+suffix)
        if body:
            self.assertEqual(ledger.decode(body), dict(operation="download", transfers=["basic"],
                                                       objects=[dict(oid=OID, size=65536)]))
        self.seen.append((role, suffix, status))
        if role == "outsider":
            return self.denial or dict(message="Not found")
        if role == "anonymous":
            return dict(message="Credentials required")
        return self.actions

    def check(self):
        with (patch.object(api.rest_local, "api", side_effect=self.serve),
              patch.object(api, "response", side_effect=self.reply), patch.object(api, "fetch") as fetch):
            result = api.check(self.home, self.app, TOKENS, NAMES, IDS, ITEM)
            self.assertEqual([c.args[3] for c in fetch.call_args_list], [NAMES[r] for r in api.ALLOWED])
            return result

    def test_cold_reads_and_independent_object_denials(self):
        self.assertEqual(self.check(), (3, 4))
        self.assertEqual(self.seen, [
            ("owner", "batch", 200), ("developer", "batch", 200), ("reporter", "batch", 200),
            ("outsider", "batch", 404), ("outsider", OID, 404),
            ("anonymous", "batch", 401), ("anonymous", OID, 401)])

    def test_batch_must_resolve_to_the_exact_project_and_object(self):
        for data, edits in ((self.actions, dict(hash_algo="sha1")), (self.obj, dict(size=65536.0)),
                            (self.obj, dict(oid="f"*64)), (self.link, dict(href=self.link["href"]+"?stale")),
                            (self.link, dict(href=self.link["href"].replace("fixtureowner", "other")))):
            with self.subTest(edits=edits), patch.dict(data, edits), self.assertRaisesRegex(ValueError, "action"):
                self.check()

    def test_wrong_project_or_reader_blocks_the_first_fetch(self):
        for edits in (dict(id=8), dict(lfs_enabled=1), dict(visibility="public"),
                      dict(default_branch="other"), dict(http_url_to_repo=REMOTE+"/other")):
            with self.subTest(edits=edits), patch.dict(self.project, edits), self.assertRaisesRegex(ValueError, "project"):
                self.check()
        with patch.dict(TOKENS, reporter=TOKENS["owner"]), self.assertRaisesRegex(ValueError, "reader"):
            self.check()
        self.assertEqual(self.seen, [])

    def test_denied_response_cannot_also_reveal_the_object(self):
        self.denial = dict(message="Not found", oid=OID)
        with self.assertRaisesRegex(ValueError, "denial"):
            self.check()

    def test_wrong_status_media_or_unbounded_response_is_not_a_denial(self):
        for status, media, body in ((403, api.MEDIA, b"{}"), (404, "text/plain", b"{}"),
                                    (404, api.MEDIA, b"{}"+b" "*32767)):
            with (self.subTest(status=status, media=media), patch.object(api.http.client, "HTTPConnection") as conn,
                  self.assertRaisesRegex(ValueError, "LFS response")):
                reply = conn.return_value.getresponse.return_value
                reply.status = status
                reply.getheader.return_value = media
                reply.read.return_value = body
                api.response(self.app, PATH, "example", "value", None, 404)

    def test_client_refuses_changed_history_warm_cache_or_changed_bytes(self):
        def execute(cwd, env, *args):
            if args[0] == "clone":
                (cwd/"client").mkdir()
                return b""
            if args[0] == "remote":
                return (REMOTE+"\n").encode()
            if args[0] == "rev-parse":
                return (("b"*40 if case == "head" else ITEM.commit)+"\n").encode()
            if args[0] == "show":
                return (f"version https://git-lfs.github.com/spec/v1\noid sha256:{OID}\nsize 65536\n").encode()
            store = cwd.parent/"store"
            payload = store/"objects"/OID[:2]/OID[2:4]/OID
            self.assertEqual(args[:2], ("-c", "lfs.storage="+str(store)))
            if args[-1] == "env":
                if case == "warm":
                    payload.parent.mkdir(parents=True)
                    payload.write_bytes(CONTENT)
                return (f"Endpoint={REMOTE}/info/lfs\nLocalMediaDir={store}/objects\nLocalReferenceDirs=\n").encode()
            self.assertEqual(args[2:], ("lfs", "fetch", "--include=payload.bin", "origin", "HEAD"))
            if case != "absent":
                payload.parent.mkdir(parents=True)
                payload.write_bytes(b"y"+CONTENT[1:] if case == "bytes" else CONTENT)
            return b""

        def read():
            api.fetch(self.home, self.app, REMOTE, NAMES["reporter"], TOKENS["reporter"], ITEM)

        with patch.object(api.git, "_local", side_effect=execute):
            case = "clean"
            read()
            for case in ("head", "warm", "bytes", "absent"):
                with self.subTest(case=case), self.assertRaises(ValueError):
                    read()

    def test_local_tokens_are_issued_once_and_the_next_start_rechecks_mapped_ids(self):
        users = [["fixture", i, NAMES[role], IDS[role]] for i, role in enumerate(readers.ROLES, 1)]
        mapping = "".join(f"{i}\t{name}\n" for _, i, name, _ in users).encode()
        changed = [row.copy() for row in users]
        changed[2][-1] += 20
        with (patch.object(readers.local, "verify_database"),
              patch.object(readers.local, "pg", side_effect=map(ledger.encode, (users, users, changed))),
              patch.object(readers.snapshot, "invoke", side_effect=[token.encode() for token in TOKENS.values()]) as issue,
              patch.object(readers.rest_local.smoke, "application") as serve):
            serve.return_value.__enter__.return_value = (BASE, self.app.child)
            start = readers.prepare(self.home, {}, "binary", mapping, run="fixture", owner=NAMES["owner"], owner_id=1)
            with start() as (_, tokens, names, ids):
                self.assertEqual((tokens, names, ids), (TOKENS, NAMES, IDS))
            with self.assertRaisesRegex(ValueError, "unstable import actors"), start():
                self.fail("started a receiver with the wrong Reporter")
            self.assertEqual(issue.call_count, 4)
            serve.assert_called_once()

    def test_each_restart_must_exercise_the_whole_matrix(self):
        @contextmanager
        def start():
            yield self.app, TOKENS, NAMES, IDS

        accounts = dict(accounts=[["fixture", 9, NAMES["owner"]]])
        for second in ((3, 4), (3, 3), (2, 4)):
            with (self.subTest(second=second), patch.object(readers, "prepare", return_value=start),
                  patch.object(api, "check", side_effect=[(3, 4), second]) as check):
                if second == (3, 4):
                    counts = api.rehearse(self.home, {}, None, ITEM, accounts, b"mapping")
                    self.assertEqual(counts, dict(starts=2, roles=5, cold_fetches=6, denied_reads=8))
                else:
                    with self.assertRaisesRegex(ValueError, "incomplete"):
                        api.rehearse(self.home, {}, None, ITEM, accounts, b"mapping")
                self.assertEqual(check.call_count, 2)

    def test_lfs_clients_require_an_imported_project(self):
        with self.assertRaisesRegex(ValueError, "requires project LFS"):
            conversion_keys.exercise(None, None, None, None, None, None, None, lfs_api=True)
