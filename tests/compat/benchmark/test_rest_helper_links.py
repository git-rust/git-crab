"""Static REST helper attribution must not consume another obligation."""

from copy import deepcopy
import unittest
from unittest.mock import patch

import ce_sources
import inventory
import ledger
import rest
import rest_declarations as routes
import rest_helper_links as links

PATH = "lib/api/organizations.rb"
OWNER = "API::Organizations"
ROUTE = "GET /organizations"
DECLARATION = PATH + "#get '/organizations'@1"
NAME = "check_membership!"
KEY = PATH + "#" + NAME + "@1"
SOURCE = b"""module API
  class Organizations < ::API::Base
    helpers do
      def check_membership!
      end
    end
    get '/organizations' do
      check_membership!
    end
  end
end
"""
SPEC = b"""RSpec.describe API::Organizations, feature_category: :organization do
  describe 'GET /organizations' do
  end
end
"""


def ident(name=NAME, line=8):
    return ["@ident", name, [line, 6]]


def block(call, *statements):
    return ["method_add_block", call, ["do_block", None, ["bodystmt", list(statements), None, None, None]]]


def invocation(*args):
    return ["method_add_arg", ["fcall", ident()], ["arg_paren", ["args_add_block", list(args), False]]]


def helper(params=None):
    signature = ["params", params, None, None, None, None, None, None]
    method = ["def", ident(line=4), signature, ["bodystmt", [["void_stmt"]], None, None, None]]
    return block(["method_add_arg", ["fcall", ident("helpers", 3)], []], method)


def route(*calls):
    path = ["string_literal", ["string_content", ["@tstring_content", "/organizations", [7, 9]]]]
    return block(["command", ident("get", 7), ["args_add_block", [path], False]], *calls)


def tree(*body, owner="Organizations", base=True):
    name = ["const_ref", ["@const", owner, [2, 8]]]
    parent = ["const_path_ref", ["top_const_ref", ["@const", "API", [2, 23]]], ["@const", "Base", [2, 28]]]
    cls = ["class", name, parent if base else None, ["bodystmt", list(body), None, None, None]]
    scope = ["module", ["const_ref", ["@const", "API", [1, 7]]], ["bodystmt", [cls], None, None, None]]
    return ["program", [scope]]


