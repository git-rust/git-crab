"""Regenerate the REST catalog from the current router and the pinned CE fixture."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


class RouteInventory(unittest.TestCase):
    def test_resource_event_feeds(self):
        with tempfile.TemporaryDirectory() as work:
            catalog = Path(work) / "catalog.json"
            subprocess.run(
                [sys.executable, "tests/compat/route_inventory.py",
                 "tests/fixtures/ce-19.6.2/ce-19.6.2-registered-routes.json",
                 "--forge", ".", "--catalog", catalog],
                cwd=ROOT, check=True, stdout=subprocess.DEVNULL,
            )
            data = json.loads(catalog.read_text())
        matches = {(r["method"], r["template"]) for r in data["routes"]
                   if r["forge_signature"] == "match"}
        for method in ("GET", "PUT", "DELETE"):
            self.assertIn((method, "/projects/:/issues/:/discussions/:/notes/:"), matches)
        drafts = "/projects/:/merge_requests/:/draft_notes"
        self.assertIn(("POST", drafts + "/bulk_publish"), matches)
        self.assertIn(("PUT", drafts + "/:/publish"), matches)
        feeds = {"issues": ("label", "milestone"),
                 "merge_requests": ("label", "milestone", "state")}
        for segment, kinds in feeds.items():
            for kind in kinds:
                path = f"/projects/:/{segment}/:/resource_{kind}_events"
                self.assertIn(("GET", path), matches)
                self.assertIn(("GET", path + "/:"), matches)


if __name__ == "__main__":
    unittest.main()
