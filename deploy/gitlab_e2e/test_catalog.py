"""Offline checks for the original CE examples, including mixed-profile files."""
from collections import Counter
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

if __package__:
    from . import catalog
else:
    import catalog


class Catalog(unittest.TestCase):
    def test_exact_pinned_examples(self):
        rows = catalog.catalog()
        self.assertEqual([row["id"] for row in rows], json.loads(catalog.IDS.read_bytes())["qa"])
        self.assertEqual(Counter(row["profile"] for row in rows), {
            "ordinary": 296, "pending": 4, "smtp": 7, "webhooks": 10,
            "migrations": 15, "gitaly": 7, "repository_storage": 5, "registry": 7,
            "integrations": 5, "identity": 3, "webide": 3, "metrics": 3,
            "pages": 1, "service_ping_disabled": 1, "geo": 1,
        })
        for row in rows:
            self.assertEqual(set(row), {"id", "title", "path", "category", "profile",
                                        "services", "scenario", "reason"})
            self.assertTrue(row["title"].strip())
            self.assertEqual(row["path"], row["id"].partition("[")[0][2:])
            self.assertEqual(row["category"], "api" if "/api/" in row["path"] else "browser")
            self.assertIsInstance(row["services"], list)
            self.assertEqual(len(row["services"]), len(set(row["services"])))
        self.assertEqual(Counter(row["profile"] for row in rows if not row["reason"]), {
            "ordinary": 256, "pending": 4, "smtp": 7, "webhooks": 10, "migrations": 15,
            "service_ping_disabled": 1, "metrics": 3, "repository_storage": 3,
        })

    def test_repository_storage_only_requires_praefect_for_cluster_moves(self):
        rows = [row for row in catalog.catalog() if row["profile"] == "repository_storage"]
        self.assertEqual({row["id"] for row in rows if not row["reason"]}, {
            "./qa/specs/features/api/12_systems/gitaly/changing_repository_storage_spec.rb[1:1:1:1:1]",
            "./qa/specs/features/api/3_create/snippet/snippet_repository_storage_move_spec.rb[1:1:1]",
            "./qa/specs/features/browser_ui/3_create/repository/move_project_create_fork_spec.rb[1:1:1]",
        })
        for row in rows:
            self.assertEqual(row["scenario"], "Test::Instance::RepositoryStorage")
            services = ["gitaly", "secondary_storage"]
            if row["reason"]:
                self.assertIn("Praefect", row["reason"])
                services.append("praefect")
            self.assertEqual(row["services"], services)

    def test_only_concrete_service_requirements_block_ordinary_examples(self):
        blockers = {
            "gdk_cells": "cell", "oauth_consumer": "OAuth", "praefect": "Praefect",
            "gcloud": "Google Cloud", "jenkins": "Jenkins", "external_gitlab": "GitLab.com",
            "docker_executor": "Docker socket", "instance_runner": "instance runner",
        }
        for row in catalog.catalog():
            if row["profile"] != "ordinary":
                continue
            reason = next((message for name, message in blockers.items() if name in row["services"]), None)
            if reason:
                self.assertIn(reason, row["reason"], row["id"])
            else:
                self.assertEqual(row["reason"], "", row["id"])

    def test_local_only_gates_are_submitted_to_rspec(self):
        pending = [row for row in catalog.catalog() if row["profile"] == "pending"]
        self.assertCountEqual([Path(row["path"]).name for row in pending], [
            "rate_limits_spec.rb", "pull_container_registry_image_spec.rb",
            "gitlab_migration_large_project_spec.rb", "import_large_github_repo_spec.rb",
        ])
        self.assertFalse(any(row["reason"] or "runner" in row["services"] for row in pending))

    def test_scenarios_within_one_file(self):
        rows = catalog.catalog()

        def scenario(suffix):
            (row,) = [row for row in rows if row["id"].endswith(suffix)]
            return row["scenario"]

        self.assertEqual(scenario("/register_spec.rb[1:1:1]"), "Test::Integration::LDAPNoTLS")
        self.assertEqual(scenario("/register_spec.rb[1:2:2:1]"), "Test::Instance::All")
        self.assertEqual(scenario("/pypi_repository_spec.rb[1:1:1:1]"), "Test::Instance::All")
        self.assertEqual(scenario("/pypi_repository_spec.rb[1:1:2:1]"), "QA::EE::Scenario::Test::Geo")
        self.assertEqual(scenario("/container_registry_spec.rb[1:1:1:1:1]"), "Test::Integration::Registry")
        self.assertEqual(scenario("/container_registry_spec.rb[1:1:2:1]"), "Test::Integration::RegistryTLS")
        self.assertEqual(scenario("/gitlab_migration_user_contribution_reassignment_spec.rb[1:1:1:1]"),
                         "Test::Integration::ImportWithSMTP")
        self.assertEqual(scenario("/gitlab_migration_large_project_spec.rb[1:1:1]"), "Test::Instance::All")

    def test_privileged_runner_only_on_factory_examples(self):
        cases = catalog.catalog()
        for name, indexes in {
            "webhook_events": ["1:1:8"],
            "helm_registry": ["1:1:1:1"],
            "npm_group_level": ["1:1:1:1"],
            "prevent_duplicate_mr_pipelines": [],
            "register_group_runner": ["1:1:1"],
        }.items():
            rows = [row for row in cases if row["path"].endswith(f"/{name}_spec.rb")]
            self.assertTrue(rows)
            self.assertEqual([row["id"].split("[")[1][:-1] for row in rows
                              if "privileged_runner" in row["services"]], indexes)
        self.assertEqual(sum("privileged_runner" in row["services"] for row in cases), 86)
        self.assertEqual(sum("docker_executor" in row["services"] for row in cases), 35)
        self.assertFalse(any("docker_executor" in row["services"] and not row["reason"] for row in cases))
        self.assertEqual(Counter(row["profile"] for row in cases
                                 if "privileged_runner" in row["services"] and not row["reason"]),
                         {"ordinary": 48, "smtp": 2, "webhooks": 1})
        self.assertTrue(all("runner" in row["services"] for row in cases
                            if "privileged_runner" in row["services"]))

    def test_drift_fails_before_planning(self):
        with tempfile.TemporaryDirectory() as tmp:
            test_file = Path(tmp) / "changed.json"
            ids = json.loads(catalog.IDS.read_bytes())["qa"]
            test_file.write_text(json.dumps({"qa": [*ids[:-1], ids[-1] + "0"]}))
            with patch.object(catalog, "IDS", test_file), self.assertRaises(ValueError):
                catalog.catalog()
            rows = json.loads(catalog.DECLARATIONS.read_bytes())
            for changed in (rows[:-1], [*rows, rows[0]], [*rows[:-1], rows[0]]):
                test_file.write_text(json.dumps(changed))
                with patch.object(catalog, "DECLARATIONS", test_file), self.assertRaises(ValueError):
                    catalog.catalog()
