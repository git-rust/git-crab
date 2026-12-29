"""Static CE mutation finder links require exact forwarding, ownership and argument evidence."""
from copy import deepcopy
import unittest

import ce_sources
import graphql_mutation_finders as finders
import graphql_mutation_helpers as helpers
import inventory
import test_graphql_mutation_helpers as fixtures

PATH = fixtures.PATH
KEY = PATH + "#find_object@1"


def var(name):
    return ["var_ref", fixtures.ident(name)]


def keyword(name):
    return ["@label", name + ":", [10, 5]]


def call(args, name="authorized_find!"):
    return ["method_add_arg", ["fcall", fixtures.ident(name, 10)], ["arg_paren", ["args_add_block", args, False]]]


def named(*labels):
    return [["bare_assoc_hash", [["assoc_new", keyword(label), var(label)] for label in labels]]]


def assignment(expr):
    return ["assign", ["var_field", fixtures.ident("record", 10)], expr]


class MutationFinders(unittest.TestCase):
    def setUp(self):
        self.base = fixtures.PrivateMutationMethods()
        self.base.setUp()
        self.base.base = fixtures.tree(helpers.BASE, helpers.RELAY,
                                       fixtures.command("include", fixtures.reference(finders.RESOURCE), 7))
        self.lookup = fixtures.method("find_object", 17, fixtures.call("lookup"))
        self.lookup[2][1] = [fixtures.ident("id")]
        self.assignment = assignment(call([var("item")]))
        self.base.body = [self.base.body[0], fixtures.method("resolve", 9, self.assignment),
                          fixtures.call("private"), self.lookup]
        self.base.methods = {fixtures.RESOLVE: self.base.methods[fixtures.RESOLVE],
                             KEY: ce_sources.source_row("method", KEY, PATH, 17)}

    def propose(self, parent="BaseMutation"):
        case = self.base
        trees = {fixtures.MOUNT: case.mount, finders.BASE: case.base,
                 PATH: fixtures.tree(fixtures.OWNER, parent, *case.body), **case.extra}
        return helpers.propose(case.files, case.methods, case.roots, case.schema, trees.items(),
                               case.reviewed, trace=finders.trace)

    def test_only_the_finder_is_added_with_provenance(self):
        state = self.base.files, self.base.methods, self.base.roots, self.base.reviewed
        previous = deepcopy(state)
        patches, evidence, skipped = self.propose()
        self.assertEqual(state, previous)
        self.assertEqual(patches, [dict(kind="ce_method", id=KEY, disposition="linked",
                                       target=["graphql_roots", fixtures.ROOT])])
        proof, = evidence
        edge, = proof["calls"]
        self.assertEqual((edge["call_line"], edge["line"], edge["arguments"]), (10, 17, ["positional"]))
        self.assertEqual(edge["via"], finders.AUTH + "#L57")
        self.assertEqual(proof["resolver_id"], fixtures.RESOLVE)
        self.assertTrue(proof["source_only"])
        self.assertEqual(skipped["reserved"], 1)

    def test_matching_keyword_labels_and_order(self):
        self.lookup[2][1] = None
        self.lookup[2][5] = [[keyword("type"), False], [keyword("id"), ["var_ref", ["@kw", "nil", [8, 0]]]]]
        self.assignment[2] = call(named("type", "id"))
        self.assertEqual(self.propose()[1][0]["calls"][0]["arguments"], ["type:", "id:"])
        for labels in (("id",), ("scope", "id"), ("type", "type"), ("type", "id", "extra")):
            self.assignment[2] = call(named(*labels))
            self.assertFalse(self.propose()[0])

    def test_receivers_splats_block_forwarding_and_other_signatures_are_rejected(self):
        for expr in (call([var("one"), var("two")]), call(named("id")), call([["splat", var("args")]]),
                     call([var("id")], "find_object"), ["method_add_block", call([var("id")]), []],
                     ["call", var("another"), ["@period", "."], fixtures.ident("authorized_find!")]):
            self.assignment[2] = expr
            self.assertFalse(self.propose()[0])
        self.assignment[2] = call([var("id")])
        self.assignment[2][2][1][2] = var("block")
        self.assertFalse(self.propose()[0])

    def test_no_overrides_nested_calls_or_duplicate_finders(self):
        original = self.base.body
        for extra in (fixtures.method("authorized_find!", 20), self.lookup, fixtures.method("resolve", 13),
                      fixtures.method("other", 14, call([var("id")])), fixtures.command("prepend", var("x")),
                      fixtures.command("define_method", fixtures.literal("find_object"))):
            self.base.body = original + [extra]
            self.assertFalse(self.propose()[0])
        self.base.body = original
        self.base.body[1] = fixtures.method("resolve", 9, ["lambda", [], self.assignment])
        self.assertFalse(self.propose()[0])

    def test_base_forwarding_is_required_and_cannot_be_shadowed(self):
        include = fixtures.command("include", fixtures.reference(finders.RESOURCE), 7)
        for body in ([], [include, include], [include, fixtures.method("authorized_find!", 24)],
                     [fixtures.command("include", fixtures.reference("Another"), 7)]):
            self.base.base = fixtures.tree(helpers.BASE, helpers.RELAY, *body)
            self.assertFalse(self.propose()[0])

    def test_only_method_body_assignment_counts_not_a_rescue_branch(self):
        body = self.base.body[1][3]
        body[2] = ["rescue", [], None, [fixtures.call("other")], None]
        self.assertTrue(self.propose()[0])
        body[2][3] = [self.assignment]
        body[1] = [fixtures.call("other")]
        self.assertFalse(self.propose()[0])

    def test_only_pinned_concerns_can_be_included(self):
        include = fixtures.command("include", fixtures.reference("Mutations::ResolvesGroup"))
        self.base.body.insert(1, include)
        self.assertTrue(self.propose()[0])
        self.base.body[1] = fixtures.command("include", fixtures.reference("Other::ResolvesGroup"))
        self.assertFalse(self.propose()[0])
        self.base.body[1] = fixtures.command("include", var("concern"))
        self.assertFalse(self.propose()[0])

    def test_private_resolver_and_empty_lookup_are_not_targets(self):
        self.base.body[1], self.base.body[2] = self.base.body[2], self.base.body[1]
        self.assertFalse(self.propose()[0])
        self.base.body[1], self.base.body[2] = self.base.body[2], self.base.body[1]
        self.lookup[3][1] = [["void_stmt"]]
        self.assertFalse(self.propose()[0])

    def test_ambiguous_lineage_or_finder_in_nonreviewed_parent_is_blocked(self):
        self.base.extra["other.rb"] = fixtures.tree("Mutations::Projects::Parent", "BaseMutation")
        self.assertFalse(self.propose("Parent")[0])
        self.base.extra["other.rb"] = fixtures.tree(fixtures.OWNER, "BaseMutation")
        self.assertFalse(self.propose()[0])
        self.base.extra["other.rb"] = fixtures.tree("Mutations::Projects::Child", "Create")
        self.assertFalse(self.propose()[0])

    def test_prior_links_and_anchors_must_match(self):
        for rows, key in ((self.base.files, PATH), (self.base.methods, fixtures.RESOLVE)):
            row = rows[key]
            rows[key] = dict(row, target=["graphql_roots", "Mutation.other"])
            self.assertFalse(self.propose()[0])
            rows[key] = row
        original = self.base.methods[KEY]
        for edit in (dict(domain="W10"), dict(ce_source=PATH+"#L3"), dict(scenario_ids=["case"])):
            self.base.methods[KEY] = original | edit
            self.assertFalse(self.propose()[0])
        self.base.methods[KEY] = original
        self.base.reviewed.add(inventory.key(original))
        self.assertFalse(self.propose()[0])

    def test_every_reviewed_dependency_is_pinned(self):
        rows = {"ce_graphql": {}, "ce_library": {}}
        for path, oid in finders.PINS.items():
            kind = "ce_" + ce_sources.family(path)
            rows[kind][path] = dict(id=path, kind=kind, ce_blob=oid, ce_source=path+"#L1")
        finders.check_dependencies(rows)
        for group in rows.values():
            for row in group.values():
                original = row["ce_blob"]
                row["ce_blob"] = "0"*40
                with self.assertRaises(ValueError):
                    finders.check_dependencies(rows)
                row["ce_blob"] = original


if __name__ == "__main__":
    unittest.main()
