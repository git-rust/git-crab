"""Verify the native QA discovery sentinels and disjoint accounting dimensions."""

from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import ledger
import rspec
import rspec_controls as controls


def fixture(filtered=False, *, empty=False):
    rows = []
    for index, (title, line, selection) in enumerate((
        ("owner reads one project", 4, "ready"),
        ("guest reads one project", 4, "ready"),
        ("needs provisioning", 14, "skipped"),
        ("awaits review", 15, "pending"),
    ), 1):
        context = f"{index}:1" if line == 4 else str(index)
        rows.append(dict(
            id=f"./rspec_fixture.rb[1:{context}]", file="./rspec_fixture.rb",
            title="project access " + title, line=line,
            included=["./rspec_fixture.rb:10"] if line == 4 else [],
            selection="filtered" if empty or (filtered and line != 4) else selection,
        ))
    return rows


class SharedExamples(unittest.TestCase):
    def test_native_commands_keep_all_ids_and_change_only_selection(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            qa = root / "qa"
            qa.mkdir()

            def invoke(args, cwd, env, stage):
                self.assertEqual(cwd, qa)
                self.assertEqual(args[:3], ["bundle", "exec", "rspec"])
                self.assertIn("--dry-run", args)
                self.assertEqual(args[args.index("--options") + 1], "/dev/null")
                self.assertEqual(args[-1], "./rspec_fixture.rb")
                self.assertEqual((qa / args[-1]).read_bytes(), controls.FIXTURE.read_bytes())
                tag = args[args.index("--tag") + 1] if "--tag" in args else None
                self.assertIn(tag, (None, "selected", "no_match"))
                rows = fixture(tag == "selected", empty=tag == "no_match")
                Path(args[args.index("--out") + 1]).write_bytes(ledger.encode(rows))

            result = controls.shared(qa, {}, invoke)
        rows = result["examples"]
        self.assertEqual([r["selection"] for r in rows], ["ready", "ready", "skipped", "pending"])
        self.assertEqual([r["tagged"] for r in rows], ["ready", "ready", "filtered", "filtered"])
        self.assertEqual([r["empty"] for r in rows], ["filtered"] * 4)
        self.assertEqual(len({r["id"] for r in rows}), 4)
        self.assertEqual(result["fixture_sha256"], ledger.digest(controls.FIXTURE.read_bytes()))

    def test_context_alias_or_inclusion_drift_blocks_collection(self):
        for field, value in (("id", fixture()[0]["id"]), ("line", 10), ("included", []),
                             ("title", fixture()[0]["title"]), ("file", "./unrelated.rb")):
            rows = fixture()
            rows[1][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                controls.check(rows, fixture(True), fixture(empty=True))

    def test_filter_must_keep_identity_and_retain_excluded_examples(self):
        for rows in (fixture(), fixture(True)[:-1], fixture(True) + fixture(True)[:1]):
            with self.assertRaises(ValueError):
                controls.check(fixture(), rows, fixture(empty=True))
        rows = fixture(True)
        rows[0]["id"], rows[1]["id"] = rows[1]["id"], rows[0]["id"]
        with self.assertRaises(ValueError):
            controls.check(fixture(), rows, fixture(empty=True))

    def test_filter_must_not_erase_the_world_or_fall_back_to_running_everything(self):
        for rows in ([], fixture(), fixture(True), fixture(empty=True)[1:]):
            with self.assertRaises(ValueError):
                controls.check(fixture(), fixture(True), rows)

    def test_consistent_renumbering_across_all_runs_is_drift(self):
        batches = [fixture(), fixture(True), fixture(empty=True)]
        for rows in batches:
            rows[0]["id"], rows[1]["id"] = rows[1]["id"], rows[0]["id"]
        with self.assertRaises(ValueError):
            controls.check(*batches)

    def test_only_the_deliberately_absent_dependency_is_a_control(self):
        with patch("rspec.subprocess.run") as run:
            run.side_effect = subprocess.CalledProcessError(43, "ruby")
            controls.missing(Path("."), {}, rspec.command)
            for error in (FileNotFoundError(), subprocess.CalledProcessError(1, "ruby"),
                          subprocess.TimeoutExpired("ruby", 1), None):
                run.side_effect = error
                with self.subTest(error=type(error)), self.assertRaises(ValueError):
                    controls.missing(Path("."), {}, rspec.command)


class Families(unittest.TestCase):
    def test_source_files_do_not_count_as_collected_examples(self):
        counts = dict(ce_spec=31, ce_qa_file=4, ce_jest=22, qa=368)
        sources = rspec.sources(counts)
        self.assertEqual(sources["ce_spec"], dict(files=31, status="not_collected", examples=None))
        self.assertEqual(sources["ce_jest"], dict(files=22, status="not_collected", examples=None))
        self.assertEqual(sources["ce_qa_file"], dict(files=4, status="blocked", examples=None))
        totals = rspec.reconcile(rspec.pinned())
        qa = rspec.sources(counts, totals)["ce_qa_file"]
        self.assertEqual(qa, dict(files=4, status="collected",
                                  examples=dict(collected=368, translated=0, attempted=0,
                                                skipped=0, not_run=368, unassigned=368)))
        for field in ("attempted", "translated", "collected", "not_run", "skipped", "unassigned"):
            bad = {**totals, "api": {**totals["api"], field: 1}}
            with self.subTest(field=field), self.assertRaises(ValueError):
                rspec.sources(counts, bad)

    def test_cross_family_translation_attempt_and_skip_are_separate(self):
        keys = rspec.pinned()
        api = sorted(key for key in keys if "/api/" in key)
        ui = sorted(keys - set(api))
        counts = rspec.reconcile(keys, translated=[api[0], ui[0]],
                                 attempted=[api[0], ui[1]], skipped=[api[2], ui[0]])
        self.assertEqual(counts["api"], dict(collected=93, translated=1, unassigned=92,
                                              attempted=1, skipped=1, not_run=91))
        self.assertEqual(counts["browser_ui"], dict(collected=275, translated=1, unassigned=274,
                                                     attempted=1, skipped=1, not_run=273))

    def test_no_unknown_replayed_or_skipped_attempts(self):
        key, other = sorted(rspec.pinned())[:2]
        for field in ("attempted", "translated", "skipped"):
            for ids in ([key, key], [other]):
                with self.subTest(field=field, ids=ids), self.assertRaises(ValueError):
                    rspec.reconcile([key], **{field: ids})
        with self.assertRaises(ValueError):
            rspec.reconcile([key], attempted=[key], skipped=[key])
        for ids in ([key, key], [], [key.replace("/api/", "/unreviewed/")]):
            with self.assertRaises(ValueError):
                rspec.reconcile(ids)

    def test_discovery_cannot_claim_attempts_or_relabel_an_id(self):
        key = sorted(rspec.pinned())[0]
        row = dict(id=key, family="api", selection="ready", translated_case=None, result="not_run")
        for field, value in (("result", "passed"), ("family", "browser_ui"), ("selection", "lost")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                rspec.totals([{**row, field: value}])
