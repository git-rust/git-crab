"""R02. Exercise the real compatibility runner with offline benchmark registrations."""
import ast
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import csv
from functools import cache
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import shards
import test_shards


ROOT = Path(__file__).resolve().parents[3]
DIRECTORY = "tests/compat/benchmark"
PREFIX = "compat.benchmark."
SPEC = importlib.util.spec_from_file_location("scenario_runner", ROOT / "scripts/compat.py")
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)

# Independent floor for removal of both a PR module and its registration. Discover
# additional modules below, without copying their changing test counts into a lock.
REQUIRED = set("""
admin_local budgets clients collaboration_wiki contributor contributor_hook conversion
conversion_checkpoint coverage_audit direct_b direct_c effects fixtures git_content
graphql_inventory ingest inventory journey_graphql lab_driver ledger migration oci_local
oracle pipelines planning projects publication registration registry_packages releases
rename reproduce rest rest_client reviews rollback rspec runner_protocol samples schema
scoring seed selector_inventory shards snapshot ui users
""".split())
POSTGRES = {"test_schema_pg", "test_rollback_pg", "test_snapshot_pg"}
GIT = {"test_clients", "test_git_content", "test_reviews", "test_migration", "test_registration"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def references(tree):
    names = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import)
             for alias in node.names}
    names.update(node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom))
    # A browser helper runs as a Python child so its dependencies stay isolated.
    siblings = {}
    for node in tree.body:
        match node:
            case ast.Assign(targets=[ast.Name(id=key)], value=ast.Call(func=func, args=[ast.Constant(value=str(file))])):
                if ast.unparse(func) == "Path(__file__).resolve().with_name" and file.endswith(".py"):
                    siblings[key] = file.removesuffix(".py")
    for node in ast.walk(tree):
        match node:
            case ast.Call(func=func, args=[ast.List(elts=[exe, ast.Constant(value="-B"), ast.Name(id=key)])]):
                if (ast.unparse(func) == "subprocess.run" and ast.unparse(exe) == "sys.executable"
                        and key in siblings):
                    names.add(siblings[key])
    return names


@cache
def dependencies(path):
    return references(ast.parse((ROOT / path).read_bytes()))


def validate(catalog, sources):
    """Check both directions. scripts/compat.py check compares sets of Python paths."""
    tests = {Path(path).stem for path in sources if Path(path).name.startswith("test_")}
    required = {"test_" + name for name in REQUIRED} | POSTGRES
    require(required <= tests, f"missing required modules {sorted(required - tests)}")
    relevant = {name: row for name, row in catalog.items()
                if name.startswith(PREFIX) or row["source"].startswith(DIRECTORY + "/")}
    require({row["source"] for row in relevant.values()} == sources, "incomplete benchmark registration")
    for name, row in relevant.items():
        path = Path(row["source"])
        require(str(path.parent) == DIRECTORY and name == row["name"] == PREFIX + path.stem,
                f"wrong source binding {name}")
    for name, row in relevant.items():
        path = Path(row["source"])
        module = path.stem
        needs = set(row["needs"].split(","))
        if module not in tests:
            require(row["tier"] != "pr", f"unexpected PR script {name}")
            if row["tier"] == "helper" and row["lifecycle"] != "caller":
                via = row["via"]
                require(via in catalog and via != name, f"lost consumer {name}")
                # samples is reached through the DB Swap client's measure() method.
                if module == "samples":
                    require(via == "compat.db_swap.bench", f"wrong consumer {name}")
                else:
                    require(module in dependencies(catalog[via]["source"]), f"unrelated consumer {name}")
            continue
        require(row["expected"] > 0 and row["lifecycle"] == "fixture" and row["via"] == "-"
                and row["arguments"] == "-", f"invalid collection contract {name}")
        if module in POSTGRES:
            require(row["tier"] == "manual" and needs == {"git", "postgres", "python"},
                    f"unsafe database registration {name}")
        else:
            require(row["tier"] == "pr", f"dropped PR test {name}")
            require("python" in needs and needs <= {"python", "git"}
                    and (module not in GIT or "git" in needs), f"wrong PR prerequisites {name}")
        require(runner.command(row) == ["-B", "-m", "unittest", "discover", "-s", DIRECTORY, "-p", path.name],
                f"wrong discovery command {name}")


