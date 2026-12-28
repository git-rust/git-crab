"""F01 source routing. File and component ownership leaves the review queue intact."""
from pathlib import Path
import tempfile
import unittest

import ce_sources as ce
import inventory
import owners


def source(path):
    return ce.source_row(ce.family(path), path, path, 1)


class SourceOwners(unittest.TestCase):
    def check_route(self, row, suite, domain, hint):
        self.assertEqual((row["suite"], row["domain"], row["routing_hint"]), (suite, domain, hint))
        self.assertEqual(inventory.blockers(row), ["needs_disposition"])
        self.assertEqual(row["implementation"], "needs_review")
        self.assertFalse(row["scenario_ids"] or row["required_legs"] or row["exclusion"])

    def test_exact_unit_map_has_no_duplicates_or_shadowed_files(self):
        count = sum(len(names.split()) for groups in owners.RUBY_UNITS.values()
                    for names in groups.values())
        count += sum(len(tasks.split()) for tasks in owners.GITLAB_TASKS.values())
        self.assertEqual(len(owners.FILE_OWNERS), count)
        for path, domain in owners.FILE_OWNERS.items():
            with self.subTest(path=path):
                self.assertNotIn(path.removesuffix(".rb"), owners.SOURCE_OWNERS)
                self.assertEqual(owners.source_component(path), (domain, "ce_file/" + path))

    def test_ruby_declarations_keep_their_source_driver_and_line(self):
        for path, name, line, suite, domain in (
            ("lib/gitlab.rb", "self.version_info", 15, "T05", "W11"),
            ("lib/gitlab/access.rb", "level_encompasses?", 44, "T05", "W01"),
            ("lib/gitlab/externally_stored_field.rb", "mount_external_storage", 17, "T05", "D01"),
            ("app/models/concerns/has_check_constraints.rb", "not_null_check?", 9, "T05", "D02"),
            ("app/models/concerns/deprecated_assignee.rb", "assignee_ids=", 10, "T05", "D06"),
            ("app/graphql/types/base_field.rb", "initialize", 16, "T03", "W11"),
            ("app/workers/container_expiration_policy_worker.rb", "perform", 21, "T05", "W08O"),
        ):
            with self.subTest(path=path):
                key = f"{path}#{name}@1"
                row = ce.source_row("method", key, path, line)
                self.check_route(row, suite, domain, "ce_file/" + path)
                self.assertEqual((row["id"], row["ce_source"]), (key, f"{path}#L{line}"))

    def test_sibling_units_do_not_share_an_owner(self):
        for path, suite, domain in (
            ("lib/gitlab/data_builder/archive_trace.rb", "T05", "W07R"),
            ("lib/gitlab/data_builder/push.rb", "T05", "W03"),
            ("app/models/concerns/milestoneish.rb", "T05", "W04"),
            ("app/models/concerns/featurable.rb", "T05", "W02"),
            ("app/services/security/merge_reports_service.rb", "T05", "W07R"),
            ("app/controllers/jwt_controller.rb", "T02", "W01"),
            ("lib/api/internal/workhorse.rb", "T02", "W11"),
            ("app/helpers/sorting_titles_values_helper.rb", "T05", "W06"),
        ):
            with self.subTest(path=path):
                self.check_route(source(path), suite, domain, "ce_file/" + path)

    def test_component_boundaries_and_general_configuration(self):
        for root, leaf, suite, domain in (
            ("lib/gitlab/config/loader", "yaml.rb", "T05", "W11"),
            ("lib/gitlab/config/entry", "node.rb", "T05", "W07"),
            ("lib/gitlab/reflections", "models/active_record.rb", "T05", "D02"),
            ("lib/gitlab/cleanup", "remote_object_storage.rb", "T05", "D01"),
            ("lib/gitlab/observability", "otel_exporter.rb", "T05", "W10"),
            ("app/models/network", "graph.rb", "T05", "W03"),
            ("app/assets/javascripts/merge_conflicts", "components/inline_conflict_lines.vue", "T04", "W05"),
            ("spec/fixtures/api/schemas/ml", "get_latest_versions.json", "T02", "W08"),
        ):
            with self.subTest(root=root):
                self.check_route(source(root + "/" + leaf), suite, domain, "ce_component/" + root)

    def test_ruby_and_rake_specs_reference_the_exact_unit(self):
        for path, unit, domain in (
            ("spec/lib/gitlab/object_hierarchy_spec.rb", "lib/gitlab/object_hierarchy.rb", "D02"),
            ("spec/workers/merge_worker_spec.rb", "app/workers/merge_worker.rb", "W05"),
            ("spec/policies/base_policy_spec.rb", "app/policies/base_policy.rb", "W01"),
            ("spec/uploaders/content_type_whitelist_spec.rb", "app/uploaders/content_type_whitelist.rb", "W06"),
            ("spec/validators/any_field_validator_spec.rb", "app/validators/any_field_validator.rb", "D02"),
            ("spec/tasks/gitlab/backup_rake_spec.rb", "lib/tasks/gitlab/backup.rake", "D01"),
        ):
            with self.subTest(path=path):
                self.check_route(source(path), "T01", domain, "ce_file/" + unit)
                self.assertEqual(source(path)["ce_source"], path + "#L1")

    def test_direct_and_mirrored_spec_roots(self):
        for root, leaf, routed, domain in (
            ("spec/frontend/vue3migration", "compiler_spec.js", None, "W11"),
            ("spec/frontend/__helpers__/dom_shims", "clipboard.js", None, "W11"),
            ("spec/rubocop/cop/graphql", "authorize_types_spec.rb", None, "W11"),
            ("spec/tooling/graphql/docs", "compiler_spec.rb", None, "W11"),
            ("spec/fixtures/junit", "junit.xml", None, "W07R"),
            ("spec/fixtures/lib/kramdown", "atlassian_document_format/blockquote.json", None, "W06"),
            ("spec/frontend/sidebar/components/assignees", "assignee_title_spec.js",
             "app/assets/javascripts/sidebar/components/assignees", "W04"),
            ("spec/tasks/gitlab/db", "alter_cell_sequences_range_rake_spec.rb", "lib/tasks/gitlab/db", "D02"),
        ):
            with self.subTest(root=root):
                self.check_route(source(root + "/" + leaf), "T01", domain, "ce_component/" + (routed or root))

    def test_new_roots_lookalikes_and_non_specs_still_block(self):
        for path in (
            "lib/gitlab/unseen.rb", "lib/gitlab/access/unseen.rb", "lib/gitlab/identifier.rb.bak",
            "lib/gitlab/config/loader_v2/yaml.rb", "lib/gitlab/data_builder/unseen.rb",
            "app/models/concerns/unseen.rb", "app/helpers/mirror_helper_v2.rb",
            "spec/lib/gitlab/object_hierarchy.rb", "spec/workers/merge_worker_extra_spec.rb",
            "spec/support/helpers/unseen.rb", "spec/fixtures/unknown/junit.xml", "spec/rubocop/cop/unseen.rb",
            "spec/frontend/__helpers__/unknown.js", "spec/tasks/gitlab/unknown_rake_spec.rb",
            "spec/frontend/sidebar/components/unknown/index.js", "app/assets/javascripts/lib/utils/unseen.js",
            "config/feature_flags/development/unseen.yml",
        ):
            with self.subTest(path=path):
                row = source(path)
                self.assertEqual((row["domain"], row["routing_hint"]), ("W11", "unclassified"))
                self.assertEqual(inventory.blockers(row), ["unclassified", "needs_disposition"])

    def test_product_symbol_precedes_shared_infrastructure(self):
        path = "lib/api/helpers.rb"
        self.check_route(source(path), "T02", "W11", "ce_file/" + path)
        row = ce.source_row("method", path + "#find_project@1", path, 1)
        self.check_route(row, "T02", "W02", "project")
        reviewed = inventory.review(source(path), {"domain": "W03"}, {})
        self.check_route(reviewed, "T02", "W03", "reviewed")

    def test_routing_changes_neither_the_denominator_nor_the_verdict(self):
        after = [source(path) for path in (
            "lib/gitlab/access.rb", "app/workers/merge_worker.rb", "spec/fixtures/junit/junit.xml",
            "lib/gitlab/future.rb",
        )]
        before = [dict(row, domain="W11", routing_hint="unclassified") for row in after]
        self.assertEqual(inventory.diff(before, after), dict(
            added=[], removed=[], remapped=[list(inventory.key(r)) for r in after[:3]], excluded=[]))
        with tempfile.TemporaryDirectory() as tmp:
            locks = [inventory.freeze(Path(tmp) / str(i), rows, "a"*40, {})
                     for i, rows in enumerate((before, after, after))]
        self.assertEqual(locks[0]["counts"], locks[1]["counts"])
        self.assertEqual(locks[1], locks[2])
        self.assertEqual(locks[1]["blockers"], {"needs_disposition": 4, "unclassified": 1})
        self.assertEqual(locks[1]["dispositions"], {"needs_review": 4})
        self.assertFalse(locks[1]["approved"])
        self.assertEqual(locks[1]["behavioral_passes"], 0)


if __name__ == "__main__":
    unittest.main()
