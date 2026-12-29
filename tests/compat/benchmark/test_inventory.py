"""Offline regression checks for the benchmark scope compiler."""

import csv
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ce_sources as ce
import inventory as inv
import owners


def export(entries):
    buf = io.StringIO(newline="")
    out = csv.writer(buf, delimiter="\t")
    out.writerow(inv.HEADER)
    for kind, key in entries:
        out.writerow([kind, key, "open", "owner", "HTTP 200", "client", "required"])
    return buf.getvalue().encode()


def probe(key="GET /projects/:id"):
    return inv.contract("rest", key, "lib/api/api.rb#L1", "W02")


class Inventory(unittest.TestCase):
    def test_exact_route_identity(self):
        keys = {("rest", "GET /projects/:id"), ("rest", "GET /tree/*file")}
        self.assertEqual(set(inv.assignments(export(keys), keys)), keys)
        for replacement in ("GET /projects/:name", "GET /projects/*id", "GET /projects/:id/extra"):
            with self.subTest(replacement), self.assertRaises(ValueError):
                inv.assignments(export([("rest", replacement), ("rest", "GET /tree/*file")]), keys)

    def test_duplicate_assignment_and_disappearance(self):
        key = ("rest", "GET /tree/*path")
        for rows in ([key, key], []):
            with self.assertRaises(ValueError):
                inv.assignments(export(rows), {key})

    def test_declarations_include_methods_relations_and_validators(self):
        code = b"class Project\n  has_many :issues\n  validates :title, presence: true\n  def archive!\n  end\nend"
        out = list(ce.declarations("app/models/project.rb", code))
        self.assertEqual([x[0] for x in out], ["relation", "validation", "method"])
        self.assertIn("archive!", out[-1][1])

    def test_ruby_keyword_validation_never_becomes_a_one_letter_field(self):
        code = b"  validates: { length: { maximum: 200 } },\n  validate_request: method(:validate_request!)"
        self.assertEqual(list(ce.declarations("app/graphql/item.rb", code)),
                         [("validation", "validates:", 1), ("validation", "validate_request:", 2)])

    def test_validation_helpers_and_constants_keep_complete_names(self):
        code = (b"validate_no_quick_actions!(args)\nvalidated_url, host = check(url)\n"
                b"validate_service_account\nvalidates_with ::Group::NameValidator\n"
                b"validate unless: :importing? do |note|\nvalidate :visible?")
        self.assertEqual([key for _, key, _ in ce.declarations("app/models/note.rb", code)],
                         ["validate_no_quick_actions!", "validated_url", "validate_service_account",
                          "::Group::NameValidator", "validate", "visible?"])

    def test_relation_helpers_do_not_split_an_identifier(self):
        code = (b"has_many :issues\nbelongs_to(:user)\nhas_one 'owner'\nbelongs_to_key = key\n"
                b"has_many_attached has_one_attached\nbelongs_to_fixed_items :labels")
        self.assertEqual([key for _, key, _ in ce.declarations("app/models/state.rb", code)],
                         ["issues", "user", "owner", "belongs_to_key", "has_many_attached", "labels"])

    def test_incomplete_or_dynamic_calls_keep_lexical_hints(self):
        code = (b"validates(\n :title, presence: true)\nvalidate do |row|\n"
                b"has_many \"#{name}\"\nvalidates :description, length: { maximum: 32 }\n"
                b"validates_presence_of(:heading)\n# validates: a comment")
        self.assertEqual(list(ce.declarations("app/models/state.rb", code)),
                         [("validation", "validates", 1), ("validation", "validate", 3),
                          ("relation", "has_many", 4), ("validation", "description", 5),
                          ("validation", "heading", 6)])

    def test_grape_validation_options_keep_distinct_anchors(self):
        code = b"validates mutually_exclusive: [:a, :b]\nvalidates exactly_one_of: [:c, :d]"
        self.assertEqual([key for _, key, _ in ce.declarations("lib/api/items.rb", code)],
                         ["validates mutually_exclusive:", "validates exactly_one_of:"])

    def test_pathless_grape_declarations_are_individually_addressable(self):
        code = b"""  get do # list
post urgency: :low do
  get do
head do
get ':id', urgency: :low do
put format: :json, requirements: ::API::JSON_FORMAT_SUFFIX_REQUIREMENT do"""
        self.assertEqual(list(ce.declarations("lib/api/items.rb", code)), [
            ("api_route", "get do", 1),
            ("api_route", "post urgency: :low do", 2),
            ("api_route", "get do", 3),
            ("api_route", "head do", 4),
            ("api_route", "get ':id'", 5),
            ("api_route", "put format: :json, requirements: ::API::JSON_FORMAT_SUFFIX_REQUIREMENT do", 6),
        ])
        self.assertFalse(list(ce.declarations("app/services/http.rb", code)))

    def test_pathless_grape_hints_require_the_block_boundary(self):
        code = b"""get double
get domain do
post do_something
delete do; dynamic; end
put feature_category: :thing
patch do |args|
head # do
# get do"""
        self.assertFalse(list(ce.declarations("lib/api/items.rb", code)))

    def test_unknown_flag_is_unresolved(self):
        code = b"name: unseen\ntype: new_kind\ndefault_enabled: false\n"
        self.assertEqual(ce.flag(code)["review"], "unknown_flag")
        self.assertEqual(ce.flag(code.replace(b"new_kind", b"beta"))["default"], False)

    def test_generated_sources_include_nested_paths(self):
        self.assertEqual(ce.family("app/services/groups/nested/transfer_service.rb"), "service")
        self.assertEqual(ce.family("spec/frontend/groups/test_spec.js"), "jest")
        self.assertEqual(ce.family("qa/qa/specs/features/api/issue_spec.rb"), "qa_file")

    def test_declarations_inherit_the_driver_of_their_source(self):
        for path, suite in (
            ("lib/api/branches.rb", "T02"),
            ("app/controllers/teams_controller.rb", "T02"),
            ("app/graphql/types/base_field.rb", "T03"),
            ("lib/gitlab/graphql/pagination/connection.rb", "T03"),
            ("app/controllers/graphql_controller.rb", "T03"),
            ("app/models/thing.rb", "T05"),
        ):
            with self.subTest(path=path):
                data = b"class Example\n  def read!\n  end\nend"
                with patch.object(ce, "blobs", return_value=[(path, data)]):
                    rows = list(ce.discover(None, {path: "a" * 40}, {}, {}))
                self.assertEqual([r["suite"] for r in rows], [suite, suite])
                self.assertEqual(rows[1]["ce_source"], path + "#L2")
                self.assertEqual(rows[1]["id"], path + "#read!@1")

    def test_reviewed_components_resolve_only_unclassified_sources(self):
        for path, area in (
            ("lib/gitlab/graphql/authz/check.rb", "W01"),
            ("lib/gitlab/graphql/loaders/batch.rb", "W11"),
            ("lib/gitlab/checks/push_check.rb", "W03"),
            ("lib/gitlab/config/entry/node.rb", "W07"),
            ("lib/gitlab/slash_commands/base_command.rb", "W10"),
            ("config/authz/permissions/storage/read.yml", "W01"),
            ("lib/banzai/filter/clean.rb", "W06"),
            ("lib/backup/manager.rb", "D01"),
            ("lib/gitlab/sql/fragment.rb", "D02"),
            ("app/assets/javascripts/content_editor/components/menu.vue", "W06"),
        ):
            with self.subTest(path=path):
                row = ce.source_row(ce.family(path), path, path, 1)
                self.assertEqual(row["domain"], area)
                self.assertTrue(row["routing_hint"].startswith("ce_component/"))
                self.assertEqual(inv.blockers(row), ["needs_disposition"])
                self.assertEqual(row["required_legs"], [])
                self.assertEqual(row["scenario_ids"], [])
        path = "lib/gitlab/graphql/loaders/issues.rb"
        specific = ce.source_row("library", path, path, 1)
        self.assertEqual(specific["domain"], "W04")
        self.assertFalse(specific["routing_hint"].startswith("ce_component/"))

    def test_component_spec_mirrors_and_path_boundaries(self):
        for path, area in (
            ("spec/lib/backup/manager_spec.rb", "D01"),
            ("spec/models/remote_mirror_spec.rb", "W03"),
            ("spec/frontend/content_editor/menu_spec.js", "W06"),
            ("spec/lib/gitlab/graphql/authorize/check_spec.rb", "W01"),
        ):
            with self.subTest(path=path):
                row = ce.source_row(ce.family(path), path, path, 1)
                self.assertEqual((row["domain"], row["suite"]), (area, "T01"))
                self.assertEqual(inv.blockers(row), ["needs_disposition"])
        for path in (
            "app/lib/backup/unknown.rb",
            "lib/backup_v2/check.rb",
            "spec/lib/gitlab/graphqlish/authorize_spec.rb",
            "lib/abc.rb",
        ):
            with self.subTest(path=path):
                row = ce.source_row("method", path + "#backup@1", path, 1)
                self.assertIn("unclassified", inv.blockers(row))

    def test_component_roots_have_one_owner_and_allow_explicit_review(self):
        roots = [root for group in owners.SOURCE_COMPONENTS.values() for root in group.split()]
        self.assertEqual(len(roots), len(set(roots)))
        for root, area in owners.SOURCE_OWNERS.items():
            with self.subTest(root=root):
                self.assertEqual(
                    owners.source_component(root + "/item.rb"), (area, "ce_component/" + root)
                )
        path = "lib/gitlab/graphql/authorize/check.rb"
        source = ce.source_row("library", path, path, 1)
        reviewed = inv.review(source, {"domain": "W02"}, {})
        self.assertEqual((reviewed["domain"], reviewed["routing_hint"]), ("W02", "reviewed"))
        self.assertEqual(inv.blockers(reviewed), ["needs_disposition"])
        self.assertEqual(source["domain"], "W01")

    def test_missing_method_and_new_path(self):
        path = "app/models/project.rb"

        def scan(files):
            with patch.object(ce, "blobs", return_value=files.items()):
                return list(ce.discover(None, dict.fromkeys(files, "a" * 40), {}, {}))

        old = scan({path: b"class Project\n  def archive!\n  end\nend"})
        nested = "app/services/groups/nested/move.rb"
        new = scan({path: b"class Project\nend", nested: b"class Move\nend"})
        diff = inv.diff(old, new)
        self.assertEqual(diff["removed"], [["ce_method", path + "#archive!@1"]])
        self.assertEqual(diff["added"], [["ce_service", nested]])

    def test_remap_and_reviewed_exclusion_are_distinct(self):
        row = probe()
        changed = dict(row, domain="W03")
        excluded = dict(row, exclusion={"reason": "EE-only", "evidence": "code#L2"})
        self.assertEqual(inv.diff([row], [changed])["remapped"], [["rest", row["id"]]])
        self.assertEqual(inv.diff([row], [excluded])["excluded"], [["rest", row["id"]]])

    def test_review_cannot_award_passes_or_suppress_missing_input(self):
        for bad in (
            {"implementation": "passed"},
            {"scenario_ids": ["a", "a"]},
            {"roles": [None]},
            {"domain": "W00"},
            {"required_legs": []},
            {"exclusion": {"reason": "EE-only"}},
            {"fixture": " "},
            {"exclusion": {"reason": "EE-only", "evidence": "missing#L4", "review": "#4"}},
        ):
            with self.subTest(bad), self.assertRaises(ValueError):
                inv.review(probe(), bad, {})
        row = inv.review(
            probe(),
            {"exclusion": {"reason": "EE-only", "evidence": "app/example.rb#L1", "review": "#4"}},
            {"app/example.rb": "a" * 40},
        )
        self.assertEqual(inv.blockers(row), [])
        self.assertEqual(
            inv.blockers({**row, "flag": {"review": "unknown_flag"}}), ["unknown_flag"]
        )

    def test_duplicate_inventory_key_blocks_completion(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "scope"
            with self.assertRaises(ValueError):
                inv.freeze(path, [probe(), probe()], "a" * 40, {})
            self.assertFalse((path / "scope.lock.json").exists())

    def test_assignment_metadata_is_not_an_executable_case(self):
        row = {**probe(), "e8_assignment": {"scenario": "group"}}
        self.assertIn("missing_case", inv.blockers(row))
        with tempfile.TemporaryDirectory() as temp:
            lock = inv.freeze(Path(temp) / "scope", [row], "b" * 40, {})
            self.assertEqual(lock["assigned_e8"], {"rest": 1})
            self.assertFalse(lock["approved"])

    def test_repo_inventory_types_and_representative_owners(self):
        base, web = inv.catalogs({})
        self.assertEqual(len(web), 145)
        self.assertEqual(len(base["page_entry"]), 358)
        self.assertEqual(len(base["gap"]), 21)
        self.assertEqual(
            sum(len(rows) for k, rows in base.items() if k not in ("gap", "page_entry")), 4001
        )
        for key, owner in [
            ("GET /projects/:id/remote_mirrors", "W03"),
            ("GET /feature_flags/unleash/:project_id/features", "W10"),
            ("POST /projects/:id/ml/mlflow/artifacts", "W08"),
        ]:
            self.assertEqual(inv.domain("rest", key, {})[0], owner)
        self.assertEqual(inv.domain("graphql_operations", "getPageInfo", {})[0], "W09")

    def test_source_discovery_is_not_a_workflow(self):
        support = ce.source_row("app", "app/assets/builds/.keep", "app/assets/builds/.keep", 1)
        self.assertEqual(inv.blockers(support), [])
        self.assertEqual(support["required_legs"], [])
        method = ce.source_row(
            "method", "app/models/project.rb#archive!", "app/models/project.rb", 3
        )
        self.assertEqual(method["required_legs"], [])
        self.assertIn("needs_disposition", inv.blockers(method))
        self.assertNotIn("missing_case", inv.blockers(method))
        promoted = inv.review(method, {"disposition": "required"}, {})
        self.assertEqual(promoted["required_legs"], probe()["required_legs"])
        self.assertIn("missing_case", inv.blockers(promoted))
        reviewed = {
            "disposition": "support",
            "reason": "Internal helper used only by the fixture",
            "review": "#45",
        }
        self.assertEqual(inv.blockers(inv.review(method, reviewed, {})), [])
        for row, policy in [(probe(), reviewed), (method, {"disposition": "support"})]:
            with self.assertRaises(ValueError):
                inv.review(row, policy, {})

    def test_promoting_a_discovery_requires_a_resolved_owner(self):
        path = "app/lib/xyz.rb"
        source = ce.source_row("method", path + "#zzz@1", path, 1)
        self.assertEqual((source["domain"], source["routing_hint"]), ("W11", "unclassified"))
        plan = dict(
            disposition="required",
            implementation="needs_tests",
            scenario_ids=["example.read"],
            fixture="private-project",
            clients=["rest"],
            roles=["owner"],
            data_states=["populated"],
        )
        with tempfile.TemporaryDirectory() as temp:
            for domain in (None, "W11", "W02"):
                update = plan if domain is None else dict(plan, domain=domain)
                row = inv.review(source, update, {})
                self.assertEqual(source["routing_hint"], "unclassified")
                lock = inv.freeze(Path(temp) / str(domain), [row], "a" * 40, {})
                self.assertEqual(lock["blockers"], {"unclassified": 1} if domain is None else {})
                self.assertIs(lock["approved"], domain is not None)
                self.assertEqual(lock["behavioral_passes"], 0)
                self.assertEqual(row["domain"], domain or "W11")
                self.assertEqual(row["required_legs"], inv.LEGS)

    def test_pinned_routing_leaves_behavior_unresolved(self):
        path = Path(__file__).with_name("ce-19.6.2-routing.jsonl")
        reviews = [json.loads(line) for line in path.read_bytes().splitlines()]
        self.assertEqual(len(reviews), 2339)
        self.assertEqual(len({inv.key(item) for item in reviews}), len(reviews))
        services = {}
        assignments = {}
        for item in reviews:
            kind, key = item.pop("kind"), item.pop("id")
            if kind == "ce_optional_service":
                self.assertEqual(set(item), {"domain"})
                row = ce.source_row("optional_service", key, ce.CONFIG, 1)
                services[key] = item["domain"]
            elif "domain" in item:
                self.assertEqual(set(item), {"domain"})
                self.assertTrue(kind.startswith("ce_"))
                source = key.partition("#")[0]
                row = ce.source_row(kind.removeprefix("ce_"), key, source, 1)
                self.assertEqual(row["routing_hint"], "unclassified", key)
                assignments[kind, key] = item["domain"]
            else:
                self.assertEqual(kind, "ce_feature")
                self.assertEqual(set(item), {"flag_review"})
                row = ce.source_row("feature", key, key, 1)
                row["flag"] = ce.flag(b"# CE\n" * 5 + b"type: undefined\ndefault_enabled: false")
                row["ce_blob"] = item["flag_review"]["ce_blob"]
            reviewed = inv.review(row, item, {key: row.get("ce_blob")})
            self.assertEqual(inv.blockers(reviewed), ["needs_disposition"])
            self.assertFalse(reviewed["scenario_ids"])
        self.assertEqual(len(assignments), 2316)
        self.assertEqual(assignments["ce_cli", "bin/permission"], "W01")
        self.assertEqual(assignments["ce_cli", "bin/gitlab-backup-cli"], "D01")
        self.assertEqual(assignments["ce_feature", "config/feature_flags/beta/decision_log.yml"], "W04")
        self.assertEqual(len(services), 21)
        self.assertEqual(services[ce.CONFIG + "#backup@1"], "D01")
        self.assertEqual(services[ce.CONFIG + "#gitlab_shell@1"], "W03")

    def test_graphql_document_link_checks_the_actual_declaration(self):
        path = "app/assets/javascripts/wikis/graphql/example.query.graphql"
        source = ce.source_row("frontend", path, path, 1)
        source["ce_blob"] = "a" * 40
        link = inv.review(source, {
            "disposition": "linked", "target": ["graphql_operations", "wikiQuery"]
        }, {})
        target = inv.contract("graphql_operations", "wikiQuery", path + "#L3", source["domain"])
        target.update(ce_blob=source["ce_blob"], document_mentions_client=False)
        with tempfile.TemporaryDirectory() as temp:
            def check(name, *rows):
                lock = inv.freeze(Path(temp) / name, rows, "b" * 40, {})
                self.assertFalse(lock["approved"])
                self.assertEqual(lock["behavioral_passes"], 0)
                return lock["blockers"]

            self.assertEqual(check("ok", link, target), {"missing_case": 1, "incomplete_fixture": 1})
            for name, changes in (
                ("path", {"ce_source": "elsewhere.graphql#L3"}),
                ("owner", {"domain": "W01"}),
                ("blob", {"ce_blob": "c" * 40}),
                ("local", {"document_mentions_client": True}),
            ):
                with self.subTest(name):
                    self.assertEqual(check(name, target | changes, link).get("broken_link"), 1)
            other = target | {"id": "secondQuery"}
            self.assertEqual(check("multiple", target, link, other).get("broken_link"), 1)

    def test_pinned_graphql_files_track_distinct_required_operations(self):
        root = Path(__file__).parent
        routing = {inv.key(json.loads(line)) for line in
                   (root / "ce-19.6.2-routing.jsonl").read_bytes().splitlines()}
        rows = (root / "ce-19.6.2-graphql-links.jsonl").read_bytes().splitlines()
        operations = set(inv.catalogs({})[0]["graphql_operations"])
        files, targets = set(), set()
        for line in rows:
            item = json.loads(line, object_pairs_hook=inv.unique)
            kind, path = inv.key(item)
            self.assertNotIn((kind, path), routing)
            self.assertEqual(set(item), {"id", "kind", "disposition", "target"})
            self.assertEqual(item["disposition"], "linked")
            self.assertTrue(path.endswith(".graphql"))
            self.assertEqual(kind, "ce_" + ce.family(path))
            family, name = item["target"]
            self.assertEqual(family, "graphql_operations")
            self.assertIn(name, operations)
            owner, hint = inv.domain(family, name, {name: path})
            target = inv.contract(family, name, path + "#L1", owner, hint=hint)
            source = ce.source_row(ce.family(path), path, path, 1)
            self.assertEqual(source["domain"], target["domain"], path)
            self.assertEqual(target["disposition"], "required")
            self.assertEqual(target["required_legs"], inv.LEGS)
            files.add(path)
            targets.add(name)
        self.assertEqual((len(rows), len(files), len(targets)), (446, 446, 446))

    def test_link_must_target_an_existing_required_contract(self):
        row = ce.source_row("model", "app/models/project.rb", "app/models/project.rb", 1)
        linked = inv.review(row, {"disposition": "linked", "target": ["rest", probe()["id"]]}, {})
        self.assertEqual(linked["required_legs"], [])
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            self.assertEqual(
                inv.freeze(path / "none", [linked], "a" * 40, {})["blockers"]["broken_link"], 1
            )
            self.assertNotIn(
                "broken_link", inv.freeze(path / "ok", [linked, probe()], "a" * 40, {})["blockers"]
            )

    def test_review_uses_runner_and_oci_owners(self):
        for owner, key, expected in (
            ("W07", "GET /projects/:id/jobs", "W07R"),
            ("W08", "GET /registry/repositories/:id/tags", "W08O"),
        ):
            row = inv.contract("rest", key, "lib/api/api.rb#L4", owner)
            self.assertEqual(row["domain"], expected)
            self.assertEqual(inv.review(probe(), {"domain": expected}, {})["domain"], expected)
        self.assertEqual(
            inv.contract("rest", "GET /packages/npm", "lib/api/api.rb#L4", "W08")["domain"], "W08"
        )

    def test_flag_review_requires_pinned_evidence(self):
        path = "config/feature_flags/undefined/example.yml"
        row = ce.source_row("feature", path, path, 1)
        row.update(
            ce_blob="a" * 40,
            flag=ce.flag(b"name: example\ntype: undefined\ndefault_enabled: false\n"),
        )
        note = {
            "review": "#42",
            "evidence": path + "#L2",
            "reason": "Pinned example has no declared stage",
            "ce_blob": "a" * 40,
        }
        self.assertIn("unknown_flag", inv.blockers(row))
        reviewed = inv.review(row, {"flag_review": note}, {path: "a" * 40})
        self.assertNotIn("unknown_flag", inv.blockers(reviewed))
        self.assertIn("needs_disposition", inv.blockers(reviewed))
        for bad in (
            {"review": ""},
            {"evidence": path + "#L9"},
            {"reason": ""},
            {"ce_blob": "b" * 40},
        ):
            with self.assertRaises(ValueError):
                inv.review(row, {"flag_review": note | bad}, {path: "a" * 40})

    def test_previous_run_requires_the_reference_pin(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "old"
            lock = inv.freeze(path, [probe()], "a" * 40, {})
            for bad in (
                {"ce_sha": "a" * 40},
                {"ce_version": "0.0.0"},
                {"gitcrab_sha": "main"},
                {"format_version": True},
            ):
                with self.subTest(bad), self.assertRaises(ValueError):
                    (path / "scope.lock.json").write_bytes(inv.dumps(lock | bad))
                    list(inv.previous(path))

    def test_inventory_never_awards_a_pass(self):
        row = probe()
        self.assertIn("missing_case", inv.blockers(row))
        self.assertIn("unclassified", inv.blockers(dict(row, routing_hint="unclassified")))
        complete = dict(
            row,
            scenario_ids=["group.read"],
            roles=["member"],
            clients=["REST"],
            fixture="tiny",
            data_states=["private"],
        )
        self.assertEqual(inv.blockers(complete), [])
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            before = inv.freeze(path / "a", [complete], "a" * 40, {"plan": "1" * 64})
            after = inv.freeze(path / "b", [complete], "a" * 40, {"plan": "1" * 64})
            self.assertEqual(before, after)
            self.assertTrue(before["approved"])
            self.assertEqual(before["behavioral_passes"], 0)
            for name in ("inventory.jsonl", "scope.lock.json"):
                self.assertEqual((path / "a" / name).read_bytes(), (path / "b" / name).read_bytes())
            self.assertEqual(
                before["plan_sha256"],
                hashlib.sha256((path / "a/inventory.jsonl").read_bytes()).hexdigest(),
            )

    def test_incomplete_plan_and_tampering(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "scope"
            lock = inv.freeze(target, [probe()], "b" * 40, {})
            self.assertFalse(lock["approved"])
            self.assertEqual(lock["behavioral_passes"], 0)
            self.assertEqual(list(inv.previous(target)), [probe()])
            with self.assertRaises(FileExistsError):
                inv.freeze(target, [probe()], "b" * 40, {})
            payload = target / "inventory.jsonl"
            payload.write_text(json.dumps(dict(probe(), domain="W04")) + "\n")
            with self.assertRaises(ValueError):
                list(inv.previous(target))


if __name__ == "__main__":
    unittest.main()
