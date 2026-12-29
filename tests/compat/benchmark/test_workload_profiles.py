"""Offline preflight controls for the additional P02 profiles."""
from contextlib import redirect_stdout
from copy import deepcopy
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import graphql_reads
import ledger
import workload_profiles as p


SOURCE = "a"*40
BINARY = "b"*64
HISTORY = "history-c8-v1"
WRITES = "issue-write-v1"


def plans(name):
    pair = {}
    for i, side in enumerate(("ce", "forge")):
        row = p.template(name, side, SOURCE, BINARY)
        row["machine_sha256"] = "c"*64
        row["fixture_sha256"] = "d"*64
        row["limits"] = dict(cpu_max="400000 100000", cpus="0-3", memory_max="8589934592", shared=True)
        row["clients"] = dict.fromkeys(row["clients"], "3.12.1")
        row["start_ns"] = (i+1)*1_000_000_000_000
        pair[side] = row
    return pair


def review(name, pair):
    return p.compare(name, pair, SOURCE, BINARY)


class Profiles(unittest.TestCase):
    def test_all_seven_are_distinct_and_no_matched_plan_earns_a_pass(self):
        names = {HISTORY, WRITES, "large-history-v1", "graphql-metadata-v1",
                 "lfs-fetch-v1", "wiki-search-v1", "cold-app-v1"}
        self.assertEqual(set(p.PINS), names)
        for name in names:
            pair = plans(name)
            with self.subTest(name=name):
                result = review(name, pair)
                self.assertTrue(result["matched"])
                self.assertTrue(result["missing_adapter"])
                self.assertEqual(pair["ce"]["missing_adapter"], result["missing_adapter"])
                self.assertFalse(result["runnable"] or result["performance_approved"])
                self.assertEqual(result["executed"], 0)
                self.assertEqual(len(result["profile_sha256"]), 64)
                self.assertEqual(pair["ce"]["workload"], pair["forge"]["workload"])
                self.assertNotEqual(pair["ce"]["services"], pair["forge"]["services"])

    def test_each_client_has_ten_timed_calls_and_a_warmup(self):
        pair = plans(HISTORY)
        work = pair["ce"]["workload"]
        for stage, count in (("warmup", 1), ("timed", 10)):
            self.assertEqual([len(lane) for lane in work[stage]], [count]*8)
        pair["forge"]["workload"]["timed"][-1] = deepcopy(work["timed"][0])
        self.assertIn("forge.workload", review(HISTORY, pair)["differences"])

    def test_rebalanced_or_both_short_plans_are_incomplete(self):
        for both in (True, False):
            pair = plans(HISTORY)
            for row in pair.values():
                lanes = row["workload"]["timed"]
                item = lanes[-1].pop()
                if not both:
                    lanes[0].append(item)
            self.assertFalse(review(HISTORY, pair)["matched"])

    def test_writes_use_fresh_iids_after_warmup_and_expected_payloads(self):
        work = plans(WRITES)["ce"]["workload"]
        writes = work["warmup"][0] + work["timed"][0]
        self.assertEqual([r["iid"] for r in writes], list(range(1, 89)))
        self.assertEqual(len({r["body_sha256"] for r in writes}), 88)
        self.assertEqual(writes[-1]["body_sha256"], ledger.digest(ledger.encode({"title": "P02-0088"})))

    def test_graphql_and_lfs_payloads_are_rebuilt_from_their_sources(self):
        query = "query T03_Query_metadata { metadata { version revision enterprise plan } }"
        payload = graphql_reads.payload(dict(query=query, name="T03_Query_metadata"))
        row = plans("graphql-metadata-v1")["ce"]["workload"]["timed"][0][0]
        self.assertEqual((row["body_sha256"], row["body_bytes"]), (ledger.digest(payload), len(payload)))
        self.assertEqual(row["expected"], graphql_reads.expected("T03_Query_metadata", "metadata", "owner"))
        data = b"p02-v1\0assets/Selected Model.bin\r\n"*1200
        fetch = plans("lfs-fetch-v1")["forge"]["workload"]["timed"][0][0]
        self.assertEqual((fetch["oid"], fetch["size"]), (ledger.digest(data), len(data)))
        self.assertTrue(fetch["empty_local_store"])

    def test_no_warmup_for_process_cold_start(self):
        name = "cold-app-v1"
        pair = plans(name)
        for row in pair.values():
            self.assertEqual(row["workload"]["warmup"], [[]])
            self.assertEqual(len(row["workload"]["timed"][0]), 1)
            row["workload"]["warmup"][0].append(row["workload"]["timed"][0][0])
        self.assertFalse(review(name, pair)["matched"])

    def test_no_smaller_project_or_incomplete_wiki_expectations(self):
        for name, field in (("large-history-v1", "commits"), ("wiki-search-v1", "hits")):
            pair = plans(name)
            for row in pair.values():
                row["workload"]["fixture"][field] = 1
            self.assertFalse(review(name, pair)["matched"])

    def test_changed_source_cache_or_body_cannot_be_approved_by_both_sides(self):
        for changed in ("sources", "cache", "body_bytes"):
            pair = plans(WRITES)
            for row in pair.values():
                if changed == "sources":
                    row["sources"]["tests/compat/benchmark/planning.py"] = "0"*64
                elif changed == "cache":
                    row["workload"]["cache"] = "cold"
                else:
                    row["workload"]["timed"][0][0]["body_bytes"] += 1
            self.assertFalse(review(WRITES, pair)["matched"])

    def test_back_to_back_reservations_in_reverse_order_and_one_nanosecond_overlap(self):
        pair = plans(WRITES)
        pair["ce"]["start_ns"] = pair["forge"]["start_ns"] + 390_000_000_000
        self.assertTrue(review(WRITES, pair)["matched"])
        pair["ce"]["start_ns"] -= 1
        self.assertIn("overlap", review(WRITES, pair)["differences"])

    def test_external_pins_and_role_specific_build_and_service_requirements(self):
        for side, field, value in (("ce", "revision", SOURCE), ("forge", "revision", ledger.CE),
                                   ("forge", "artifact", "c"*64), ("ce", "mode", "debug")):
            pair = plans(WRITES)
            pair[side]["build"][field] = value
            self.assertIn(side+".build", review(WRITES, pair)["differences"])
        pair = plans(WRITES)
        pair["ce"]["services"] = pair["forge"]["services"]
        self.assertIn("ce.services", review(WRITES, pair)["differences"])

    def test_one_sided_host_or_tool_drift_even_when_values_are_plausible(self):
        for field in ("fixture_sha256", "machine_sha256", "limits", "clients"):
            pair = plans(HISTORY)
            row = pair["forge"]
            if field == "limits":
                row[field]["memory_max"] = "1073741824"
            elif field == "clients":
                row[field]["curl"] = "8.0.2"
            else:
                row[field] = "e"*64
            self.assertIn(field, review(HISTORY, pair)["differences"])

    def test_equal_but_invalid_limits_versions_or_clock_never_match(self):
        for key, value in (("cpus", "0-2,2"), ("shared", 1), ("cpu_max", "0 1"), ("memory_max", "0"),
                           ("curl", "latest"), ("start_ns", True)):
            pair = plans(HISTORY)
            for row in pair.values():
                target = row if key == "start_ns" else row["clients" if key == "curl" else "limits"]
                target[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                review(HISTORY, pair)

    def test_overlap_or_both_changed_collection_policy(self):
        pair = plans(HISTORY)
        pair["forge"]["start_ns"] = pair["ce"]["start_ns"]+1
        self.assertIn("overlap", review(HISTORY, pair)["differences"])
        for field in ("collection", "topology", "workload", "profile_sha256"):
            pair = plans(HISTORY)
            for row in pair.values():
                row[field] = False
            self.assertIn("ce."+field, review(HISTORY, pair)["differences"])

    def test_unavailable_adapter_cannot_be_enabled_by_plan_or_forged_receipt(self):
        pair = plans(WRITES)
        pair["ce"]["runnable"] = True
        with self.assertRaises(ValueError):
            review(WRITES, pair)
        with patch.dict(p.PINS, {WRITES: "0"*64}), self.assertRaises(ValueError):
            p.template(WRITES, "ce", SOURCE, BINARY)

    def test_private_cli_rechecks_digests_and_never_issues_launch_authority(self):
        with tempfile.TemporaryDirectory() as d:
            args = ["check", "--profile", WRITES, "--candidate", SOURCE, "--binary-sha256", BINARY]
            for side, plan in plans(WRITES).items():
                path = Path(d)/side
                raw = ledger.encode(plan)
                path.write_bytes(raw)
                args.extend(["--"+side, str(path), ledger.digest(raw)])
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(p.main(args), 1)
            self.assertTrue(ledger.decode(out.getvalue())["matched"])
            path.write_bytes(b"private-input")
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(p.main(args), 2)
            self.assertNotIn("private-input", out.getvalue())


class HistoryFixtures(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = dict(PATH=os.environ["PATH"], HOME=str(self.home), GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_CONFIG_NOSYSTEM="1")

    def git(self, repo, *args, data=b""):
        subprocess.run(["git", *args], cwd=repo, env=self.env, input=data, capture_output=True, check=True)

    def history(self, name, size=8192, duplicate=False, *, count=64, branches=32):
        root = self.home/name
        root.mkdir()
        self.git(root, "init", "--bare", "--template=", "-b", "main")
        chunks = []
        files_width = len(str(count-1))
        branch_width = len(str(branches-1))
        for i in range(count):
            data = ((0 if duplicate else i).to_bytes(4, "big")*(size//4+1))[:size]
            chunks.append((f"commit refs/heads/main\nmark :{i+1}\n"
                           "committer Fixture <fixture@example.org> 1000000000 +0000\n"
                           f"data 1\nx\nM 100644 inline file-{i:0{files_width}}.bin\ndata {size}\n").encode() + data+b"\n")
        chunks.extend(f"reset refs/heads/feature-{i:0{branch_width}}\nfrom :{count-i}\n\n".encode() for i in range(1, branches))
        self.git(root, "fast-import", "--quiet", data=b"".join(chunks))
        return root

    def test_full_size_large_fixture_has_all_files_and_rejects_reuse_for_history_c8(self):
        repo = self.history("large", count=1024, branches=256)
        info = p.history_fixture("large-history-v1", repo)
        self.assertEqual((info["commits"], info["branches"], info["files"]), (1024, 256, 1024))
        with self.assertRaises(ValueError):
            p.history_fixture(HISTORY, repo)

    def test_a_worktree_and_its_git_directory_are_only_one_fixture(self):
        root = self.home/"fixture"
        root.mkdir()
        repo = self.history("seed")
        directory = root/".git"
        repo.rename(directory)
        self.git(root, "config", "core.bare", "false")
        pair = plans(HISTORY)
        for row in pair.values():
            row["fixture_sha256"] = p.history_fixture(HISTORY, root)["fixture_sha256"]
        with self.assertRaises(ValueError):
            p.check_repositories(HISTORY, pair, [root, directory])

    def test_require_exact_dimensions_and_distinct_blobs_even_at_equal_total_size(self):
        for repo in (self.history("short", size=8191), self.history("reused", duplicate=True)):
            with self.assertRaises(ValueError):
                p.history_fixture(HISTORY, repo)
        with self.assertRaises(ValueError):
            p.history_fixture("large-history-v1", self.history("small"))

    def test_unchanged_counts_do_not_hide_a_retargeted_branch(self):
        repo = self.history("seed")
        info = p.history_fixture(HISTORY, repo)
        self.assertEqual((info["commits"], info["branches"], info["file_bytes"]), (64, 32, 8192))
        self.git(repo, "update-ref", "refs/heads/feature-03", "refs/heads/main")
        with self.assertRaises(ValueError):
            p.history_fixture(HISTORY, repo)

    def test_check_binds_both_independent_private_repositories_to_the_planned_fixture(self):
        repos = [self.history(side) for side in ("ce", "forge")]
        args = ["check", "--profile", HISTORY, "--candidate", SOURCE, "--binary-sha256", BINARY]
        for (side, row), repo in zip(plans(HISTORY).items(), repos):
            row["fixture_sha256"] = p.history_fixture(HISTORY, repo)["fixture_sha256"]
            path = self.home/(side+".json")
            raw = ledger.encode(row)
            path.write_bytes(raw)
            args.extend(["--"+side, str(path), ledger.digest(raw)])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(p.main(args), 2)
            self.assertEqual(p.main(args+["--repositories", str(repos[0]), str(repos[0])]), 2)
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(p.main(args+["--repositories", *map(str, repos)]), 1)
        result = ledger.decode(out.getvalue())
        self.assertTrue(result["matched"] and result["git_fixtures_checked"])
        self.assertFalse(result["runnable"])


if __name__ == "__main__":
    unittest.main()
