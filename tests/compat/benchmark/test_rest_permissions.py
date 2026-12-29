"""Granular permission definitions need one registered, reviewed route and no competing use."""

from copy import deepcopy
import unittest
from unittest.mock import patch

import ce_sources
import inventory
import ledger
import rest
import rest_declarations as routes
import rest_permissions as permissions

PATH = "lib/api/project_job_token_scope.rb"
OWNER = "API::ProjectJobTokenScope"
ROUTE = "GET /projects/:id/job_token_scope"
SYMBOL = "read_job_token_scope"
RAW = "config/authz/permissions/job_token_scope/read.yml"
GROUP = "config/authz/permission_groups/assignable_permissions/system_access/job_token_scope/read.yml"
LOADER = "lib/authz/permission.rb"
NAME = PATH + "#get ':id/job_token_scope'@1"
DEFINITION = b"---\nname: read_job_token_scope\ndescription: Grants access to job token scope\n"
ASSIGNABLE = DEFINITION + b"boundaries:\n  - project\navailable_for:\n  - granular_access_token\npermissions:\n  - read_job_token_scope\n"


def ident(name, line=4):
    return ["@ident", name, [line, 0]]


def symbol(name):
    return ["symbol_literal", ["symbol", ident(name)]]


def option(label, value):
    return ["assoc_new", ["@label", label + ":", [4, 0]], symbol(value)]


def setting():
    options = [option("permissions", SYMBOL), option("boundary_type", "project")]
    return ["command", ident("route_setting"), ["args_add_block", [symbol("authorization"),
                                                                 ["bare_assoc_hash", options]], False]]


def block(name, arg, line, *body):
    command = ["command", ident(name, line), ["args_add_block", [arg], False]]
    return ["method_add_block", command, ["do_block", None, ["bodystmt", list(body), None, None, None]]]


def route():
    return block("get", ["string_literal", ["string_content", ["@tstring_content", ":id/job_token_scope", [5, 6]]]], 5)


def tree(*body):
    base = ["const_path_ref", ["top_const_ref", ["@const", "API", [2, 0]]], ["@const", "Base", [2, 0]]]
    resource = block("resource", symbol("projects"), 3, *body)
    cls = ["class", ["const_ref", ["@const", "ProjectJobTokenScope", [2, 0]]], base,
           ["bodystmt", [resource], None, None, None]]
    module = ["module", ["const_ref", ["@const", "API", [1, 0]]], ["bodystmt", [cls], None, None, None]]
    return ["program", [module]]


