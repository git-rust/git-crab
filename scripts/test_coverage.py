import hashlib
import json
import tempfile
import tomllib
import unittest
from unittest.mock import patch
from pathlib import Path
import xml.etree.ElementTree as ET

import coverage


class CoverageTest(unittest.TestCase):
    def test_summary_identifies_the_instrumented_executables(self):
        server, compat = "a" * 40, "b" * 40
        for prepare in (False, True):
            with self.subTest(prepare=prepare), tempfile.TemporaryDirectory() as folder:
                root = Path(folder).resolve()
                work = root / "work"
                work.mkdir()
                debug = (root if prepare else work) / "target/debug"
                debug.mkdir(parents=True)
                binaries = [debug / "forge-server", debug / "forge-ce-web"]
                for binary in binaries:
                    binary.write_bytes(binary.name.encode())
                    binary.chmod(0o700)

                def output(*args):
                    return {
                        ("git", "-C", root, "rev-parse", "--show-toplevel", "HEAD"): f"{root}\n{server}",
                        ("git", "-C", root / "tools/ce", "rev-parse", "--show-toplevel", "HEAD"):
                            f"{root}/tools/ce\n{compat}",
                        ("git", "-C", root, "ls-tree", server, "--", "tools/ce"): f"160000 commit {compat}\ttools/ce",
                    }.get(args, "fixture")

                with (patch.dict(coverage.os.environ), patch.object(coverage, "ROOT", root),
                      patch.object(coverage, "output_of", side_effect=output),
                      patch.object(coverage, "objects", return_value=set(map(str, binaries))),
                      patch.object(coverage, "run_tests", return_value="tests"),
                      patch.object(coverage, "run_manual_bridge", return_value="bridge"),
                      patch.object(coverage.subprocess, "run") as run, patch.object(coverage, "finish") as finish):
                    run.return_value.returncode = 0
                    coverage.measure(work, root, prepare)
                    self.assertEqual(coverage.os.environ["FORGE_BIN"], str(binaries[0]))
                    self.assertEqual(run.call_args.args[0][-1], binaries[1])
                    if prepare:
                        shard = work / "profiles/postgres-0"
                        shard.mkdir()
                        (shard / "passed").write_text("fixture\n")
                        (shard / "test.profraw").write_bytes(b"test")
                        coverage.merge_shards(work, root, 1)
                    summary = finish.call_args.args[4]
                    self.assertIn(f"- tools/ce revision `{compat}`", summary)
                    self.assertIn(f"## Rust coverage for {server}", summary)
                    self.assertNotIn(str(root), "\n".join(summary))
                    for binary in binaries:
                        digest = hashlib.sha256(binary.read_bytes()).hexdigest()
                        self.assertIn(f"- Instrumented `{binary.name}` SHA-256 `{digest}`", summary)

    def test_revisions_require_the_pinned_submodule_checkout(self):
        root = coverage.ROOT
        server, compat = "a" * 40, "b" * 40
        for top, pin in [(root, compat), (root / "tools/ce", server)]:
            with self.subTest(top=top), patch.object(coverage, "output_of", side_effect=[
                f"{root}\n{server}", f"{top}\n{compat}", f"160000 commit {pin}\ttools/ce",
            ]):
                with self.assertRaises(ValueError):
                    coverage.coverage_revisions()

    def test_binary_summary_requires_the_production_executable(self):
        with tempfile.TemporaryDirectory() as folder:
            binary = Path(folder) / "forge-server"
            binary.write_bytes(b"server")
            binary.chmod(0o700)
            with self.assertRaises(ValueError):
                coverage.binary_summary(binary, {str(binary.with_name("server-tests"))})
            link = binary.with_name("forge-ce-web")
            link.symlink_to(binary)
            with self.assertRaises(ValueError):
                coverage.binary_summary(link, {str(link)})

    def test_package_artifacts_use_the_owning_manifest(self):
        for name, manifest in coverage.PACKAGES.items():
            with self.subTest(package=name):
                package = tomllib.loads((coverage.ROOT / manifest).read_text())["package"]
                self.assertEqual(package["name"], name)

    def test_manual_bridge_uses_local_server_once(self):
        with patch.object(coverage.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = b'{"revocation_checked": true, "target_pipelines": 2}'
            result = coverage.run_manual_bridge()
            run.assert_called_once_with(
                [coverage.sys.executable, "-E", "tests/compat/ci_manual_bridge_access.py"],
                capture_output=True,
            )
            self.assertIn("manual bridge", result)
            self.assertIn("seconds", result)

    def test_manual_bridge_failure_hides_the_fixture(self):
        with patch.object(coverage.subprocess, "run") as run:
            for status, output in [(1, b"private fixture data"), (0, b"private fixture data"),
                                   (0, b"{}"), (0, b'{"target_pipelines": 2}')]:
                with self.subTest(status=status, output=output):
                    run.return_value.returncode = status
                    run.return_value.stdout = output
                    run.return_value.stderr = b"private stderr"
                    with self.assertRaises(RuntimeError) as error:
                        coverage.run_manual_bridge()
                    self.assertNotIn("private", str(error.exception))

    def test_round_trip_shared_lines(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(coverage, "ROOT", Path(folder).resolve()):
            output = coverage.ROOT
            benchmark = output / "tools/ce/benchmark"
            benchmark.mkdir(parents=True)
            (benchmark / "server").symlink_to(output, target_is_directory=True)
            records = [
                f"SF:{output}/src/shared.rs", "DA:7,0", "DA:9,0",
                f"SF:{output}/tools/ce/interop/ce-web/src/pipeline_inputs/../../../../benchmark/server/src/shared.rs",
                "DA:7,3",
                "SF:tools/ce/benchmark/server/src/shared.rs", "DA:7,2",
                f"SF:{output}/tools/ce/interop/gitaly/src/main.rs", "DA:40,1",
                f"SF:{output}/tests/server.rs", "DA:3,9",
                "SF:tools/ce/benchmark/src/helper.rs", "DA:4,9",
                "SF:/path/outside/src/lib.rs", "DA:4,9",
            ]
            files = coverage.read_lcov(records)
            self.assertEqual(coverage.line_totals(files), (2, 3))
            self.assertEqual(files, {"src/shared.rs": {7: 3, 9: 0}, "tools/ce/interop/gitaly/src/main.rs": {40: 1}})
            coverage.report(output, files)
            self.assertEqual(coverage.read_lcov((output / "rust.lcov").read_text().splitlines()), files)
            root = ET.parse(output / "cobertura.xml").getroot()
            self.assertEqual(root.get("lines-valid"), "3")
            self.assertEqual(root.get("lines-covered"), "2")
            self.assertEqual(len(root.findall(".//class")), 2)
            self.assertEqual(root.find('.//class[@filename="src/shared.rs"]/lines/line').get("hits"), "3")

    def test_failure_reports_only_test_names_and_locations(self):
        with patch.object(coverage.subprocess, "run") as run:
            run.return_value.returncode = 101
            run.return_value.stdout = (
                "test recover::retry ... FAILED\n"
                "thread 'recover::retry' panicked at tests/server/merge.rs:17:9:\n"
                "private fixture data\n"
            )
            run.return_value.stderr = "private stderr"
            with self.assertRaises(RuntimeError) as error:
                coverage.run_tests("PostgreSQL", ["cargo", "test"])
            message = str(error.exception)
            self.assertIn("recover::retry", message)
            self.assertIn("tests/server/merge.rs:17:9", message)
            self.assertNotIn("private", message)

    def test_child_coverage_requires_the_exercised_line_in_each_binary(self):
        files = {}
        for path, marker in coverage.CHILD_PROBES.items():
            source = (coverage.ROOT / path).read_text().splitlines()
            numbers = [i for i, line in enumerate(source, 1) if marker in line]
            self.assertEqual(len(numbers), 1, path)
            files[path] = {numbers[0]: 2, numbers[0] + 1: 1}
        self.assertEqual(len(coverage.child_hits(files)), 4)
        for path in coverage.CHILD_PROBES:
            with self.subTest(path=path):
                with self.assertRaisesRegex(ValueError, path):
                    coverage.child_hits(files | {path: {min(files[path]): 0, min(files[path]) + 1: 1}})
                with self.assertRaisesRegex(ValueError, path):
                    coverage.child_hits({k: v for k, v in files.items() if k != path})

    def test_merge_requires_profiles_and_exact_test_inventory(self):
        with tempfile.TemporaryDirectory() as work, patch.object(coverage, "finish") as finish:
            root = Path(work)
            (root / "objects.json").write_text(json.dumps({
                "expected": ["a", "b"], "summary": [], "start": 0,
                "production": ["0"], "tests": ["1"],
            }))
            for index in range(2):
                folder = root / "profiles" / f"postgres-{index}"
                folder.mkdir(parents=True)
                (folder / "passed").write_text("a\n")
                # LLVM can generate the same filename on separate runners.
                (folder / "shared.profraw").write_bytes(b"test")

            with self.assertRaisesRegex(ValueError, "exactly once"):
                coverage.merge_shards(root, root / "report", 2)
            (folder / "passed").write_text("b\n")
            (folder / "shared.profraw").write_bytes(b"")
            with self.assertRaisesRegex(ValueError, "shard 1"):
                coverage.merge_shards(root, root / "report", 2)
            finish.assert_not_called()
            (folder / "shared.profraw").write_bytes(b"test")
            coverage.merge_shards(root, root / "report", 2)
            finish.assert_called_once_with(root, root / "report", {str(root / "0")}, {str(root / "1")},
                                           ["- PostgreSQL passed 2 across 2 shards"], 0)

    def test_no_production_files(self):
        with self.assertRaises(ValueError):
            coverage.report(Path("."), {})


if __name__ == "__main__":
    unittest.main()
