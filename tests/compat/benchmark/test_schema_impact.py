"""Offline counterexamples for D02's disposable PostgreSQL control report."""
from contextlib import redirect_stdout
import copy
import hashlib
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import ledger
import schema
import schema_impact as impact
import snapshot

DRIVER = "a"*40
GIT = schema.git


def observation(changed):
    issues = [[1, 1, 1, "normal"], [2, 2, 1, "normal"]]
    if changed:
        issues.extend([[3, 1, 1, "high"], [4, 33, 2, "high"]])
    rows = dict(projects=[1, 2], issues=issues, sequence=[0 if changed else 2, True])
    risks = ["issues.project_id+iid duplicate in project", "issues.project_id missing parent",
             "projects.id sequence behind allocation"]
    scope = dict(projects=2, null_ids=0, duplicate_ids=0,
                 issues=len(issues), orphans=int(changed), duplicate_iids=int(changed),
                 iids_in_multiple_projects=1, sequence="public.projects_id_seq", maximum=2,
                 next=1 if changed else 3, occupied=changed, risks=risks if changed else [])
    checks = dict(title="42703" if changed else "prepared", critical="prepared" if changed else "22P02")
    catalog = [["column", "public", "issues", "rank", {"default": "'high'::priority" if changed else "'normal'::priority"}],
               ["enum", "public", "", "priority", {"labels": ["normal", "high"] + (["critical"] if changed else [])}]]
    if not changed:
        catalog.append(["column", "public", "issues", "title", {"type": "text"}])
    checksum = hashlib.sha384((schema.HERE / "schema_impact.sql").read_bytes()).hexdigest()
    return dict(rows=rows, scope=scope, checks=checks, catalog=catalog,
                sqlx=[[1, True, "0"*96 if changed else checksum]], postgres="170012", read_only=True)


