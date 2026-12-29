"""W03 offline controls on a synthetic repository. No server or network."""

from pathlib import Path
import subprocess
import tempfile
import unittest

import clients_git as t05
import ledger
import protected_refs as policy

git = t05.git_ops


class Protected(unittest.TestCase):
    def setUp(self):
        self.ids = {"main": "1" * 40, "topic": "2" * 40}

    def test_isolated_schedule_pins_each_mutation_and_restart(self):
        keys = [name for batch in policy.BATCHES for name in batch]
        self.assertEqual(keys, list(policy.CASES))
        self.assertEqual(
            [batch[0] for batch in policy.BATCHES], ["seed", "restart", "restart_revoked"]
        )
        self.assertEqual(
            [entry["case_id"] for entry in policy.profile() if entry["steps"][0]["kind"] == "read"],
            ["w03.restart"],
        )
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(
            len(list(ledger.plan_steps(policy.profile()))), len(keys) * 2 * len(ledger.LEGS)
        )
        self.assertEqual(policy.refs(self.ids, "fast_forward")[policy.ONE], self.ids["topic"])
        self.assertEqual(policy.refs(self.ids, "deny_force")[policy.ONE], self.ids["topic"])
        self.assertEqual(policy.refs(self.ids, "allow_force")[policy.ONE], self.ids["main"])
        for before, after in (("allow_force", "restart"), ("revoke", "restart_revoked")):
            self.assertEqual(policy.refs(self.ids, before), policy.refs(self.ids, after))
        self.assertIn(policy.NEAR, policy.refs(self.ids, "create_control"))
        self.assertNotIn(policy.NEAR, policy.refs(self.ids, "delete_control"))
        self.assertIn(policy.TWO, policy.refs(self.ids, "deny_delete"))

    def test_force_lease_targets_exact_observed_head(self):
        args = policy.push_args("deny_force", self.ids)
        self.assertIn("--force-with-lease=refs/heads/release/one:" + self.ids["topic"], args)
        self.assertEqual(args[-1], self.ids["main"] + ":refs/heads/release/one")
        self.assertEqual(policy.push_args("allow_force", self.ids), args)
        self.assertFalse(any("--force" in a for a in policy.push_args("fast_forward", self.ids)))

    def test_rejection_must_be_for_requested_ref_and_from_server(self):
        good = b"!\tmain:refs/heads/release/one\t[remote rejected] (pre-receive hook declined)\n"

        def result(code=1, out=good, err=b""):
            return subprocess.CompletedProcess([], code, out, err)

        self.assertTrue(policy.accepts("deny_force", result(), None))
        for bad in (
            result(0),
            result(-1),
            result(out=good.replace(b"one", b"two")),
            result(out=b"stale info"),
            result(out=b"", err=b"connection refused"),
        ):
            self.assertFalse(policy.accepts("deny_force", bad, None))
        self.assertFalse(policy.accepts("demote", result(err=b"error: 403"), 404))
        self.assertFalse(policy.accepts("revoke", result(err=b"not found"), 401))
        self.assertFalse(policy.accepts("revoke", result(0, err=b"not found"), 404))

    def test_success_without_relevant_change_does_not_count(self):
        noop = subprocess.CompletedProcess(
            [], 0, b"=\tmain:refs/heads/release/one\t[up to date]\n", b""
        )
        self.assertFalse(policy.accepts("allow_force", noop, None))
        self.assertFalse(policy.accepts("fast_forward", noop, None))

    def test_role_and_force_policy_are_separate(self):
        rule = dict(
            name="release/*",
            allow_force_push=False,
            push_access_levels=[dict(access_level=30)],
            merge_access_levels=[dict(access_level=40)],
        )
        self.assertTrue(policy.valid_rule(rule, False))
        for change in (
            dict(name="release/one"),
            dict(allow_force_push=0),
            dict(allow_force_push=True),
            dict(push_access_levels=[dict(access_level=40)]),
            dict(merge_access_levels=[]),
        ):
            self.assertFalse(policy.valid_rule(rule | change, False))

    def test_offline_fresh_clone_binds_head_refs_history_and_bytes(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = git._environment(root)
        source = root / "source"
        main, topic = git._fixture(source, env)
        git._local(source, env, "branch", "release/one", "main")
        git._local(source, env, "branch", "release/two", "topic")
        git._local(source, env, "switch", "main")
        clone = root / "copy"
        git._local(
            root,
            dict(env, GIT_ALLOW_PROTOCOL="file"),
            "clone",
            "--no-local",
            "--no-checkout",
            source,
            clone,
        )
        ids = dict(main=main, topic=topic)
        actual = policy.inspect_clone(clone, env, ids)
        self.assertEqual(actual, policy.refs(ids, "seed"))
        git._local(clone, env, "update-ref", "refs/remotes/origin/release/one", topic)
        self.assertNotEqual(policy.inspect_clone(clone, env, ids), actual)
        git._local(clone, env, "update-ref", "HEAD", topic)
        with self.assertRaises(t05.Difference):
            policy.inspect_clone(clone, env, ids)

    def test_counterexample_changes_only_the_copy(self):
        wanted = policy.refs(self.ids, "deny_force")
        old = wanted.copy()
        digest = ledger.digest(ledger.encode(wanted))
        self.assertEqual(policy.observe(wanted, self.ids, "deny_force", None), digest)
        self.assertNotEqual(policy.observe(wanted, self.ids, "deny_force", "moved-ref"), digest)
        self.assertEqual(wanted, old)
        self.assertEqual(policy.observe(wanted, self.ids, "fast_forward", "moved-ref"), digest)

    def evidence(self):
        rows = []
        for key, case in policy.CASES.items():
            phases = ["empty", "seed"] if key == "seed" else ["push"] if case.ref else []
            calls = [
                dict(
                    phase=name,
                    exit=int(name == "push" and case.result in ("reject", "hidden", "forbidden")),
                )
                for name in (*phases, "refs", "clone")
            ]
            ref_digest = ledger.digest(ledger.encode(policy.refs(self.ids, key)))
            api = [
                dict(step=step, method=method, status=status)
                for step, method, status in policy.requests(key)
            ]
            row = dict(
                stage=key,
                actor=case.actor,
                force=case.force_allowed,
                case_id="w03." + key,
                calls=calls,
                api=api,
                git="local_match",
                differences=[],
                expected_sha256=ref_digest,
                clone_sha256=ref_digest,
            )
            if case.result in ("forbidden", "hidden"):
                row["discovery"] = 403 if case.result == "forbidden" else 404
            rows.append(row)
        return rows

    def test_validate_receipts_before_accepting_local_matrix(self):
        self.assertEqual(policy.complete(self.evidence(), self.ids), "local_match")
        for bad in (dict(self.ids, topic=self.ids["main"]), dict(self.ids, main="not-a-commit")):
            with self.assertRaises(ValueError):
                policy.complete(self.evidence(), bad)
        for field, value in (
            ("actor", "owner"),
            ("expected_sha256", "0" * 64),
            ("clone_sha256", "0" * 64),
            ("case_id", "other"),
            ("force", True),
            ("calls", []),
            ("api", []),
        ):
            rows = self.evidence()
            rows[2][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                policy.complete(rows, self.ids)

    def test_false_denials_and_missing_restarts_are_rejected(self):
        for fault in ("no_push_error", "missing_revocation", "no_restart", "signal", "fake_404"):
            rows = self.evidence()
            if fault == "no_push_error":
                rows[2]["calls"][0]["exit"] = 0
            elif fault == "missing_revocation":
                del rows[-2]["api"][2]
            elif fault == "no_restart":
                rows.pop(7)
            elif fault == "signal":
                rows[-1]["calls"][0]["exit"] = -9
            else:
                rows[-1]["discovery"] = 401
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                policy.complete(rows, self.ids)

    def test_one_in_memory_ref_mismatch_requires_difference(self):
        rows = self.evidence()
        rows[2].update(git="difference", differences=["clone_refs"], clone_sha256="b" * 64)
        self.assertEqual(policy.complete(rows, self.ids), "difference")
        rows[2]["clone_sha256"] = rows[2]["expected_sha256"]
        with self.assertRaises(ValueError):
            policy.complete(rows, self.ids)

    def test_incomplete_flow_blocks_every_dependent_case(self):
        rows = self.evidence()[:3]
        rows[-1]["git"] = "blocked"
        self.assertEqual(
            policy.blocked_cases(rows), ["w03." + name for name in list(policy.CASES)[2:]]
        )
        self.assertEqual(policy.blocked_cases(self.evidence()), [])


if __name__ == "__main__":
    unittest.main()
