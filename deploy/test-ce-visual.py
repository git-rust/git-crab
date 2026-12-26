"""Offline negative controls for isolated visual evidence. No accounts or containers."""
from contextlib import contextmanager, redirect_stdout
import base64
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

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
            fixture = {"path": "rollbackpeer/interface-parity", "issue": 1, "merge_request": 2, "wiki": "home"}
            pair = {"side": side, "chromium": "same", "fixture": fixture, "blocked_origins": []}
            routes = {name: url for suite in ("frontend-contracts", "stock-repository")
                      for name, url, *_ in capture.routes(fixture, suite)}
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
                    row = {"viewport": size, "flow": name, "result": "passed"}
                    if name == "stock-navigation":
                        row.update(entry=routes["project"], repository_destination=routes["tree-root"],
                                   destination=routes["sign-in"], session_status=401)
                    else:
                        entry, target = {"browse-source": ("project", "blob"),
                                         "open-issue": ("issues", "issue"),
                                         "open-merge-request": ("merge-requests", "merge-request")}[name]
                        row.update(clicks=clicks, entry=routes[entry], destination=routes[target],
                                   deep_link_destination=routes[target])
                    journeys["results"].append(row)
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
        self.assertEqual([gap["forge_check"] for gap in gaps],
                         ["unknown-render", "no-browser-document", "deep-link-mismatch", "unknown-journey"])

    def test_issue_compares_render_click_and_reopen_without_publishing_private_values(self):
        with self.change(side="ce") as doc:
            doc["results"][5].update(result="stock-shell-mismatch", missing=[PRIVATE])
        with self.change("journeys", "ce") as doc:
            doc["results"][1].update(result="missing-link-or-content", failed_step=PRIVATE)
        with self.change("journeys") as doc:
            doc["results"][1].update(destination=PRIVATE, deep_link_destination=PRIVATE)
        view, journey = self.measure()
        self.assertEqual((view["page"], view["ce_check"], view["forge_check"]),
                         ("issue", "stock-shell-mismatch", "observed"))
        self.assertEqual((journey["flow"], journey["ce_check"], journey["forge_check"]),
                         ("open-issue", "missing-link-or-content", "unexpected-destination"))

    def test_failed_http_status_is_not_a_render_even_when_other_screen_is_missing(self):
        with self.change(side="ce") as doc:
            doc["results"][0].pop("image")
            doc["results"][0].update(result="no-browser-document", status=404)
        with self.change() as doc:
            doc["results"][0]["status"] = 503
        gap, = self.measure()
        self.assertFalse(gap["ce_rendered"] or gap["forge_rendered"] or gap["measured"])
        self.assertEqual(gap["forge_check"], "http-error")

    def test_link_targets_require_real_fixture_identifiers(self):
        for key in ("issue", "merge_request"):
            for invalid in (True, 0, -1, "2", None):
                with self.subTest(key=key, invalid=invalid), self.assertRaises(ValueError):
                    visual.click_targets({"path": "a/b", "issue": 1, "merge_request": 2, key: invalid})

    def test_matching_wrong_project_branch_or_iid_fails_both_clicks_and_reopened_links(self):
        for side in ("ce", "forge"):
            with self.change("journeys", side) as doc:
                project = "/" + doc["fixture"]["path"]
                wrong = {"browse-source": project + "/-/blob/docs-update/src/main.rs",
                         "open-issue": project + "/-/issues/2",
                         "open-merge-request": project + "/-/merge_requests/1"}
                for row in doc["results"]:
                    if row["flow"] in wrong:
                        if row["viewport"] == "desktop":
                            row["entry"] = PRIVATE
                        else:
                            row["destination"] = row["deep_link_destination"] = wrong[row["flow"]]
        gaps = self.measure()
        self.assertEqual(len(gaps), 6)
        self.assertTrue(all(not (gap["ce_passed"] or gap["forge_passed"] or gap["same_navigation"]) for gap in gaps))

    def test_canonical_issue_link_and_explicit_branch_are_checked_on_each_side(self):
        for side in ("ce", "forge"):
            with self.change("journeys", side) as doc:
                for row in doc["results"]:
                    if row["flow"] == "open-issue":
                        row["destination"] = row["deep_link_destination"] = row["destination"].replace(
                            "/-/issues/", "/-/work_items/")
                    elif row["flow"] == "browse-source":
                        row["destination"] += "?ref_type=heads"
                        row["deep_link_destination"] = row["destination"]
            gaps = self.measure()
            if side == "ce":
                self.assertEqual(len(gaps), 4)
                self.assertTrue(all(gap["ce_passed"] and gap["forge_passed"] for gap in gaps))
            else:
                self.assertFalse(gaps)

    def drawer(self, **fields):
        value = {"iid": "1", "full_path": "rollbackpeer/interface-parity", "id": 37} | fields
        payload = base64.b64encode(json.dumps(value, separators=(",", ":")).encode()).decode()
        query = urlencode({"sort": "created_date", "state": "opened", "first_page_size": 20, "show": payload})
        return "/rollbackpeer/interface-parity/-/work_items?" + query

    def test_issue_drawer_requires_a_verified_id_and_exact_matching_url(self):
        for side in ("ce", "forge"):
            with self.change("journeys", side) as doc:
                row = doc["results"][1]
                row.update(issue_api_id=37, destination=self.drawer(), deep_link_destination=self.drawer())
        self.assertFalse(self.measure())
        with self.change("journeys", "forge") as doc:
            row = doc["results"][1]
            row.update(issue_api_id=39, destination=self.drawer(id=39), deep_link_destination=self.drawer(id=39))
        gap, = self.measure()
        self.assertTrue(gap["ce_passed"] and gap["forge_passed"])
        self.assertEqual((gap["ce_check"], gap["forge_check"]), ("issue-drawer", "issue-drawer"))
        self.assertFalse(gap["same_navigation"] or gap["same_issue_id"])

    def test_matching_wrong_drawer_targets_fail_without_exposing_url_data(self):
        for url in (self.drawer(iid="2"), self.drawer(id=38), self.drawer(id="37"), self.drawer(full_path=PRIVATE),
                    self.drawer(extra=PRIVATE), self.drawer() + "&show=bad", self.drawer() + "&token=" + PRIVATE,
                    self.drawer().replace("state=opened", "state=all"), self.drawer() + "#other",
                    self.drawer().replace("work_items", "issues"), self.drawer().split("show=")[0] + "show=bad"):
            for side in ("ce", "forge"):
                with self.change("journeys", side) as doc:
                    doc["results"][1].update(issue_api_id=37, destination=url, deep_link_destination=url)
            gap, = self.measure()
            self.assertFalse(gap["ce_passed"] or gap["forge_passed"])
        with self.change("journeys", "ce") as doc:
            doc["results"][1].update(issue_api_id=None, destination=self.drawer(), deep_link_destination=self.drawer())
        with self.change("journeys", "forge") as doc:
            doc["results"][1].update(destination=self.drawer(), deep_link_destination=self.drawer(id=38))
        gap, = self.measure()
        self.assertFalse(gap["ce_passed"] or gap["forge_passed"])
        self.assertEqual(gap["forge_check"], "deep-link-mismatch")

    def test_stock_navigation_compares_actual_destinations_without_printing_them(self):
        for side in ("ce", "forge"):
            with self.change("journeys", side) as doc:
                stock = doc["results"][-1]
                stock["repository_destination"] += "?ref_type=heads"
            gaps = self.measure()
            if side == "ce":
                gap, = gaps
                self.assertEqual((gap["viewport"], gap["flow"]), ("mobile", "stock-navigation"))
                self.assertTrue(gap["ce_passed"] and gap["forge_passed"])
                self.assertEqual((gap["ce_check"], gap["forge_check"]), ("tree-explicit-heads", "tree"))
                self.assertFalse(gap["same_navigation"])
            else:
                self.assertFalse(gaps)

    def test_matching_but_invalid_stock_navigation_cannot_pass(self):
        for key, value in (("entry", PRIVATE), ("repository_destination", None),
                           ("repository_destination", "/wrong/project/-/tree/main"),
                           ("repository_destination", "/rollbackpeer/interface-parity/-/tree/docs-update"),
                           ("repository_destination", "/rollbackpeer/interface-parity/-/tree/main?ref_type=tags"),
                           ("destination", "/dashboard"), ("session_status", 200)):
            with self.subTest(key=key, value=value):
                for side in ("ce", "forge"):
                    with self.change("journeys", side) as doc:
                        stock = doc["results"][-1]
                        previous = stock[key]
                        if value is None:
                            stock.pop(key)
                        else:
                            stock[key] = value
                gap, = self.measure()
                self.assertFalse(gap["same_navigation"] or gap["ce_passed"] or gap["forge_passed"])
                for side in ("ce", "forge"):
                    with self.change("journeys", side) as doc:
                        doc["results"][-1][key] = previous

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