class ControlReport(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.git = self.enterContext(patch.object(schema, "git", side_effect=self.blob))
        self.report = self.home / "report.json"

    def blob(self, repo, *command):
        self.assertEqual(repo, schema.ROOT)
        if command == ("cat-file", "-t", DRIVER):
            return b"commit\n"
        self.assertEqual(command[:2], ("cat-file", "blob"))
        revision, path = command[2].split(":")
        self.assertEqual(revision, DRIVER)
        return (repo / path).read_bytes()

    def build(self):
        return impact.report(impact.bind(DRIVER), observation(False), observation(True))

    def verify(self, value, receipt=None, *, status=2):
        data = ledger.encode(value)
        if not self.report.is_symlink():
            self.report.write_bytes(data)
        output = io.StringIO()
        with (patch.object(snapshot, "cluster", side_effect=AssertionError),
              patch.object(snapshot, "sql", side_effect=AssertionError), redirect_stdout(output)):
            code = impact.main(["verify", "--driver", DRIVER, "--report", str(self.report),
                                "--receipt", receipt or ledger.digest(data)])
        self.assertEqual(code, status)
        result = ledger.decode(output.getvalue())
        if status:
            self.assertEqual(result, dict(kind="schema_impact", error="inconclusive_evidence"))
        return result

    def test_six_controls_have_seven_specific_findings_and_no_parity_credit(self):
        data = self.build()
        result = self.verify(data, status=0)
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertEqual(len(result["findings"]), 7)
        self.assertEqual(len({f["control"] for f in result["findings"]}), 6)
        self.assertEqual({f["path"] for f in result["findings"]}, {
            "public.issues.title", "public.issues.rank.default", "public.priority.labels",
            "public.projects_id_seq.last_value", "public.issues.project_id",
            "public.issues(project_id,iid)", "public._sqlx_migrations[1].checksum"})
        for finding in result["findings"]:
            self.assertTrue(finding["impact"] and finding["first_scenario"])
        self.assertEqual(result["cross_project_reuse"], dict(iid=1, projects=[1, 2], valid=True))

    def test_sequence_reports_stored_state_and_predicted_collision_separately(self):
        findings = self.build()["findings"]
        row = next(item for item in findings if item["control"] == "zeroed_sequence")
        self.assertEqual(row["before"], dict(last_value=2, is_called=True, next=3, occupied=False))
        self.assertEqual(row["after"], dict(last_value=0, is_called=True, next=1, occupied=True))

    def test_driver_binds_real_git_blobs_and_manifest_even_without_a_database(self):
        repo = self.home / "repo"
        files = repo / "fixture"
        files.mkdir(parents=True)
        for name in impact.FILES:
            (files / name).write_bytes((schema.HERE / name).read_bytes())
        env = dict(PATH=os.environ["PATH"], HOME=str(self.home), GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="Fixture", GIT_COMMITTER_NAME="Fixture",
                   GIT_AUTHOR_EMAIL="fixture@example.org", GIT_COMMITTER_EMAIL="fixture@example.org")

        def git(*args):
            return subprocess.check_output(["git", *args], cwd=repo, env=env).decode().strip()

        git("init", "--quiet", "--template=")
        git("add", "fixture")
        tree = git("write-tree")
        commit = git("commit-tree", tree, "-m", "D02 synthetic fixture")
        with patch.object(schema, "git", GIT), patch.object(schema, "ROOT", repo), patch.object(schema, "HERE", files):
            self.assertEqual(impact.bind(commit)[0]["driver"], commit)
            with self.assertRaises(ValueError):
                impact.bind(tree)
            for name in ("schema.py", "schema_impact.sql", "schema_impact.json"):
                path = files / name
                original = path.read_bytes()
                path.write_bytes(original + b"\n")
                with self.assertRaises(ValueError):
                    impact.bind(commit)
                path.write_bytes(original)

    def test_rehashing_cannot_change_script_or_manifest_binding(self):
        for name in ("schema.py", "schema_inventory.sql", "snapshot.py", "ledger.py", "schema_impact.py",
                     "schema_impact.sql", "schema_impact.json"):
            data = self.build()
            data["binding"]["files"][name] = "d"*64
            self.verify(data)
        data = self.build()
        data["binding"]["driver"] = "b"*40
        self.verify(data)

    def test_require_exact_committed_bytes_before_provisioning(self):
        for target in ("schema_inventory.sql", "schema_impact.json", "schema_impact.py", "schema_impact.sql"):
            def unrelated(repo, *args):
                value = self.blob(repo, *args)
                return value + b"\n" if args[-1].endswith("/"+target) else value
            self.git.side_effect = unrelated
            with (self.subTest(target=target), patch.object(snapshot, "cluster", side_effect=AssertionError),
                  redirect_stdout(io.StringIO())):
                self.assertEqual(impact.main(["capture", "--driver", DRIVER, "--out", str(self.report)]), 2)
                self.assertFalse(self.report.exists())

    def test_unknown_receipt_or_replaced_findings_are_rejected(self):
        data = self.build()
        self.verify(data, receipt="f"*64)
        for key in ("impact", "path", "first_scenario", "control"):
            altered = copy.deepcopy(data)
            altered["findings"][0][key] = "untrusted-text"
            self.verify(altered)
        data["findings"][-1] = data["findings"][0]
        self.verify(data)

    def test_unrelated_rows_cannot_fake_cross_project_reuse_or_a_real_duplicate(self):
        for issue, position, value in ((0, 1, True), (1, 2, 2), (2, 2, 7), (3, 1, 2), (3, 3, "normal")):
            data = self.build()
            data["changed"]["rows"]["issues"][issue][position] = value
            self.verify(data)

    def test_sequence_requires_called_state_and_an_occupied_next_id(self):
        for state in ([0, False], [2, True], [0, 1], [False, True]):
            data = self.build()
            data["changed"]["rows"]["sequence"] = state
            self.verify(data)

    def test_zeroed_counter_or_omitted_warning_never_hides_an_orphan(self):
        for item, value in (("orphans", False), ("duplicate_iids", 0), ("risks", []),
                            ("iids_in_multiple_projects", 0), ("next", 3), ("occupied", False), ("occupied", 1),
                            ("null_ids", 1), ("duplicate_ids", 1)):
            data = self.build()
            data["changed"]["scope"][item] = value
            self.verify(data)

    def test_catalog_requires_correct_scope_default_and_enum_members(self):
        for index, key, value in ((0, "default", "'low'::priority"), (1, "labels", ["high", "normal", "critical"])):
            data = self.build()
            data["changed"]["catalog"][index][4][key] = value
            self.verify(data)
        for mutate in (lambda rows: rows[0].__setitem__(1, "other"), lambda rows: rows.append(rows[0])):
            data = self.build()
            mutate(data["baseline"]["catalog"])
            self.verify(data)

    def test_require_failure_class_and_clean_sqlx_control(self):
        for stage, key, value in (("baseline", "sqlx", [[1, True, "0"*96]]),
                                  ("changed", "sqlx", [[1, False, "0"*96]]),
                                  ("changed", "sqlx", []), ("changed", "postgres", "160004"),
                                  ("baseline", "read_only", 1),
                                  ("changed", "checks", dict(title="42P01", critical="prepared"))):
            data = self.build()
            data[stage][key] = value
            self.verify(data)

    def test_no_overwriting_capture_or_indirect_receipt(self):
        self.report.write_bytes(b"existing")
        with patch.object(snapshot, "cluster", side_effect=AssertionError), redirect_stdout(io.StringIO()):
            self.assertEqual(impact.main(["capture", "--driver", DRIVER, "--out", str(self.report)]), 2)
        self.assertEqual(self.report.read_bytes(), b"existing")
        data = self.build()
        self.report.write_bytes(ledger.encode(data))
        self.report = self.home / "link"
        self.report.symlink_to(self.home / "report.json")
        self.verify(data)


if __name__ == "__main__":
    unittest.main()
