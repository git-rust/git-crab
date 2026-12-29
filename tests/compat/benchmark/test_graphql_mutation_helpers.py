"""Private mutation methods must have a single statically traceable path from resolve."""

from copy import deepcopy
import unittest

import ce_sources
import graphql_mutation_helpers as helpers
import inventory
import ledger

PATH = "app/graphql/mutations/projects/create.rb"
OWNER = "Mutations::Projects::Create"
ROOT = "Mutation.projectCreate"
BASE = "Mutations::BaseMutation"
MOUNT = "app/graphql/types/mutation_type.rb"
NAME = "ProjectCreate"
RESOLVE = PATH + "#resolve@1"
KEY = PATH + "#new_project@1"
CHILD = PATH + "#project_params@1"


def const(name):
    return ["@const", name, [3, 5]]


def reference(name):
    first, *parts = name.split("::")
    node = ["var_ref", const(first)]
    for part in parts:
        node = ["const_path_ref", node, const(part)]
    return node


def ident(name, line=4):
    return ["@ident", name, [line, 5]]


def command(name, value, line=4):
    return ["command", ident(name, line), ["args_add_block", [value], False]]


def call(name="new_project", line=10):
    return ["vcall", ident(name, line)]


def method(name, line, *body):
    return ["def", ident(name, line), ["params", None, None, None, None, None, None, None],
            ["bodystmt", list(body), None, None, None]]


def tree(owner, parent, *body):
    *scopes, name = owner.split("::")
    node = ["class", ["const_ref", const(name)], reference(parent), ["bodystmt", list(body), None, None, None]]
    for scope in reversed(scopes):
        node = ["module", ["const_ref", const(scope)], ["bodystmt", [node], None, None, None]]
    return ["program", [node]]


def literal(name):
    return ["string_literal", ["string_content", ["@tstring_content", name, [5, 6]]]]


