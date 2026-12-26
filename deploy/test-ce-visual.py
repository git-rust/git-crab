"""Offline negative controls for isolated visual evidence. No accounts or containers."""
from contextlib import contextmanager, redirect_stdout
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

import ce_visual as visual
import capture


REVISION, DIGEST = "1" * 40, "2" * 64
PRIVATE = "private-url-and-credentials"


class VisualEvidence(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        sizes = patch.object(visual, "VIEWPORTS", {"desktop": [3, 1], "mobile": [1, 3]})
        sizes.start()
        self.addCleanup(sizes.stop)
        for side in ("ce", "forge"):
            path = self.root / side
            path.mkdir()
            pair = {"side": side, "chromium": "same", "fixture": {"path": "rollbackpeer/interface-parity"},
                    "blocked_origins": []}
            doc = pair | {"settings": {"viewports": visual.VIEWPORTS, "masked_regions": []},
                          "account": {"username": visual.USER, "name": visual.USER},
                          "revision": visual.VERSION[0] if side == "ce" else REVISION, "executable_sha256": DIGEST,
                          "results": []}
            journeys = pair | {"results": []}
            for size, dimensions in visual.VIEWPORTS.items():
                image = Image.new("RGB", dimensions)
                for page in visual.PAGES:
                    filename = f"{size}-{page}.webp"
                    image.save(path / filename, lossless=True)
                    doc["results"].append({"viewport": size, "page": page, "image": filename, "entry": PRIVATE,
                                           "result": "observed", "destination": PRIVATE, "status": 200,
                                           "rgb_sha256": hashlib.sha256(image.tobytes()).hexdigest()})
                for name, clicks in visual.FLOWS.items():
                    journeys["results"].append({"viewport": size, "flow": name, "clicks": clicks,
                                                "result": "passed", "destination": PRIVATE,
                                                "deep_link_destination": PRIVATE})
            (path / "capture.json").write_text(json.dumps(doc))
            (path / "journeys.json").write_text(json.dumps(journeys))

    def measure(self):
        rows = list(visual.evidence(self.root, REVISION, DIGEST))
        self.assertEqual(len(rows), 34)
        self.assertNotIn(PRIVATE, json.dumps(rows))
        return [row for row in rows if not row["passed"]]

    @contextmanager
    def change(self, name="capture", side="forge"):
        path = self.root / side / (name + ".json")
        doc = json.loads(path.read_bytes())
        yield doc
        path.write_text(json.dumps(doc))

    def test_exact_and_one_pixel_mobile_gap(self):
        self.assertFalse(self.measure())
        with self.change() as doc:
            row, = [item for item in doc["results"] if item["image"] == "mobile-project.webp"]
            path = self.root / "forge" / row["image"]
            image = Image.new("RGB", (1, 3))
            image.putpixel((0, 0), (0, 17, 0))
            image.save(path, lossless=True)
            row["rgb_sha256"] = hashlib.sha256(image.tobytes()).hexdigest()
        gap, = self.measure()
        self.assertEqual((gap["viewport"], gap["page"], gap["different_pixels"], gap["pixels_over_16"]),
                         ("mobile", "project", 1, 1))

    def test_missing_image_failed_render_and_wrong_deep_link_remain_gaps(self):
        with self.change() as doc:
            doc["results"][0].update(result=PRIVATE)
            doc["results"][1].pop("image")
            doc["results"][1].update(result="no-browser-document", status=404)
        with self.change("journeys") as doc:
            doc["results"][0].update(deep_link_destination="different")
            doc["results"][-1].update(result=PRIVATE)
        gaps = self.measure()
        self.assertEqual(len(gaps), 4)
        self.assertFalse(gaps[0]["forge_rendered"])
        self.assertFalse(gaps[1]["measured"])
        self.assertFalse(gaps[2]["same_navigation"])
        self.assertFalse(gaps[3]["forge_passed"])

    def test_identical_omissions_on_both_sides_do_not_qualify(self):
        for side in ("forge", "ce"):
            with self.change(side=side) as doc:
                doc["results"] = [row for row in doc["results"] if row["viewport"] == "desktop"]
        with self.assertRaises(ValueError):
            self.measure()

    def test_wrong_binary_origin_side_revision_and_repeated_flow_rejected(self):
        for name, change in (("capture", {"revision": "other"}), ("capture", {"executable_sha256": "other"}),
                             ("journeys", {"blocked_origins": [PRIVATE]}), ("journeys", {"side": "ce"}),
                             ("journeys", {"chromium": "other"})):
            path = self.root / "forge" / (name + ".json")
            before = path.read_bytes()
            with self.change(name) as doc:
                doc.update(change)
            with self.assertRaises(ValueError):
                self.measure()
            path.write_bytes(before)
        with self.change("journeys") as doc:
            doc["results"][-1] = doc["results"][0]
        with self.assertRaises(ValueError):
            self.measure()


class IsolatedRun(unittest.TestCase):
    def test_expected_route_inventory_is_independent_of_capture(self):
        routes = capture.routes({"path": "g/p", "issue": 1, "merge_request": 2, "wiki": "home"}, "frontend-contracts")
        self.assertEqual(set(visual.PAGES), {row[0] for row in routes})
        self.assertEqual(visual.VIEWPORTS, {name: list(dims) for name, dims in capture.SIZES.items()})

    def test_dispatch_guard_and_no_external_target(self):
        with patch.object(visual, "run", return_value=REVISION), patch.object(visual, "disposable") as lab:
            with patch.dict(os.environ, GITHUB_SHA=REVISION, GITHUB_EVENT_NAME="pull_request",
                            GITHUB_REF="refs/heads/main", GITHUB_WORKSPACE=str(visual.ROOT)), self.assertRaises(ValueError):
                visual.exercise()
            lab.assert_not_called()
        with patch.object(visual, "run") as docker, self.assertRaises(ValueError):
            visual.reference(None, {}, {"FORGE_TEST_CE_URL": "http://127.0.0.1:8000@elsewhere.invalid"}, "a" * 64)
        docker.assert_not_called()

    def test_private_reference_uses_stdin_and_captures_diagnostics(self):
        config = {"token": PRIVATE, "password": PRIVATE}
        output = StringIO()
        with patch.object(visual.subprocess, "run") as call, redirect_stdout(output):
            call.return_value.returncode = 1
            call.return_value.stderr = PRIVATE.encode()
            self.assertFalse(visual.browser("capture.py", ["--config", "/dev/stdin"], {}, config))
        self.assertNotIn(PRIVATE, str(call.call_args.args))
        self.assertNotIn(PRIVATE, str(call.call_args.kwargs["env"]))
        self.assertEqual(json.loads(call.call_args.kwargs["input"]), config)
        self.assertTrue(call.call_args.kwargs["capture_output"])
        self.assertNotIn(PRIVATE, output.getvalue())

    def test_candidate_runs_after_teardown_with_no_reference_credentials_and_fails_on_nonzero(self):
        events = []

        @contextmanager
        def lab(peer, with_container):
            self.assertTrue(peer and with_container)
            yield ({"QA_TOKEN": PRIVATE, "QA_PEER_PASSWORD": PRIVATE, "FORGE_TEST_CE_URL": PRIVATE}, "a" * 64)
            events.append("removed")

        def browser(script, args, env):
            self.assertEqual(script, "candidate.py")
            self.assertNotIn(PRIVATE, json.dumps(env))
            self.assertNotIn(PRIVATE, str(args))
            self.assertIn("--local-origin-only", args)
            self.assertIn("--with-journeys", args)
            events.append("candidate")
            return False

        previous = os.umask(0o077)
        self.addCleanup(os.umask, previous)
        self.addCleanup(os.chdir, Path.cwd())
        output = StringIO()
        with patch.object(visual, "run", side_effect=[REVISION, ""]), patch.object(visual, "disposable", lab), \
                patch.object(visual, "candidate", return_value=(Path(__file__), None)), \
                patch.object(visual, "reference", return_value=True), patch.object(visual, "browser", browser), \
                patch.object(visual, "evidence", return_value=[{"passed": True}] * 34), \
                patch.object(sys, "argv", ["ce_visual.py"]), patch.dict(
                    os.environ, GITHUB_SHA=REVISION, GITHUB_EVENT_NAME="workflow_dispatch",
                    GITHUB_REF="refs/heads/main", GITHUB_WORKSPACE=str(visual.ROOT)), redirect_stdout(output):
            with self.assertRaises(ValueError):
                visual.exercise()
        self.assertEqual(events, ["removed", "candidate"])
        self.assertNotIn(PRIVATE, output.getvalue())


if __name__ == "__main__":
    unittest.main()