class HelperLinks(unittest.TestCase):
    def setUp(self):
        self.raw = {PATH: SOURCE}
        self.spec = SPEC
        self.trees = {PATH: tree(helper(), route(["vcall", ident()]))}
        self.mounts = {OWNER: [300]}
        self.files = {PATH: dict(ce_sources.source_row("api", PATH, PATH, 1), ce_blob=routes.blob_id(SOURCE))}
        source = ce_sources.source_row("api_route", DECLARATION, PATH, 7)
        self.sources = {DECLARATION: inventory.review(source, dict(disposition="linked", target=["rest", ROUTE]), {})}
        self.methods = {KEY: ce_sources.source_row("method", KEY, PATH, 4)}
        self.targets = {ROUTE: dict(source, kind="rest", id=ROUTE, disposition="required",
                                    ce_blob="b"*40, ce_source=routes.MOUNT + "#L4", route_catalog=rest.CAPTURE,
                                    required_legs=list(ledger.LEGS))}
        self.reviewed = {("ce_api_route", DECLARATION)}

    def propose(self, *, spec_pin=None):
        pins = {PATH: (routes.blob_id(SOURCE), spec_pin or routes.blob_id(self.spec))}
        with (patch.object(links, "PINS", pins), patch.object(rest, "git_blob", return_value=self.spec),
              patch.object(ce_sources, "blobs", return_value=self.raw.items()),
              patch.object(routes, "mounts", return_value=self.mounts),
              patch.object(routes, "nested_mounts", return_value={}),
              patch.object(links.ruby_sources, "trees", return_value=self.trees.items())):
            return links.propose(None, self.files, self.sources, self.targets, self.methods, self.reviewed)

    def test_only_the_method_changes_and_the_chain_is_auditable(self):
        inputs = self.files, self.sources, self.targets, self.methods, self.reviewed
        before = deepcopy(inputs)
        patches, evidence, skipped = self.propose()
        self.assertEqual(inputs, before)
        self.assertEqual(patches, [dict(kind="ce_method", id=KEY, disposition="linked", target=["rest", ROUTE])])
        self.assertFalse(skipped)
        proof, = evidence
        self.assertEqual((proof["line"], proof["route_line"], proof["call_line"]), (4, 7, 8))
        self.assertEqual((proof["declaration_id"], proof["owner"], proof["mounts"]), (DECLARATION, OWNER, [300]))
        self.assertEqual(proof["request_spec"]["line"], 2)
        self.assertTrue(proof["source_only"])
        self.reviewed.add(("ce_method", KEY))
        self.assertFalse(self.propose()[0])

    def test_parentheses_and_only_required_positional_arguments(self):
        definition = helper([ident("id", 4)])
        call = invocation(["var_ref", ident("id")])
        self.trees[PATH] = tree(definition, route(["assign", ["var_field", ident("result")], call]))
        self.assertEqual(self.propose()[1][0]["arity"], 1)
        self.trees[PATH] = tree(definition, route(["vcall", ident()]))
        self.assertFalse(self.propose()[0])
        for argument in (["bare_assoc_hash", []], ["args_add_star", [], ["vcall", ident("args")]]):
            self.trees[PATH] = tree(definition, route(invocation(argument)))
            self.assertFalse(self.propose()[0])

    def test_no_optional_keyword_or_destructured_signatures(self):
        for slot in range(2, 8):
            definition = helper()
            definition[2][2][1][0][2][slot] = [ident("other")]
            self.trees[PATH] = tree(definition, route(["vcall", ident()]))
            self.assertFalse(self.propose()[0])
        self.assertFalse(list(links.helpers([helper([["mlhs", ident("a"), ident("b")]])])))

    def test_calls_through_receivers_symbols_or_nested_scopes_stay_open(self):
        for expr in (["var_ref", ident()], ["symbol_literal", ["symbol", ident()]],
                     ["call", ["vcall", ident("other")], ["@period", ".", [8, 6]], ident()],
                     ["lambda", [], ["vcall", ident()]], block(["vcall", ident("each")], ["vcall", ident()])):
            self.trees[PATH] = tree(helper(), route(expr))
            self.assertFalse(self.propose()[0])

    def test_helper_must_be_declared_directly_on_the_endpoint_class(self):
        for definition in (block(["vcall", ident("resource")], helper()),
                           ["if", ["vcall", ident("enabled")], [helper()], None],
                           block(["method_add_arg", ["fcall", ident("before")], []], helper())):
            self.trees[PATH] = tree(definition, route(["vcall", ident()]))
            self.assertFalse(self.propose()[0])

    def test_any_other_reference_or_definition_in_the_api_is_ambiguous(self):
        other = "lib/api/other.rb"
        for raw in (b"send('check_membership!')", b"alias other check_membership!", b"def check_membership!"):
            self.raw[other] = raw
            self.files[other] = {"ce_blob": routes.blob_id(raw)}
            self.trees[other] = tree(owner="Other")
            self.assertFalse(self.propose()[0])
        self.trees[PATH] = tree(helper(), route(["vcall", ident()], ["vcall", ident()]))
        del self.files[other], self.trees[other], self.raw[other]
        self.assertFalse(self.propose()[0])

    def test_reopening_or_repeated_mount_cannot_supply_a_unique_owner(self):
        for lines in ([], [300, 330]):
            self.mounts[OWNER] = lines
            self.assertFalse(self.propose()[0])
        self.mounts[OWNER] = [300]
        other = "lib/api/other.rb"
        self.trees[other] = tree(base=False)
        self.raw[other] = b"module API; class Organizations; end; end"
        self.files[other] = {"ce_blob": routes.blob_id(self.raw[other])}
        self.assertFalse(self.propose()[0])

    def test_prior_declaration_must_be_the_same_link(self):
        original = self.sources[DECLARATION]
        for edit in (dict(domain="W10"), dict(ce_source=PATH+"#L8"), dict(target=["rest", "POST /organizations"]),
                     dict(disposition="required"), dict(exclusion={}), dict(required_legs=["A"])):
            self.sources[DECLARATION] = original | edit
            self.assertFalse(self.propose()[0])
        self.sources[DECLARATION] = original
        self.reviewed.clear()
        self.assertFalse(self.propose()[0])

    def test_unknown_owners_and_incomplete_targets_stay_open(self):
        for rows, key in ((self.files, PATH), (self.methods, KEY), (self.targets, ROUTE)):
            original = rows[key]
            for edit in (dict(domain="W10"), dict(routing_hint="unclassified"), dict(suite="T01"),
                         dict(exclusion={}), dict(required_legs=["B"]), dict(ce_source="wrong#L1")):
                rows[key] = original | edit
                self.assertFalse(self.propose()[0])
            rows[key] = original

    def test_duplicate_method_row_or_declaration_target_blocks_linking(self):
        self.methods[KEY[:-1]+"2"] = dict(self.methods[KEY], id=KEY[:-1]+"2")
        self.assertFalse(self.propose()[0])
        del self.methods[KEY[:-1]+"2"]
        self.sources["other"] = dict(self.sources[DECLARATION], id="other")
        self.assertFalse(self.propose()[0])

    def test_spec_requires_one_literal_owner_verb_and_template(self):
        for raw in (SPEC.replace(b"Organizations", b"Other"), SPEC.replace(b"GET", b"POST"),
                    SPEC.replace(b"/organizations", b"/organizations/:id"), SPEC + SPEC,
                    SPEC + b"  describe 'GET /organizations' do\n"):
            self.spec = raw
            self.assertFalse(self.propose()[0])

    def test_same_line_method_with_other_owner_cannot_supply_a_link(self):
        second = "lib/api/other.rb"
        self.trees[second] = tree(helper(), owner="Other")
        self.raw[second] = b"module API; class Other; helpers do; def check_membership!; end; end; end; end"
        self.files[second] = {"ce_blob": routes.blob_id(self.raw[second])}
        self.trees[PATH] = tree(route(["vcall", ident()]))
        self.assertFalse(self.propose()[0])

    def test_mounted_but_unreviewed_competing_template_is_ambiguous(self):
        second = "lib/api/other.rb"
        self.trees[second] = tree(route(), owner="Other")
        self.raw[second] = b"module API; class Other; get '/organizations' do; end; end; end"
        self.files[second] = {"ce_blob": routes.blob_id(self.raw[second])}
        self.mounts["API::Other"] = [301]
        self.assertFalse(self.propose()[0])

    def test_an_existing_case_on_the_required_target_does_not_move(self):
        self.targets[ROUTE]["scenario_ids"] = ["existing"]
        self.reviewed.add(("rest", ROUTE))
        original = deepcopy(self.targets)
        self.assertEqual(len(self.propose()[0]), 1)
        self.assertEqual(self.targets, original)

    def test_source_and_request_pins_are_independent(self):
        with self.assertRaises(ValueError):
            self.propose(spec_pin="0"*40)
        self.raw[PATH] += b"\n"
        self.files[PATH]["ce_blob"] = routes.blob_id(self.raw[PATH])
        with self.assertRaises(ValueError):
            self.propose()


if __name__ == "__main__":
    unittest.main()