class PrivateMutationMethods(unittest.TestCase):
    def setUp(self):
        self.body = [
            command("graphql_name", literal(NAME), 6),
            method("resolve", 9, call()),
            call("private", 15),
            method("new_project", 17, call("project_params", 18)),
            method("project_params", 24, ["var_ref", ident("params")]),
        ]
        self.mount = tree("Types::MutationType", "BaseObject",
                          command("graphql_name", literal("Mutation"), 5),
                          command("include", reference("Gitlab::Graphql::MountMutation")),
                          command("mount_mutation", reference(OWNER), 8))
        self.base = tree(BASE, "GraphQL::Schema::RelayClassicMutation")
        self.extra = {}
        self.reviewed = {("ce_graphql", PATH), ("ce_method", RESOLVE)}
        patch = dict(disposition="linked", target=["graphql_roots", ROOT])
        source = ce_sources.source_row("graphql", PATH, PATH, 1)
        self.files = {PATH: inventory.review(dict(source, ce_blob="a"*40), patch, {})}
        self.methods = {
            RESOLVE: inventory.review(ce_sources.source_row("method", RESOLVE, PATH, 9), patch, {}),
            KEY: ce_sources.source_row("method", KEY, PATH, 17),
            CHILD: ce_sources.source_row("method", CHILD, PATH, 24),
        }
        self.roots = {ROOT: dict(source, kind="graphql_roots", id=ROOT, ce_blob="b"*40,
                                 ce_source=ce_sources.SCHEMA+"#L23", disposition="required",
                                 required_legs=list(ledger.LEGS))}
        self.schema = {ROOT: dict(args=[dict(name="input", type=dict(kind="NON_NULL", name=None,
                                      ofType=dict(kind="INPUT_OBJECT", name=NAME+"Input", ofType=None)))],
                                  type=dict(kind="OBJECT", name=NAME+"Payload", ofType=None))}

    def propose(self, *, parent="BaseMutation"):
        trees = {MOUNT: self.mount, "base.rb": self.base, PATH: tree(OWNER, parent, *self.body), **self.extra}
        return helpers.propose(self.files, self.methods, self.roots, self.schema, trees.items(), self.reviewed)

    def test_trace_both_calls_without_moving_prior_links_or_root_cases(self):
        self.roots[ROOT]["scenario_ids"] = ["prior"]
        rows = self.files, self.methods, self.roots, self.reviewed
        original = deepcopy(rows)
        patches, proof, _ = self.propose()
        self.assertEqual(original, rows)
        self.assertEqual(patches, [dict(kind="ce_method", id=k, disposition="linked", target=["graphql_roots", ROOT])
                                   for k in (KEY, CHILD)])
        self.assertEqual([x["call_line"] for x in proof[1]["calls"]], [10, 18])
        self.assertEqual((proof[1]["line"], proof[1]["resolver_line"], proof[1]["mount_line"]), (24, 9, 8))
        self.assertTrue(all(item["source_only"] for item in proof))
        self.reviewed.add(("ce_method", KEY))
        self.assertFalse(self.propose()[0])

    def test_visibility_changes_and_mixed_in_code_stay_unresolved(self):
        for other in (call("public"), call("protected"), command("include", reference("Another")),
                      command("prepend", reference("Other")), command("private", call()),
                      command("define_method", call("target")), ["if", [], [call("private")], None]):
            with self.subTest(other=other):
                self.body[2] = other
                self.assertFalse(self.propose()[0])

    def test_implicit_caller_is_required_without_nested_scope_or_alias(self):
        for expr in (["call", call("other"), ["@period", "."], ident("new_project")],
                     ["symbol_literal", ["symbol", ident("new_project")]], ["lambda", [], call()],
                     ["method_add_block", call("map"), ["brace_block", None, [call()]]],
                     command("send", literal("new_project")), ["var_ref", ident("new_project")]):
            self.body[1] = method("resolve", 9, expr)
            self.assertFalse(self.propose()[0])

    def test_matching_positional_arity_only(self):
        self.body[3][2][1] = [ident("project")]
        self.assertFalse(self.propose()[0])
        self.body[1] = method("resolve", 9, command("new_project", call("project")))
        self.assertEqual(len(self.propose()[0]), 2)
        for slot in range(2, 8):
            signature = self.body[3][2]
            signature[slot] = [ident("kw")]
            self.assertFalse(self.propose()[0])
            signature[slot] = None

    def test_duplicate_reference_definition_and_recursive_cycles_are_not_links(self):
        original = deepcopy(self.body)
        for extra in (method("another", 30, call()), method("new_project", 29),
                      method("resolve", 31), method("other", 32, ["symbol_literal", ["symbol", ident("new_project")]])):
            self.body = original + [extra]
            self.assertFalse(self.propose()[0])
        self.body = original
        self.body[4] = method("project_params", 24, call())
        self.assertFalse(self.propose()[0])

    def test_a_reopened_owner_or_a_subclass_cannot_inherit_the_link(self):
        for other in (tree(OWNER, "BaseMutation"), tree("Mutations::Child", OWNER),
                      tree("Mutations::Projects::Child", "Create")):
            self.extra["other.rb"] = other
            self.assertFalse(self.propose()[0])

    def test_unknown_or_cyclic_parent_and_inherited_methods_are_ambiguous(self):
        self.assertFalse(self.propose(parent="Missing")[0])
        self.extra["other.rb"] = tree("Mutations::Projects::Parent", "Parent")
        self.assertFalse(self.propose(parent="Parent")[0])
        self.base = tree(BASE, "GraphQL::Schema::RelayClassicMutation", method("new_project", 11))
        self.assertFalse(self.propose()[0])

    def test_top_level_prepend_or_secondary_statement_is_not_a_leaf_class(self):
        for other in (command("prepend_mod", literal(OWNER)), command("include", reference("Another"))):
            unit = tree(OWNER, "BaseMutation", *self.body)
            unit[1].append(other)
            trees = {MOUNT: self.mount, "base.rb": self.base, PATH: unit}
            self.assertFalse(helpers.propose(self.files, self.methods, self.roots, self.schema,
                                             trees.items(), self.reviewed)[0])

    def test_empty_helper_cannot_supply_a_source_link(self):
        self.body[3] = method("new_project", 17, ["void_stmt"])
        self.assertFalse(self.propose()[0])

    def test_absolute_parent_name_is_not_resolved_relative_to_owner(self):
        unit = tree(OWNER, "BaseMutation", *self.body)
        node = unit[1][0][2][1][0][2][1][0]
        node[2] = ["top_const_ref", const("BaseMutation")]
        trees = {MOUNT: self.mount, "base.rb": self.base, PATH: unit}
        self.assertFalse(helpers.propose(self.files, self.methods, self.roots, self.schema,
                                         trees.items(), self.reviewed)[0])

    def test_lineage_and_summary_include_already_reviewed_resolver(self):
        self.extra["parent.rb"] = tree("Mutations::Projects::Parent", "BaseMutation")
        patches, proof, skipped = self.propose(parent="Parent")
        self.assertEqual(proof[0]["ancestry"], [OWNER, "Mutations::Projects::Parent", BASE])
        self.assertEqual(skipped["reserved"], 1)
        self.assertEqual(len(patches)+sum(skipped.values()), len(self.methods))

    def test_missing_first_method_cannot_yield_a_standalone_child(self):
        self.methods.pop(KEY)
        self.assertFalse(self.propose()[0])

    def test_an_extra_dynamic_call_cannot_hide_behind_a_string_argument(self):
        self.body.append(method("another", 30, command("public_send", literal("new_project"))))
        self.assertFalse(self.propose()[0])

    def test_prior_resolver_and_class_must_point_to_the_replayed_root(self):
        for rows, key in ((self.files, PATH), (self.methods, RESOLVE)):
            original = rows[key]
            for edit in (dict(domain="W10"), dict(ce_source=PATH+"#L42"), dict(disposition="required"),
                         dict(target=["graphql_roots", ROOT+"Other"]), dict(required_legs=["A"])):
                rows[key] = original | edit
                self.assertFalse(self.propose()[0])
            rows[key] = original
            self.reviewed.remove(inventory.key(original))
            self.assertFalse(self.propose()[0])
            self.reviewed.add(inventory.key(original))

    def test_unknown_or_reviewed_method_cannot_supply_a_chain(self):
        original = self.methods[KEY]
        for edit in (dict(routing_hint="unclassified"), dict(domain="W01"), dict(ce_source=PATH+"#L18"),
                     dict(scenario_ids=["prior"]), dict(exclusion={}), dict(required_legs=["A"])):
            self.methods[KEY] = original | edit
            self.assertFalse(self.propose()[0])
        self.methods[KEY] = original
        self.methods[KEY[:-1]+"2"] = dict(original, id=KEY[:-1]+"2")
        self.assertFalse(self.propose()[0])

    def test_mount_and_schema_validation_are_replayed(self):
        original = deepcopy(self.schema)
        self.schema[ROOT]["type"]["name"] = "OtherPayload"
        self.assertFalse(self.propose()[0])
        self.schema = deepcopy(original)
        self.schema[ROOT]["args"][0]["type"]["ofType"]["name"] = "OtherInput"
        self.assertFalse(self.propose()[0])
        self.schema = original
        self.mount = tree("Types::MutationType", "BaseObject",
                          command("graphql_name", literal("Mutation"), 5),
                          command("include", reference("Gitlab::Graphql::MountMutation")),
                          command("mount_mutation", reference("Mutations::Other"), 8))
        self.assertFalse(self.propose()[0])

    def test_only_a_required_same_owner_six_leg_root_may_receive_links(self):
        original = self.roots[ROOT]
        for edit in (dict(domain="W01"), dict(required_legs=["B"]), dict(disposition="needs_review"),
                     dict(suite="T02"), dict(exclusion={}), dict(routing_hint="unclassified")):
            self.roots[ROOT] = original | edit
            self.assertFalse(self.propose()[0])


if __name__ == "__main__":
    unittest.main()
