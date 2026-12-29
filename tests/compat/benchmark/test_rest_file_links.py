"""One reviewed declaration cannot stand in for an independently scoped API file."""

from copy import deepcopy
import unittest
from unittest.mock import patch

import ce_sources
import inventory
import ledger
import rest
import rest_declarations as routes
import rest_file_links as links

PATH = "lib/api/avatar.rb"
ROUTE = "GET /avatar"
OWNER = "API::Avatar"
NAME = PATH + "#get do@1"
SOURCE = b"module API\nclass Avatar < ::API::Base\nresource 'avatar' do\nget do\nend\nend\nend\nend\n"
SPEC = b"RSpec.describe API::Avatar, feature_category: :user_profile do\n  describe 'GET /avatar' do\n  end\nend\n"
BLOB = routes.blob_id(SOURCE)


def command(name):
    return ["command", ["@ident", name, [3, 0]], ["args_add_block", [], False]]


def block(call, *statements):
    return ["method_add_block", call, ["do_block", None, ["bodystmt", list(statements), None, None, None]]]


def const(name):
    return ["@const", name, [2, 0]]


def tree(*statements, extra=(), owner="Avatar"):
    get = block(["method_add_arg", ["fcall", ["@ident", "get", [4, 0]]], []])
    resource = command("resource")
    resource[2][1] = [["string_literal", ["string_content", ["@tstring_content", "avatar", [3, 10]]]]]
    base = ["const_path_ref", ["top_const_ref", const("API")], const("Base")]
    cls = ["class", ["const_ref", const(owner)], base,
           ["bodystmt", [*statements, block(resource, get, *extra)], None, None, None]]
    module = ["module", ["const_ref", const("API")], ["bodystmt", [["void_stmt"], cls], None, None, None]]
    return ["program", [module]]


