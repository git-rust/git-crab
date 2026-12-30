"""Check complete and partial T02 group/project source links at the F01 and R01 boundaries."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ce_sources as ce
import inventory
import ledger
import publication
import rest
import rest_declarations as declarations
import scope_table


def source_files():
    return {path: dict(ce.source_row("api", path, path, 1), ce_blob=blob)
            for path, (blob, *_) in ce.RESOURCE_LOOPS.items()}


def target(name, domain):
    row = inventory.contract("rest", name, "lib/api/api.rb#L4", domain)
    return dict(row, ce_blob=ce.MOUNT_BLOB, route_catalog=rest.CAPTURE, matrix_id=inventory.normalize(name))


class ResourcePairs(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source, self.targets = next(ce.resource_pairs())
        self.linked = inventory.review(self.source, dict(disposition="linked", targets=self.targets), {})
        self.file = source_files()["lib/api/access_requests.rb"]
        self.group, self.project = (target(name, "W02") for _, name in self.targets)

    def freeze(self, *rows):
        root = self.home / str(len(list(self.home.iterdir())))
        return inventory.freeze(root, list(rows), "b"*40, {"e8-plan.tsv": inventory.PLAN})

    def test_paired_register_keeps_two_missing_cases_and_zero_passes(self):
        rows = [self.file, self.group, self.project, self.linked]
        for order in (rows, reversed(rows)):
            result = self.freeze(*order)
            self.assertEqual(result["blockers"], dict(needs_disposition=1, missing_case=2, incomplete_fixture=2))
            self.assertEqual(result["behavioral_passes"], 0)
            self.assertIs(result["approved"], False)
            self.assertEqual(result["dispositions"]["linked"], 1)

    def test_all_reviewed_keys_have_two_distinct_literal_siblings(self):
        pairs = list(ce.resource_pairs())
        self.assertEqual(len(pairs), 17)
        self.assertEqual(len({k for _, targets in pairs for _, k in targets}), 34)
        self.assertEqual({source["domain"] for source, _ in pairs}, {"W01", "W02"})
        for source, targets in pairs:
            row = inventory.review(source, dict(disposition="linked", targets=targets), {})
            self.assertEqual(inventory.link_targets(row), targets)
            self.assertEqual(inventory.route_uses([row]), {tuple(k): 1 for k in targets})

    def test_no_single_reversed_duplicated_or_renamed_sibling(self):
        group, project = self.targets
        for change in (dict(target=group), dict(targets=[group]), dict(targets=[project, group]),
                       dict(targets=[group, group]), dict(targets=self.targets, target=group),
                       dict(targets=[group, ["rest", project[1].replace(":id", ":path")]]),
                       dict(targets=[group, ["rest", project[1].replace("GET", "POST")]])):
            with self.subTest(change=change), self.assertRaises(ValueError):
                inventory.review(self.source, dict(disposition="linked", **change), {})

    def test_groups_outside_known_lines_refused(self):
        for change in (dict(kind="ce_api"), dict(id=self.source["id"].replace("@1", "@2")),
                       dict(ce_source=self.source["ce_source"]+"0"), dict(domain="W11"),
                       dict(suite="T01"), dict(scenario_ids=["unrelated"])):
            with self.subTest(change=change), self.assertRaises(ValueError):
                inventory.link_targets(self.linked | change)

    def test_absent_catalog_member_or_source_file_blocks(self):
        for rows in ([self.file, self.group], [self.group, self.project],
                     [self.group, self.project, dict(self.file, ce_blob="d"*40)]):
            self.assertEqual(self.freeze(*rows, self.linked)["blockers"]["broken_link"], 1)

    def test_changed_domain_mount_or_legs_blocks(self):
        for change in (dict(domain="W01"), dict(suite="T04"), dict(ce_blob="9"*40),
                       dict(ce_source="other#L4"), dict(required_legs=["A"]), dict(matrix_id="other"),
                       dict(route_catalog="untrusted"), dict(exclusion={}), dict(disposition="needs_review")):
            with self.subTest(change=change):
                result = self.freeze(self.file, self.group, self.project | change, self.linked)
                self.assertEqual(result["blockers"]["broken_link"], 1)

    def test_duplicate_shape_or_competing_declaration_blocks(self):
        other = dict(self.source, id="another", disposition="linked", target=self.targets[1])
        alias = target(self.project["id"].replace(":id", ":name"), "W02")
        for extra in (other, alias):
            result = self.freeze(self.group, self.project, self.linked, self.file, extra)
            self.assertEqual(result["blockers"]["broken_link"], 1)

    def test_report_exports_only_two_aliases_for_nonvoting_source(self):
        expected = " ".join(publication.alias(target) for target in self.targets)
        self.assertEqual(scope_table.nonvoting(self.linked), ("linked", expected, "", ""))

    def test_scope_table_rechecks_cross_domain_even_if_inputs_rehashed(self):
        case = dict(case_id="owner", role="owner", data_state="seed", config="seed", domain="W02",
                    driver="contract", client="http", legs=list(ledger.LEGS), steps=[dict(id="read", kind="read")])
        active = dict(self.group, fixture="seed", roles=["owner"], clients=["http"], data_states=["seed"],
                      scenario_ids=["owner"])
        profile = self.home/"profile.json"
        profile.write_bytes(ledger.encode([case]))
        with patch.object(inventory, "EXPECTED", {"rest": (2, 0, "T02")}):
            for i, domain in enumerate(("W02", "W01")):
                scope = self.home/f"scope-{i}"
                rows = [self.linked, self.file, active, dict(self.project, domain=domain)]
                inventory.freeze(scope, rows, "b"*40, {"e8-plan.tsv": inventory.PLAN})
                args = (scope, ledger.digest((scope/"scope.lock.json").read_bytes()), profile,
                        ledger.digest(profile.read_bytes()))
                if i == 0:
                    summary = ledger.decode(scope_table.rebuild(*args)["scope-summary.json"])
                    self.assertEqual(summary["bindings"], 1)
                    self.assertEqual(summary["steps"], 6)
                else:
                    with self.assertRaisesRegex(ValueError, "wrong REST resource pair"):
                        scope_table.rebuild(*args)

    def test_cli_refuses_changed_mount_before_linking(self):
        with (patch.object(rest, "git_blob", return_value=b"other"),
              self.assertRaisesRegex(ValueError, "different v4 registry")):
            declarations.resource_pairs(None, source_files(), {}, {}, set())

    def test_no_caller_can_change_the_reviewed_targets(self):
        other = deepcopy(self.targets)
        other[1][1] = self.targets[1][1].replace("projects", "groups")
        with self.assertRaises(ValueError):
            inventory.link_targets(dict(self.linked, targets=other))
        self.assertEqual(inventory.link_targets(self.linked), self.targets)
