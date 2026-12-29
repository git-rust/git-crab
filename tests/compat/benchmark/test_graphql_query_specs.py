"""Audit GraphQL Query specs against a pinned field, owner and resolve call."""
from copy import deepcopy
import unittest

import ce_sources
import graphql_query_specs as source
import inventory
import ledger
import test_graphql_mutation_helpers as ruby
from test_graphql_mutation_specs import block, call, group, symbol
from test_graphql_queries import FILE, KEY, OWNER, field, query

SPEC = "spec/graphql/resolvers/board_list_resolver_spec.rb"
METHOD = FILE + "#resolve@1"


def check(subject):
    return ["call", call(None, "expect", subject), ["@period", ".", [11, 0]], ruby.ident("to")]


def example(subject):
    return block("it", ruby.literal("reads the field"), check(subject))


class QuerySpecs(unittest.TestCase):
    def setUp(self):
        link = dict(disposition="linked", target=["graphql_roots", KEY])
        original = dict(ce_sources.source_row("graphql", FILE, FILE, 1), ce_blob="a"*40)
        method = ce_sources.source_row("method", METHOD, FILE, 21)
        spec = dict(ce_sources.source_row("spec", SPEC, SPEC, 1), ce_blob="b"*40)
        self.files = {FILE: inventory.review(original, link, {})}
        self.methods = {METHOD: inventory.review(method, link, {})}
        self.specs = {SPEC: spec}
        self.reviewed = {("ce_graphql", FILE), ("ce_method", METHOD)}
        target = dict(kind="graphql_roots", id=KEY, disposition="required", required_legs=list(ledger.LEGS),
                      ce_source="schema#L9", ce_blob="e"*40, exclusion=None, routing_hint="board",
                      domain="W04", suite="T03")
        self.roots = {KEY: target}
        self.schema = {KEY: True}
        self.mount = query(field())
        self.resolver = ruby.method("resolve", 21, ruby.call("result"))
        self.tree = ruby.tree(OWNER, 'BaseResolver', self.resolver)
        self.include = ruby.command("include", ruby.reference("GraphqlHelpers"), 6)
        self.resolve = call(None, "resolve", ruby.call("described_class"), line=15)
        self.spec = group(self.include, example(self.resolve), owner=OWNER)

    def propose(self):
        return source.propose(self.files, self.methods, self.roots, self.schema,
                              [(source.queries.ROOT, self.mount), (FILE, self.tree)],
                              self.reviewed, self.specs, [(SPEC, self.spec)])

    def test_exact_owner_retains_separate_anchors(self):
        prior = deepcopy((self.files, self.methods, self.specs, self.roots))
        changes, anchors, skips = self.propose()
        self.assertEqual((self.files, self.methods, self.specs, self.roots), prior)
        self.assertFalse(skips)
        self.assertEqual(changes, [dict(kind="ce_spec", id=SPEC, disposition="linked", target=["graphql_roots", KEY])])
        proof, = anchors
        self.assertEqual([proof[k] for k in ("owner", "resolver_line", "line", "mount_line")], [OWNER, 21, 5, 9])
        self.assertEqual(proof["call_lines"], [15])
        self.assertEqual(proof["expectation_lines"], [12])
        self.assertEqual((proof["implementation_blob"], proof["ce_blob"]), ("a"*40, "b"*40))
        self.assertTrue(proof["source_only"])

    def test_named_subject_requires_a_matching_expectation(self):
        subject = block("subject", symbol("resource"), self.resolve)
        for name in ("resource", "subject", "other"):
            self.spec = group(self.include, subject, example(ruby.call(name)), owner=OWNER)
            self.assertEqual(bool(self.propose()[0]), name != "other")

    def test_other_class_and_other_receiver(self):
        for value in (call(None, "resolve", ruby.reference("Resolvers::Other")),
                      call(ruby.call("service"), "resolve", ruby.call("described_class")),
                      call(None, "resolve", ruby.call("other"))):
            self.spec = group(self.include, example(value), owner=OWNER)
            self.assertFalse(self.propose()[0])
        self.spec = group(self.include, example(self.resolve), owner="Resolvers::Other")
        self.assertFalse(self.propose()[0])

    def test_shadowed_helpers_and_shared_context(self):
        for item in (ruby.method("resolve", 9, ruby.call("result")),
                     block("let", symbol("described_class"), ruby.call("other")),
                     ruby.command("include_context", ruby.literal("other")),
                     ruby.command("include", ruby.reference("Other"))):
            self.spec = group(self.include, item, example(self.resolve), owner=OWNER)
            self.assertFalse(self.propose()[0])

    def test_unrelated_expectation_and_dynamic_labels(self):
        for body in ([self.resolve, check(ruby.call("other"))],
                     [check(call(None, "resolve", ruby.call("described_class"),
                                 ["bare_assoc_hash", [["assoc_splat", ruby.call("options")]]]))],
                     [check(self.resolve), ruby.call("skip")]):
            self.spec = group(self.include, block("it", ruby.literal("reads"), *body), owner=OWNER)
            self.assertFalse(self.propose()[0])

    def test_second_group_and_repeated_call_with_wrong_identity(self):
        self.spec[1].append(self.spec[1][-1])
        self.assertFalse(self.propose()[0])
        second = example(call(None, "resolve", ruby.call("other")))
        self.spec = group(self.include, example(self.resolve), second, owner=OWNER)
        self.assertFalse(self.propose()[0])

    def test_stale_review_or_moved_declaration(self):
        for row in (self.files[FILE], self.methods[METHOD]):
            previous = row["target"]
            row["target"] = ["graphql_roots", "Query.other"]
            self.assertFalse(self.propose()[0])
            row["target"] = previous
        self.resolver[1][2][0] += 1
        self.assertFalse(self.propose()[0])

    def test_changed_nullability_or_duplicate_field(self):
        self.schema[KEY] = False
        self.assertFalse(self.propose()[0])
        self.schema[KEY] = True
        self.mount = query(field(), field("another"))
        with self.assertRaisesRegex(ValueError, "no literal query fields"):
            self.propose()

    def test_reviewed_spec_and_duplicate_method(self):
        self.reviewed.add(("ce_spec", SPEC))
        self.assertFalse(self.propose()[0])
        self.reviewed.remove(("ce_spec", SPEC))
        self.methods[FILE+"#resolve@2"] = self.methods[METHOD]
        self.assertFalse(self.propose()[0])

    def test_sibling_context_cannot_borrow_a_named_subject(self):
        subject = block("subject", symbol("resource"), self.resolve)
        first = block("context", ruby.literal("one"), subject)
        second = block("context", ruby.literal("two"), example(ruby.call("resource")))
        self.spec = group(self.include, first, second, owner=OWNER)
        self.assertFalse(self.propose()[0])

    def test_shadowed_named_subject_is_not_a_witness(self):
        subject = block("subject", symbol("resource"), self.resolve)
        shadow = block("let", symbol("resource"), ruby.call("other"))
        self.spec = group(self.include, subject, shadow, example(ruby.call("resource")), owner=OWNER)
        self.assertFalse(self.propose()[0])

    def test_expectation_follows_a_private_helper_with_a_single_resolve(self):
        subject = block("subject", symbol("resource"), call(None, "resolve_item", ruby.call("args")))
        helper = ruby.method("resolve_item", 13, self.resolve)
        helper[2][1] = [ruby.ident("args")]
        self.spec = group(self.include, subject, example(ruby.call("resource")), ruby.call("private"),
                          helper, owner=OWNER)
        self.assertEqual(self.propose()[1][0]["call_lines"], [15])
        helper[1][1] = "resolve_another"
        self.assertFalse(self.propose()[0])

    def test_assignment_must_reach_the_assertion_unmodified(self):
        local = ruby.ident("item")
        assign = ["assign", ["var_field", local], self.resolve]
        test = check(["var_ref", local])
        for extra in ([], [["assign", ["var_field", local], ruby.call("other")]]):
            case = block("it", ruby.literal("reads"), assign, *extra, test)
            self.spec = group(self.include, case, owner=OWNER)
            self.assertEqual(bool(self.propose()[0]), not extra)

    def test_each_call_needs_its_own_witness(self):
        other = call(None, "resolve", ruby.call("described_class"), line=27)
        self.spec = group(self.include, example(self.resolve), example(other), owner=OWNER)
        self.assertEqual(self.propose()[1][0]["call_lines"], [15, 27])
        unbound = block("it", ruby.literal("other"), other)
        self.spec = group(self.include, example(self.resolve), unbound, owner=OWNER)
        self.assertFalse(self.propose()[0])

    def test_nonliteral_or_substitute_schema_cannot_override_the_query_type(self):
        for label in ("args:", "schema:", "resolver_class:"):
            pair = ["assoc_new", ["@label", label, [15, 6]], ruby.call("extra")]
            invoke = call(None, "resolve", ruby.call("described_class"), ["bare_assoc_hash", [pair]])
            self.spec = group(self.include, example(invoke), owner=OWNER)
            self.assertEqual(bool(self.propose()[0]), label == "args:")

    def test_missing_spec_source(self):
        self.specs[SPEC+".other"] = self.specs[SPEC]
        with self.assertRaisesRegex(ValueError, "missing resolver specs"):
            self.propose()


if __name__ == "__main__":
    unittest.main()