class Registration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = runner.inventory()
        cls.sources = {p.relative_to(ROOT).as_posix() for p in (ROOT / DIRECTORY).rglob("*.py")}

    def test_registered_modules(self):
        validate(self.catalog, self.sources)

    def test_only_a_referenced_child_counts_as_a_consumer(self):
        probe = 'PROBE = Path(__file__).resolve().with_name("example_probe.py")\n'
        command = 'subprocess.run([sys.executable, "-B", PROBE], check=True)'
        self.assertIn("example_probe", references(ast.parse(probe + command)))
        for text in (probe, command, probe + command.replace("PROBE", "OTHER"),
                     probe + command.replace("subprocess.run", "print")):
            with self.subTest(text=text):
                self.assertNotIn("example_probe", references(ast.parse(text)))

    def test_removing_both_the_file_and_its_entry(self):
        catalog = deepcopy(self.catalog)
        row = catalog.pop(PREFIX + "test_shards")
        with self.assertRaisesRegex(ValueError, "missing required"):
            validate(catalog, self.sources - {row["source"]})

    def test_new_module_still_needs_a_pr_row(self):
        extra = DIRECTORY + "/test_future.py"
        with self.assertRaisesRegex(ValueError, "incomplete"):
            validate(self.catalog, self.sources | {extra})
        name = PREFIX + "test_future"
        row = dict(self.catalog[PREFIX + "test_shards"], name=name, source=extra, tier="manual")
        with self.assertRaisesRegex(ValueError, "dropped PR"):
            validate({**self.catalog, name: row}, self.sources | {extra})
        validate({**self.catalog, name: dict(row, tier="pr")}, self.sources | {extra})

    def test_swapping_modules_preserves_the_path_set(self):
        catalog = deepcopy(self.catalog)
        a, b = (catalog[PREFIX + name] for name in ("test_shards", "test_graphql_inventory"))
        a["source"], b["source"] = b["source"], a["source"]
        self.assertEqual({r["source"] for r in catalog.values()}, {r["source"] for r in self.catalog.values()})
        with self.assertRaisesRegex(ValueError, "wrong source binding"):
            validate(catalog, self.sources)

    def test_reclassification_or_dependency_loss(self):
        for module, changes, error in (
            ("test_shards", dict(tier="helper", expected=0), "invalid collection"),
            ("test_scoring", dict(tier="manual"), "dropped PR"),
            ("test_git_content", dict(needs="python"), "prerequisites"),
            ("test_schema_pg", dict(tier="pr"), "unsafe database"),
            ("test_rollback_pg", dict(needs="git,python"), "unsafe database"),
            ("shards", dict(via="-"), "lost consumer"),
            ("shards", dict(via=PREFIX + "test_samples"), "unrelated consumer"),
        ):
            catalog = deepcopy(self.catalog)
            catalog[PREFIX + module].update(changes)
            with self.subTest(module=module), self.assertRaisesRegex(ValueError, error):
                validate(catalog, self.sources)

    def test_removed_prerequisite_even_when_execution_order_is_unchanged(self):
        args, edited, incoming = test_shards.fixture()
        args[-1]["readback"]["needs"].append("prepare")
        original = shards.schedule(*args)
        # readback still depends on prepare indirectly through rest.
        self.assertEqual(edited["waves"], original["waves"])
        self.assertNotEqual(edited["bindings_sha256"], original["bindings_sha256"])
        with self.assertRaisesRegex(ValueError, "plan changed"):
            shards.reconcile(edited, incoming, trusted_plan=shards.digest(original))


class BaseRegistration(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.matrix = self.root / "tests/scenarios.tsv"
        self.source = self.root / DIRECTORY / "test_new_module.py"
        self.source.parent.mkdir(parents=True)
        self.source.write_text("raise AssertionError('check must not execute a module')\n")
        self.row = dict(runner.inventory()[PREFIX + "test_registration"],
                        name=PREFIX + self.source.stem, source=self.source.relative_to(self.root).as_posix())
        self.write_rows(self.row)
        self.git("init", "--quiet")
        self.git("add", "tests")
        self.base = self.git("write-tree")
        self.enterContext(patch.object(runner, "ROOT", self.root))
        self.enterContext(patch.object(runner, "MATRIX", self.matrix))

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, text=True).strip()

    def write_rows(self, *rows):
        with self.matrix.open("w", newline="", encoding="utf-8") as output:
            writer = csv.DictWriter(output, fieldnames=self.row.keys(), delimiter="\t")
            writer.writeheader()
            writer.writerows(rows)

    def check(self, *options):
        output = io.StringIO()
        with patch.object(sys, "argv", ["compat.py", "check", *options]), redirect_stdout(output):
            code = runner.main()
        return code, output.getvalue()

    def test_base_catches_joint_removal_and_unrelated_replacement(self):
        self.source.unlink()
        self.git("add", "-u", "tests")
        self.write_rows()
        self.assertEqual(self.check()[0], 0)
        code, output = self.check("--base", self.base)
        self.assertEqual(code, 1)
        self.assertIn(self.row["source"], output)
        other = self.source.with_name("test_other.py")
        other.write_text("")
        self.write_rows(dict(self.row, name=PREFIX + "test_other",
                             source=other.relative_to(self.root).as_posix()))
        self.assertEqual(self.check("--base", self.base)[0], 1)

    def test_base_catches_demotion_and_selector_loss(self):
        for change in (dict(tier="manual"), dict(name=PREFIX + "test_different")):
            with self.subTest(change=change):
                self.write_rows(dict(self.row, **change))
                self.assertEqual(self.check("--base", self.base)[0], 1)

    def test_base_accepts_additions_and_changed_collection_counts(self):
        other = self.source.with_name("test_extra.py")
        other.write_text("")
        self.write_rows(dict(self.row, expected=self.row["expected"] + 1),
                        dict(self.row, name=PREFIX + "test_extra",
                             source=other.relative_to(self.root).as_posix()))
        self.assertEqual(self.check("--base", self.base)[0], 0)

    def test_bad_or_unavailable_base_fails_closed(self):
        for value in ("HEAD", "", "a" * 39, "0" * 40):
            with self.subTest(value=value):
                self.assertEqual(self.check("--base", value)[0], 1)


