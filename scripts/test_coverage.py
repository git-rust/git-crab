import tempfile
import tomllib
import unittest
from unittest.mock import patch
from pathlib import Path
import xml.etree.ElementTree as ET

import coverage


class CoverageTest(unittest.TestCase):
    def test_package_artifacts_use_the_owning_manifest(self):
        for name, manifest in coverage.PACKAGES.items():
            with self.subTest(package=name):
                package = tomllib.loads((coverage.ROOT / manifest).read_text())["package"]
                self.assertEqual(package["name"], name)

    def test_round_trip_shared_lines(self):
        records = [
            f"SF:{coverage.ROOT}/src/shared.rs", "DA:7,0", "DA:9,0",
            f"SF:{coverage.ROOT}/interop/ce-web/src/../../../src/shared.rs", "DA:7,3",
            f"SF:{coverage.ROOT}/interop/gitaly/src/main.rs", "DA:40,1",
            f"SF:{coverage.ROOT}/tests/server.rs", "DA:3,9",
            "SF:/path/outside/src/lib.rs", "DA:4,9",
        ]
        files = coverage.read_lcov(records)
        self.assertEqual(coverage.line_totals(files), (2, 3))
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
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

    def test_no_production_files(self):
        with self.assertRaises(ValueError):
            coverage.report(Path("."), {})


if __name__ == "__main__":
    unittest.main()
