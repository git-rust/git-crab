"""Regenerate the REST catalog from the current router and the pinned CE fixture."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import route_inventory as inventory

ROOT = Path(__file__).resolve().parents[2]


class RouteInventory(unittest.TestCase):
    def test_candidates_require_the_correct_method_and_full_prefix(self):
        scope = "/projects/:/jobs/artifacts/"
        signature = ("GET", scope + ":/raw/*")
        forge = {("GET", scope + "*")}
        self.assertEqual(inventory.candidate(signature, forge, {})["kind"], "artifact_ref")
        for other in (("PUT", signature[1]), ("GET", scope + ":/keep"),
                      ("GET", "/projects/:/jobs/:/artifacts/*")):
            self.assertIsNone(inventory.candidate(other, forge, {}))
        self.assertIsNone(inventory.candidate(signature, forge | {signature}, {}))
        path = "/projects/:/repository/files/:"
        self.assertEqual(inventory.candidate(("HEAD", path), {("GET", path)}, {})["kind"], "implicit_head")
        self.assertIsNone(inventory.candidate(("HEAD", path), {("POST", path)}, {}))
        update = ("PUT", "/projects/:/integrations/unknown")
        self.assertIsNone(inventory.candidate(update, {("PUT", "/projects/:/integrations/:")}, {"jira": {}}))

    def test_an_alias_requires_both_routes_with_the_same_method(self):
        source = {"version": "19.6.2", "release": "CE", "routes": [["GET", "/projects/:id/(-/)search"]]}
        forms = {("GET", "/projects/:/search"), ("POST", "/projects/:/-/search")}
        with patch.object(inventory, "forge_routes", return_value=forms):
            self.assertEqual(inventory.route_sets(source, ROOT)[2:], (set(), set()))
            forms.add(("GET", "/projects/:/-/search"))
            _, _, common, aliases = inventory.route_sets(source, ROOT)
            self.assertEqual(common, {("GET", "/projects/:/(-/)search")})
            self.assertEqual(aliases, {route for route in forms if route[0] == "GET"})

    def test_evidence_is_revision_bound_and_unique(self):
        row = {"method": "HEAD", "template": "/projects/:/repository/files/:"}
        observations = {"ce_revision": inventory.CE_REVISION, "forge_revision": "a" * 40, "cases": [row, row]}
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "paired.json"
            path.write_text(json.dumps(observations))
            for sha, dirty in [("b" * 40, False), ("a" * 40, True)]:
                with self.assertRaisesRegex(ValueError, "clean revisions"):
                    inventory.apply_observations([row.copy()], path, sha, dirty)
            with self.assertRaisesRegex(ValueError, "repeated"):
                inventory.apply_observations([row.copy()], path, "a" * 40, False)

    def test_route_shape_does_not_grant_behavioral_credit(self):
        case = {"method": "PUT", "template": "/projects/:/integrations/jira", "case": "jira"}
        observed = {"status": 200, "response": {"active": True}, "headers": {"type": "json"},
                    "denied": 403, "persisted": True}
        result = dict(case, ce=observed, forge=dict(observed))
        self.assertEqual(inventory.behavior(result), "verified")
        for key, invalid in [("headers", {}), ("headers", {"type": None}), ("persisted", None),
                             ("response", None), ("denied", False), ("status", "200")]:
            with self.subTest(key=key):
                incomplete = observed | {key: invalid}
                self.assertEqual(inventory.behavior(case | {"ce": incomplete, "forge": incomplete}), "untested")
        result["forge"]["persisted"] = False
        self.assertEqual(inventory.behavior(result), "divergent")
        result["forge"] = {}
        self.assertEqual(inventory.behavior(result), "untested")

    def test_catalog_distinguishes_integration_scopes_and_exact_resource_routes(self):
        with tempfile.TemporaryDirectory() as work:
            catalog = Path(work) / "catalog.json"
            subprocess.run(
                [sys.executable, "tests/compat/route_inventory.py",
                 "tests/fixtures/ce-19.6.2/ce-19.6.2-registered-routes.json",
                 "--forge", ".", "--catalog", catalog],
                cwd=ROOT, check=True, stdout=subprocess.DEVNULL,
            )
            data = json.loads(catalog.read_text())
        self.assertEqual(data["totals"]["behavior"]["untested"], len(data["routes"]))
        self.assertEqual(sum(data["totals"]["behavior"].values()), len(data["routes"]))
        integrations = {row["template"]: row["candidate"]["scope_allowed"] for row in data["routes"]
                        if row["candidate"] and row["candidate"]["kind"] == "integration_slug"}
        blocked = {"apple-app-store", "google-play", "jenkins"}
        self.assertEqual({path for path, allowed in integrations.items() if not allowed},
                         {f"/groups/:/integrations/{slug}" for slug in blocked})
        for slug in blocked:
            self.assertTrue(integrations[f"/projects/:/integrations/{slug}"])
            self.assertTrue(integrations[f"/projects/:/services/{slug}"])
        self.assertTrue(integrations["/groups/:/integrations/mattermost"])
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