class PostgresSelection(unittest.TestCase):
    def setUp(self):
        self.catalog = runner.inventory()
        self.enterContext(patch.object(runner, "inventory", return_value=self.catalog))
        self.enterContext(patch.object(sys, "argv", ["compat.py", "run", "--benchmark-postgres"]))
        self.enterContext(redirect_stderr(io.StringIO()))
        self.enterContext(redirect_stdout(io.StringIO()))

    def test_only_three_fixed_modules_receive_their_own_opt_in(self):
        observed = {}

        def inspect(row, timeout, output):
            env = runner.environment(row, Path("/work"))
            self.assertNotIn("DATABASE_URL", env)
            observed[row["name"]] = {k: v for k, v in env.items() if k.startswith("GITCRAB_")}
            return {"exit": int(row["name"].endswith("schema_pg"))}

        with (patch.dict(os.environ, {"DATABASE_URL": "unused", "GITCRAB_SCHEMA_TEST": "unused"}),
              patch.object(runner, "execute", side_effect=inspect)):
            self.assertEqual(runner.main(), 1)
        self.assertEqual(observed, {PREFIX + name: {"GITCRAB_" + name[5:-3].upper() + "_TEST": "1"}
                                    for name in POSTGRES})
        self.assertFalse(any(k.startswith("GITCRAB_") for k in runner.environment(
            self.catalog[PREFIX + "test_registration"], Path("/work"))))

    def test_reject_partial_or_retargeted_database_selection_before_execution(self):
        key = PREFIX + "test_snapshot_pg"
        original = self.catalog.pop(key)
        with patch.object(runner, "execute") as execute:
            for change in (None, dict(source=DIRECTORY + "/test_schema_pg.py"), dict(tier="pr"),
                           dict(needs="ce,python"), dict(lifecycle="external")):
                if change:
                    self.catalog[key] = original | change
                with self.subTest(change=change), self.assertRaises(SystemExit) as failure:
                    runner.main()
                self.assertEqual(failure.exception.code, 2)
            execute.assert_not_called()


class Collection(unittest.TestCase):
    """Only tiny synthetic unittest files may execute under this temporary root."""

    def run_fixture(self, body, *, expected=1, tier="pr"):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            matrix = root / "tests/scenarios.tsv"
            row = dict(runner.inventory()[PREFIX + "test_registration"], name="compat.benchmark.test_stub",
                       source=DIRECTORY + "/test_stub.py", tier=tier, expected=expected, needs="python")
            source = root / row["source"]
            source.parent.mkdir(parents=True)
            source.write_text(body, encoding="utf-8")
            with matrix.open("w", newline="", encoding="utf-8") as output:
                writer = csv.DictWriter(output, fieldnames=row.keys(), delimiter="\t")
                writer.writeheader()
                writer.writerow(row)
            argv = ["compat.py", "run", "--tier", "pr", "--timeout", "10"]
            log = io.StringIO()
            with (patch.object(runner, "ROOT", root), patch.object(runner, "MATRIX", matrix),
                  patch.object(sys, "argv", argv), redirect_stdout(log), redirect_stderr(io.StringIO())):
                status = runner.main()
            return status, json.loads(log.getvalue())

    def test_real_pr_selection_and_exact_count(self):
        body = "import unittest\nclass Stub(unittest.TestCase):\n    def test_ok(self):\n        pass\n"
        status, result = self.run_fixture(body)
        self.assertEqual((status, result["status"], result["executed"]), (0, "passed", 1))
        status, result = self.run_fixture(body, expected=2)
        self.assertEqual((status, result["status"], result["executed"]), (1, "count-mismatch", 1))

    def test_zero_discovery_and_skips_do_not_pass(self):
        for body in ("", "import unittest\nclass Stub(unittest.TestCase):\n"
                     "    @unittest.skip('offline')\n    def test_skip(self):\n        pass\n"):
            status, result = self.run_fixture(body)
            # unittest reports no discovery as exit 5 on recent Python versions.
            self.assertIn((status, result["status"]), ((1, "count-mismatch"), (5, "failed")))
            self.assertEqual(result["executed"], 0)

    def test_empty_tier_and_zero_expectation_fail_before_execution(self):
        with self.assertRaises(SystemExit) as error:
            self.run_fixture("", tier="manual")
        self.assertEqual(error.exception.code, 2)
        with self.assertRaisesRegex(SystemExit, "Invalid expected count"):
            self.run_fixture("", expected=0)


if __name__ == "__main__":
    unittest.main()