class FileLinks(unittest.TestCase):
    def setUp(self):
        self.files = {PATH: dict(ce_sources.source_row("api", PATH, PATH, 1), ce_blob=BLOB)}
        source = ce_sources.source_row("api_route", NAME, PATH, 4)
        self.sources = {NAME: inventory.review(source, dict(disposition="linked", target=["rest", ROUTE]), {})}
        self.reviewed = {("ce_api_route", NAME)}
        self.targets = {ROUTE: dict(source, kind="rest", id=ROUTE, disposition="required",
                                    ce_blob="b"*40, ce_source=routes.MOUNT+"#L4", route_catalog=rest.CAPTURE,
                                    required_legs=list(ledger.LEGS))}
        self.trees = {PATH: tree()}
        self.source = SOURCE
        self.spec = SPEC
        self.mounts = {OWNER: [252]}

    def propose(self, *, source_pin=BLOB, spec_pin=None):
        def read(repo, revision, path):
            return {routes.MOUNT: b"", PATH: self.source, "spec/requests/api/avatar_spec.rb": self.spec}[path]

        pins = {PATH: (source_pin, spec_pin or routes.blob_id(self.spec))}
        with (patch.object(links, "PINS", pins), patch.object(rest, "git_blob", side_effect=read),
              patch.object(routes, "mounts", return_value=self.mounts),
              patch.object(routes, "nested_mounts", return_value={}),
              patch.object(links.ruby_sources, "trees", return_value=self.trees.items())):
            return links.propose(None, self.files, self.sources, self.targets, self.reviewed)

    def test_only_the_file_gets_a_source_link_to_the_required_route(self):
        rows = self.files, self.sources, self.targets, self.reviewed
        original = deepcopy(rows)
        patches, evidence, skipped = self.propose()
        self.assertEqual(rows, original)
        self.assertFalse(skipped)
        self.assertEqual(patches, [dict(kind="ce_api", id=PATH, disposition="linked", target=["rest", ROUTE])])
        proof, = evidence
        self.assertEqual((proof["owner"], proof["mounts"], proof["line"]), (OWNER, [252], 4))
        self.assertEqual(proof["declaration_id"], NAME)
        self.assertEqual(proof["request_spec"]["line"], 2)
        self.assertTrue(proof["source_only"])
        self.reviewed.add(("ce_api", PATH))
        self.assertFalse(self.propose()[0])

    def test_previous_declaration_must_be_exact_and_reviewed(self):
        row = self.sources[NAME]
        for edit in (dict(domain="W02"), dict(target=["rest", "POST /avatar"]), dict(ce_source=PATH+"#L5"),
                     dict(disposition="needs_review"), dict(required_legs=["A"]), dict(exclusion={})):
            self.sources[NAME] = row | edit
            self.assertFalse(self.propose()[0])
        self.sources[NAME] = row
        self.reviewed.clear()
        self.assertFalse(self.propose()[0])

    def test_multiple_or_missing_declarations_and_shared_targets_stay_open(self):
        row = self.sources.pop(NAME)
        self.assertFalse(self.propose()[0])
        self.sources[NAME] = row
        self.sources["another"] = dict(row, id="another", ce_source=PATH+"#L10", disposition="needs_review")
        self.assertFalse(self.propose()[0])
        self.sources["another"] = dict(row, id="another", ce_source="lib/api/other.rb#L1")
        self.assertFalse(self.propose()[0])

    def test_cannot_inherit_a_review_or_an_unknown_owner(self):
        for rows, key in ((self.files, PATH), (self.targets, ROUTE)):
            original = rows[key]
            for edit in (dict(domain="W11"), dict(routing_hint="unclassified"), dict(exclusion={}),
                         dict(suite="T04"), dict(required_legs=["A"]), dict(ce_source="other#L1")):
                rows[key] = original | edit
                self.assertFalse(self.propose()[0])
            rows[key] = original
        self.files[PATH]["routing_hint"] = "reviewed"
        self.assertFalse(self.propose()[0])

    def test_extra_helpers_mixins_methods_and_macros_are_not_part_of_the_route(self):
        for node in (command("helpers"), command("include"), command("extend"), command("new_dsl"),
                     block(command("mount")), ["def"], ["class"], ["defs"], block(command("route"))):
            with self.subTest(node=node):
                self.assertFalse(links.single_owner(tree(node)))

    def test_extra_resource_statements_or_class_reopening_are_not_ignored(self):
        for entry in (command("helpers"), block(command("put")), block(command("params"), command("include"))):
            self.assertFalse(links.single_owner(tree(extra=[entry])))
        candidate = tree()
        candidate[1][0][2][1].append(deepcopy(candidate[1][0][2][1][1]))
        self.assertFalse(links.single_owner(candidate))

    def test_reopening_in_a_file_without_an_endpoint_is_ambiguous(self):
        other = "lib/api/unrelated.rb"
        entry = tree()
        cls = entry[1][0][2][1][1]
        cls[2] = None
        cls[3][1] = [command("helpers")]
        self.files[other] = {"ce_blob": "b"*40}
        self.trees[other] = entry
        self.assertFalse(self.propose()[0])
        cls[1] = ["const_path_ref", ["top_const_ref", const("API")], const("Avatar")]
        self.trees[other] = ["program", [cls]]
        self.assertFalse(self.propose()[0])

    def test_a_second_mount_or_an_unrelated_owner_cannot_match(self):
        for lines in ([], [252, 300]):
            self.mounts[OWNER] = lines
            self.assertFalse(self.propose()[0])
        self.mounts = {"API::Other": [252]}
        self.assertFalse(self.propose()[0])

    def test_an_unlinked_route_in_another_class_can_still_collide(self):
        other = "lib/api/other.rb"
        self.files[other] = {"ce_blob": "b"*40}
        self.trees[other] = tree(owner="Other")
        self.mounts["API::Other"] = [301]
        self.assertFalse(self.propose()[0])

    def test_a_distinct_entity_with_the_same_leaf_name_is_not_the_owner(self):
        other = "lib/api/entities/avatar.rb"
        entry = tree()
        child = entry[1][0][2][1][1]
        child[2] = ["const_ref", const("Entity")]
        entry[1][0][2][1] = [["module", ["const_ref", const("Entities")], ["bodystmt", [child], None, None, None]]]
        self.files[other] = {"ce_blob": "b"*40}
        self.trees[other] = entry
        self.assertEqual(len(self.propose()[0]), 1)

    def test_request_spec_must_independently_name_the_owner_and_template(self):
        for spec in (SPEC.replace(b"API::Avatar", b"API::User"), SPEC.replace(b"GET", b"POST"),
                     SPEC.replace(b"/avatar", b"/avatar/:id"), SPEC + SPEC):
            self.spec = spec
            with self.assertRaises(ValueError):
                self.propose()

    def test_blob_substitutions_and_rehashed_extra_declarations_are_blocked(self):
        with self.assertRaises(ValueError):
            self.propose(spec_pin="0"*40)
        self.source = SOURCE + b"def helper\nend\n"
        with self.assertRaises(ValueError):
            self.propose()
        self.files[PATH]["ce_blob"] = routes.blob_id(self.source)
        with self.assertRaises(ValueError):
            self.propose(source_pin=routes.blob_id(self.source))


if __name__ == "__main__":
    unittest.main()
