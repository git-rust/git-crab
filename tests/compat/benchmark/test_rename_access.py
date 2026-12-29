"""Exercise R00 inherited Git roles before and after the transfer."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import pipelines_local
import rename
import rename_access as access
import rename_data as data
import rename_local


TIP = "1"*40
MAIN = b"refs/heads/main"


def pair(ok):
    reply = dict(status=200 if ok else 404, location=None,
                 type="application/x-git-upload-pack-advertisement" if ok else "text/plain",
                 raw=TIP.encode() + b" " + MAIN if ok else b"missing")
    result = SimpleNamespace(returncode=0 if ok else 128,
                             stdout=TIP.encode() + b"\t" + MAIN + b"\n" if ok else b"",
                             stderr=b"" if ok else b"fatal: repository not found")
    return reply, result


def schedule(fault=False):
    j = rename.Journey(Mock(), {})
    j.head = TIP

    def read(client, path, role):
        return pair(role == ("reporter" if j.prefix == "before" else "maintainer"))

    with patch.object(access, "read", side_effect=read):
        for j.prefix in ("before", "moved", "initial.verify", "restart.verify"):
            access.observe(j, fault)
    return j.rows


class RoleReads(unittest.TestCase):
    def test_nine_allowed_and_eighteen_denied_over_nine_distinct_handoffs(self):
        rows = schedule()
        access.check(rows, False)
        self.assertEqual(len(rows), 27)
        self.assertEqual(sum(r["status"] == 200 for r in rows), 9)
        self.assertEqual([r["status"] for r in rows if r["role"] == "reporter"], [200]+[404]*8)
        self.assertEqual([r["status"] for r in rows if r["role"] == "outsider"], [404]*9)
        self.assertEqual([r["repository"] for r in rows if r["role"] == "maintainer"],
                         [data.OLD, data.OLD, data.MOVED, *data.PATHS, *data.PATHS])
        self.assertFalse(any(r["differences"] for r in rows))
        self.assertEqual(pipelines_local.drift(rows), [])

    def test_wrong_actor_isolated_at_first_alias_after_restart(self):
        rows = schedule(True)
        access.check(rows, True)
        self.assertEqual(pipelines_local.drift(rows), ["git_access.0.reporter"])
        changed, = [r for r in rows if r["differences"]]
        self.assertEqual(changed["actual_role"], "maintainer")
        self.assertEqual(changed["selector"], "restart.verify.git_access.0.reporter")
        with self.assertRaises(ValueError):
            access.check(rows, False)

    def test_complete_schedule_required_even_when_both_processes_omit_same_alias(self):
        rows = schedule()
        for changes in (rows[::-1], rows[1:], rows+[rows[-1]], [r for r in rows if r["repository"] != data.OLD]):
            with self.assertRaises(ValueError):
                access.check(changes, False)

    def test_control_cannot_hide_other_differences_or_missing_reads(self):
        rows = schedule(True)
        for key, value in (("repository", data.FINAL), ("role", "owner"), ("domain", "W02"), ("git_exit", 128),
                           ("status", 404), ("route", "GET /projects/:id"), ("differences", ["identity"])):
            changed = deepcopy(rows)
            changed[0][key] = value
            with self.subTest(field=key), self.assertRaises(ValueError):
                access.check(changed, True)

    def first(self, ok, http, git):
        j = rename.Journey(Mock(), {})
        j.head, j.prefix = TIP, "before"
        reply, result = pair(ok)
        reply.update(http)
        vars(result).update(git)
        with patch.object(access, "read", return_value=(reply, result)):
            access.observe(j)
        return j.rows[0 if ok else 1]["differences"]

    def test_git_and_http_must_both_match_the_exact_tip(self):
        self.assertEqual(self.first(True, {}, dict(stdout=b"")), ["ls_remote"])
        self.assertEqual(self.first(True, dict(raw=b"another"), {}), ["advertisement"])
        self.assertEqual(self.first(True, dict(type="text/html"), {}), ["advertisement"])
        self.assertEqual(self.first(True, dict(location="redirect"), {}), ["direct"])

    def test_control_cannot_succeed_on_a_different_branch_or_no_git_output(self):
        j = rename.Journey(Mock(), {})
        j.head, j.prefix = TIP, "restart.verify"
        for damage in ("branch", "empty"):
            reply, result = pair(True)
            if damage == "branch":
                reply["raw"] += b"-backup"
            else:
                result.stdout = b""
            with patch.object(access, "read", return_value=(reply, result)), self.assertRaises(ValueError):
                access.observe(j, True)
            j.rows.clear()

    def test_transport_error_or_exposed_refs_do_not_prove_denial(self):
        for change in (dict(returncode=0), dict(stderr=b"timeout"), dict(stdout=MAIN), dict(stderr=b"error: 500")):
            self.assertEqual(self.first(False, {}, change), ["denied"])
        self.assertEqual(self.first(False, dict(raw=MAIN), {}), ["no_refs"])
        self.assertEqual(self.first(False, dict(raw=TIP.encode()), {}), ["no_refs"])
        self.assertEqual(self.first(False, dict(status=401), {}), ["status"])

    def test_unselected_mode_does_not_contact_git(self):
        j = Mock()
        with patch.object(access, "read") as read:
            rename_local.verify_stage(j, {"git_access": False}, "before", 0)
        read.assert_not_called()
        j.verify.assert_called_once_with("before", 0)

    def test_expected_role_header_confined_to_fresh_git_process(self):
        with TemporaryDirectory() as tmp:
            client = Mock(base="http://127.0.0.1:12100", root=Path(tmp), tokens={"reporter": "private-marker"})
            with (patch.object(access.rest_client, "endpoint", return_value=12100),
                  patch.object(access.local.git_ops, "_git") as git):
                access.read(client, data.OLD, "reporter")
            cwd, env, *args = git.call_args.args
            self.assertFalse(cwd.exists())
            self.assertEqual(env["GIT_CONFIG_VALUE_0"], access.local.git_ops._auth("reporter", "private-marker")["GIT_CONFIG_VALUE_0"])
            self.assertEqual(args, ["ls-remote", "--exit-code", "--refs", client.base + "/" + data.OLD + ".git",
                                    "refs/heads/main"])
            client.request.assert_called_once_with("GET", "/"+data.OLD+".git/info/refs?service=git-upload-pack",
                                                   actor="reporter", git=True)

    def test_wrong_process_path_and_role_stop_before_git(self):
        client = Mock(base="http://127.0.0.1:12100")
        with (patch.object(access.rest_client, "endpoint", return_value=13100),
              patch.object(access.local.git_ops, "_git") as git):
            for path, role in ((data.OLD, "owner"), (data.FORK, "reporter"), (data.FINAL, "maintainer")):
                with self.assertRaises(ValueError):
                    access.read(client, path, role)
            client.request.assert_not_called()
            git.assert_not_called()


if __name__ == "__main__":
    unittest.main()