class PermissionLinks(unittest.TestCase):
    def setUp(self):
        self.blobs = {LOADER: b"loader", RAW: DEFINITION, GROUP: ASSIGNABLE, PATH: b"route_setting :authorization, permissions: :read_job_token_scope"}
        self.sources = {p: dict(ce_sources.source_row("authorization", p, p, 1), ce_blob=routes.blob_id(self.blobs[p]))
                        for p in (RAW, GROUP)}
        self.files = {PATH: dict(ce_sources.source_row("api", PATH, PATH, 1), ce_blob=routes.blob_id(self.blobs[PATH]))}
        original = ce_sources.source_row("api_route", NAME, PATH, 5)
        self.originals = {NAME: original}
        self.routes = {NAME: inventory.review(original, dict(disposition="linked", target=["rest", ROUTE]), {})}
        self.reviewed = {("ce_api_route", NAME)}
        self.targets = {ROUTE: dict(original, kind="rest", id=ROUTE, disposition="required",
                                    ce_blob="b"*40, ce_source=routes.MOUNT+"#L4", route_catalog=rest.CAPTURE,
                                    required_legs=list(ledger.LEGS))}
        self.trees = {PATH: tree(setting(), route())}
        self.mounts = {OWNER: [300]}

    def propose(self):
        entries = {p: routes.blob_id(b) for p, b in self.blobs.items()}

        def read(repo, paths):
            return ((p, self.blobs[p]) for p in paths)

        with (patch.object(permissions, "PINS", {LOADER: routes.blob_id(b"loader")}),
              patch.object(ce_sources, "tree", return_value=entries),
              patch.object(ce_sources, "blobs", side_effect=read),
              patch.object(ce_sources, "discover", return_value=self.originals.values()),
              patch.object(rest, "git_blob", return_value=b""),
              patch.object(routes, "mounts", return_value=self.mounts),
              patch.object(routes, "nested_mounts", return_value={}),
              patch.object(permissions.ruby_sources, "trees", return_value=self.trees.items())):
            return permissions.propose(None, self.sources, self.files, self.routes, self.targets, self.reviewed)

    def test_exact_paired_review_preserves_sources_and_all_six_target_legs(self):
        rows = self.sources, self.files, self.routes, self.targets, self.reviewed
        before = deepcopy(rows)
        patches, evidence, skipped = self.propose()
        self.assertEqual(before, rows)
        self.assertEqual(patches, [dict(kind="ce_authorization", id=p, disposition="linked", target=["rest", ROUTE])
                                   for p in (RAW, GROUP)])
        self.assertFalse(skipped)
        for anchor in evidence:
            self.assertTrue(anchor["source_only"])
            self.assertEqual((anchor["permission"], anchor["boundary"], anchor["setting_line"]), (SYMBOL, "project", 4))
            self.assertEqual(anchor["declaration"]["id"], NAME)
            self.assertEqual(anchor["declaration"]["line"], 5)
            self.assertEqual(anchor["declaration"]["mounts"], [300])
            self.assertEqual(anchor["ce_blob"], self.sources[anchor["id"]]["ce_blob"])

    def test_duplicate_keys_aliases_flags_and_multiple_scopes_do_not_form_a_pair(self):
        for suffix in (b"name: extra\n", b"assignable_when: true\n", b"deprecated: true\n",
                       b"---\n", b"  - another\n", b"  - *other\n", b"conditionally_enables: write\n"):
            for path, text in ((RAW, DEFINITION), (GROUP, ASSIGNABLE)):
                self.blobs[path] = text + suffix
                self.sources[path]["ce_blob"] = routes.blob_id(self.blobs[path])
                self.assertFalse(self.propose()[0])
                self.blobs[path] = text
                self.sources[path]["ce_blob"] = routes.blob_id(text)

    def test_changed_consumer_boundary_symbol_or_path_leaves_both_open(self):
        for old, new in ((b"project", b"group"), (b"granular_access_token", b"other"),
                         (b"read_job_token_scope", b"read_project"), (b" - project", b" - project\n  - group")):
            self.blobs[GROUP] = ASSIGNABLE.replace(old, new)
            self.sources[GROUP]["ce_blob"] = routes.blob_id(self.blobs[GROUP])
            self.assertFalse(self.propose()[0])
        other = GROUP.replace("/read.yml", "/show.yml")
        self.blobs.pop(GROUP)
        self.sources.pop(GROUP)
        self.blobs[other] = ASSIGNABLE
        self.sources[other] = dict(ce_sources.source_row("authorization", other, other, 1), ce_blob=routes.blob_id(ASSIGNABLE))
        self.assertFalse(self.propose()[0])

    def test_duplicate_or_conditional_setting_and_intervening_statements_are_not_evidence(self):
        for body in ((setting(), setting(), route()), (setting(), ["vcall", ident("other")], route()),
                     (["if", [], [setting()], None], route()), (setting(), block("helpers", symbol("other"), 5, route())),
                     (setting(), block("get", symbol("other"), 6))):
            self.trees[PATH] = tree(*body)
            self.assertFalse(self.propose()[0])

    def test_literal_metadata_is_required_without_additional_authorization_options(self):
        for value in (["vcall", ident(SYMBOL)], ["array", [symbol(SYMBOL)]], symbol("other")):
            node = setting()
            node[2][1][1][1][0][2] = value
            self.trees[PATH] = tree(node, route())
            self.assertFalse(self.propose()[0])
        node = setting()
        node[2][1][1][1].append(option("skip_granular_token_authorization", "other"))
        self.trees[PATH] = tree(node, route())
        self.assertFalse(self.propose()[0])

    def test_other_ruby_uses_and_config_references_block_even_an_unregistered_consumer(self):
        for path in ("app/graphql/types/item.rb", "lib/tasks/extra.rake", "app/services/direct.rb",
                     "config/authz/roles/extra.yml", "config/authz/permissions/other/read.yml"):
            self.blobs[path] = b"permissions: [READ_JOB_TOKEN_SCOPE]"
            if path.startswith("config/"):
                self.sources[path] = dict(ce_sources.source_row("authorization", path, path, 1),
                                          ce_blob=routes.blob_id(self.blobs[path]))
            self.assertFalse(self.propose()[0])
            self.blobs.pop(path)
            self.sources.pop(path, None)

    def test_reserves_both_files_if_either_already_has_an_owner_or_prior_decision(self):
        for path in (RAW, GROUP):
            key = ("ce_authorization", path)
            self.reviewed.add(key)
            self.assertFalse(self.propose()[0])
            self.reviewed.remove(key)
            source = self.sources[path]
            for change in (dict(domain="W11"), dict(routing_hint="unclassified"), dict(suite="T02"),
                           dict(ce_source=path+"#L2"), dict(scenario_ids=["case"]), dict(exclusion={})):
                self.sources[path] = source | change
                self.assertFalse(self.propose()[0])
            self.sources[path] = source

    def test_unreviewed_retargeted_or_reopened_handler_cannot_be_used(self):
        original = self.routes[NAME]
        for update in (dict(target=["rest", "GET /other"]), dict(domain="W11"), dict(ce_source=PATH+"#L7")):
            self.routes[NAME] = original | update
            self.assertFalse(self.propose()[0])
        self.routes[NAME] = original
        self.reviewed.clear()
        self.assertFalse(self.propose()[0])
        self.reviewed.add(("ce_api_route", NAME))
        self.mounts[OWNER].append(309)
        self.assertFalse(self.propose()[0])
        self.mounts[OWNER].pop()
        self.trees["lib/api/shared.rb"] = tree()
        self.files["lib/api/shared.rb"] = {"ce_blob": routes.blob_id(b"")}
        self.blobs["lib/api/shared.rb"] = b""
        self.assertFalse(self.propose()[0])

    def test_invalid_or_shared_required_route_stays_open(self):
        target = self.targets[ROUTE]
        for change in (dict(required_legs=["A"]), dict(exclusion={}), dict(domain="W11"), dict(suite="T01"),
                       dict(ce_source=PATH+"#L4"), dict(disposition="needs_review")):
            self.targets[ROUTE] = target | change
            self.assertFalse(self.propose()[0])
        self.targets[ROUTE] = target
        self.routes["other"] = self.routes[NAME] | dict(id="other")
        self.assertFalse(self.propose()[0])

    def test_rescue_inside_a_handler_does_not_change_its_setting_or_the_next_handler(self):
        handler = route()
        handler[2][2][2] = ["rescue", [], None, [["void_stmt"]], None]
        self.assertEqual(list(permissions.settings([setting(), handler, setting(), route()])),
                         [(5, (4, SYMBOL, "project")), (5, (4, SYMBOL, "project"))])

    def test_loader_substitution_and_reference_in_a_different_file(self):
        self.blobs[LOADER] = b"changed loader"
        with self.assertRaises(ValueError):
            self.propose()
        self.blobs[LOADER] = b"loader"
        self.blobs["app/services/other.rb"] = self.blobs[PATH]
        self.blobs[PATH] = b"no matching consumer here"
        self.files[PATH]["ce_blob"] = routes.blob_id(self.blobs[PATH])
        self.assertFalse(self.propose()[0])

    def test_incomplete_catalogue_or_different_git_object_blocks_replay(self):
        for records, path in ((self.files, PATH), (self.sources, GROUP)):
            saved = records.pop(path)
            with self.assertRaises(ValueError):
                self.propose()
            records[path] = saved
            records[path]["ce_blob"] = "0"*40
            with self.assertRaises(ValueError):
                self.propose()
            records[path] = saved | dict(ce_blob=routes.blob_id(self.blobs[path]))


if __name__ == "__main__":
    unittest.main()
