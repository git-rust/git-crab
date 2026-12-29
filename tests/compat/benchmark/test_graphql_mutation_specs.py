"""A T01 file needs one explicit RSpec owner and a call to its reviewed mutation."""

from copy import deepcopy
import unittest

import ce_sources
import graphql_mutation_specs as specs
import test_graphql_mutation_helpers as f

PATH = "spec/graphql/mutations/projects/create_spec.rb"


def symbol(name):
    return ["symbol_literal", ["symbol", f.ident(name)]]


def args(*values):
    return ["args_add_block", list(values), False]


def call(receiver, name, *values, line=11):
    op = ["call", receiver, ["@period", ".", [11, 0]], f.ident(name, line)] if receiver else ["fcall", f.ident(name, line)]
    return ["method_add_arg", op, ["arg_paren", args(*values)]]


def builder():
    return call(f.call("described_class"), "new",
                ["bare_assoc_hash", [["assoc_new", ["@label", name, [10, 0]], f.call("value")]
                                     for name in ("object:", "context:", "field:")]], line=10)


def block(name, title, *body):
    return ["method_add_block", f.command(name, title, 12), ["do_block", None, ["bodystmt", list(body), None, None, None]]]


def group(*body, owner=f.OWNER):
    header = ["command_call", f.reference("RSpec"), ["@period", ".", [5, 0]], f.ident("describe", 5),
              args(f.reference(owner))]
    return ["program", [f.command("require", f.literal("spec_helper")),
                        ["method_add_block", header, ["do_block", None, ["bodystmt", list(body), None, None, None]]]]]


class MutationSpecs(unittest.TestCase):
    def setUp(self):
        self.base = f.PrivateMutationMethods()
        self.base.setUp()
        self.files = {PATH: dict(ce_sources.source_row("spec", PATH, PATH, 1), ce_blob="c"*40)}
        self.include = f.command("include", f.reference("GraphqlHelpers"), 6)
        self.example = block("it", f.literal("returns an object"), call(None, "expect", f.call("subject")))
        self.subject = block("subject", symbol("operation"), call(builder(), "resolve", f.call("params")))
        self.spec = group(self.include, block("describe", f.literal("#resolve"), self.subject, self.example))

    def propose(self, *, parent="BaseMutation"):
        case = self.base
        trees = {f.MOUNT: case.mount, "base.rb": case.base, f.PATH: f.tree(f.OWNER, parent, *case.body), **case.extra}
        return specs.propose(case.files, case.methods, case.roots, case.schema, trees.items(), case.reviewed,
                             self.files, [(PATH, self.spec)])

    def test_explicit_constructor_preserves_target_and_source_evidence(self):
        self.base.roots[f.ROOT]["scenario_ids"] = ["existing"]
        previous = deepcopy((self.base.files, self.base.methods, self.base.roots, self.files))
        patches, anchors, skipped = self.propose()
        self.assertEqual((self.base.files, self.base.methods, self.base.roots, self.files), previous)
        self.assertEqual(patches, [dict(kind="ce_spec", id=PATH, disposition="linked", target=["graphql_roots", f.ROOT])])
        self.assertFalse(skipped)
        proof, = anchors
        self.assertEqual((proof["owner"], proof["resolver_id"], proof["resolver_line"]), (f.OWNER, f.RESOLVE, 9))
        self.assertEqual((proof["line"], proof["mount_line"], proof["graphql_name_line"]), (5, 8, 6))
        self.assertEqual((proof["ce_blob"], proof["implementation_blob"]), ("c"*40, "a"*40))
        self.assertEqual(proof["calls"], [dict(via="constructor", line=11, constructor=10)])
        self.assertTrue(proof["source_only"])

    def test_named_mutation_binding_requires_one_unshadowed_top_level_factory(self):
        factory = ["method_add_block", call(None, "let", symbol("mutation")), ["brace_block", None, [builder()]]]
        invocation = block("it", f.literal("runs"), call(f.call("mutation"), "resolve", f.call("params")),
                           call(None, "expect", f.call("result")))
        self.spec = group(self.include, factory, invocation)
        self.assertEqual(self.propose()[1][0]["calls"], [dict(via="mutation", line=11, constructor=10)])
        for body in ([invocation], [factory, factory, invocation], [block("context", f.literal("x"), factory), invocation],
                     [factory, invocation, block("context", f.literal("x"), factory)]):
            self.spec = group(self.include, *body)
            self.assertFalse(self.propose()[0])

    def test_extra_group_or_different_owner_stays_unreviewed(self):
        for other in ("Other::Projects::Create", "Mutations::Projects::Destroy", "Mutations::Other::Create"):
            self.spec = group(self.include, self.subject, self.example, owner=other)
            self.assertFalse(self.propose()[0])
        self.spec = group(self.include, self.subject, self.example)
        self.spec[1].append(deepcopy(self.spec[1][-1]))
        self.assertFalse(self.propose()[0])

    def test_shared_examples_nested_class_groups_and_indirect_dispatch_are_ambiguous(self):
        for other in (f.command("it_behaves_like", f.literal("success")), f.command("include_context", f.literal("extra")),
                      f.command("include", f.reference("Another")), block("describe", f.reference("Another"), self.example),
                      block("shared_examples", f.literal("other"), self.example), f.method("described_class", 30),
                      block("let", symbol("described_class"), f.reference("Another")), block("unknown_dsl", f.literal("x"))):
            self.spec = group(self.include, self.subject, self.example, other)
            self.assertFalse(self.propose()[0])

    def test_an_example_body_cannot_call_a_different_mutation(self):
        for node in (call(f.call("other"), "resolve", f.call("args")), call(None, "resolve", f.reference("Other")),
                     call(None, "public_send", symbol("resolve")), f.reference("Mutations::Other"),
                     call(None, "graphql_mutation", symbol("other")), call(None, "include_examples", f.literal("other"))):
            other = block("it", f.literal("other"), node)
            self.spec = group(self.include, self.subject, self.example, other)
            self.assertFalse(self.propose()[0])

    def test_constructor_or_filename_alone_cannot_supply_a_link(self):
        for body in ([self.subject], [self.example], [self.include, self.example],
                     [self.include, self.subject], [self.include, self.example, block("subject", symbol("op"), builder())],
                     [self.include, self.subject, block("it", f.literal("empty"))]):
            self.spec = group(*body)
            self.assertFalse(self.propose()[0])

    def test_requires_both_prior_reviews_and_exact_anchors(self):
        for records, key in ((self.base.files, f.PATH), (self.base.methods, f.RESOLVE)):
            row = records[key]
            for change in (dict(target=["graphql_roots", "Mutation.other"]), dict(domain="W10"),
                           dict(ce_source=f.PATH+"#L200"), dict(routing_hint="unclassified")):
                records[key] = row | change
                self.assertFalse(self.propose()[0])
            records[key] = row
            review = row["kind"], key
            self.base.reviewed.remove(review)
            self.assertFalse(self.propose()[0])
            self.base.reviewed.add(review)
        self.base.methods[f.RESOLVE[:-1]+"2"] = self.base.methods[f.RESOLVE]
        self.assertFalse(self.propose()[0])

    def test_does_not_override_existing_file_decision_or_case(self):
        row = self.files[PATH]
        for edit in (dict(domain="W10"), dict(ce_source=PATH+"#L3"), dict(routing_hint="unclassified"),
                     dict(scenario_ids=["existing"]), dict(exclusion={}), dict(implementation="partial")):
            self.files[PATH] = row | edit
            self.assertFalse(self.propose()[0])
        self.files[PATH] = row
        self.base.reviewed.add(("ce_spec", PATH))
        self.assertFalse(self.propose()[0])

    def test_schema_or_mount_disagreement_and_reopenings_block_replay(self):
        self.assertFalse(self.propose(parent="Missing")[0])
        for extra in (f.tree(f.OWNER, "BaseMutation"), f.tree("Mutations::Child", f.OWNER)):
            self.base.extra = {"other.rb": extra}
            self.assertFalse(self.propose()[0])
        self.base.extra = {}
        root = self.base.roots[f.ROOT]
        for edit in (dict(required_legs=["A"]), dict(exclusion={}), dict(domain="W11")):
            self.base.roots[f.ROOT] = root | edit
            self.assertFalse(self.propose()[0])
        self.base.roots[f.ROOT] = root
        self.base.schema[f.ROOT]["type"]["name"] = "OtherPayload"
        self.assertFalse(self.propose()[0])

    def test_sole_permission_spec_requires_exact_class_directive_and_matcher(self):
        matcher = call(None, "require_graphql_authorizations", symbol("create_project"))
        expectation = ["command_call", call(None, "expect", f.call("described_class")), ["@period", ".", [11, 0]],
                       f.ident("to"), args(matcher)]
        example = ["method_add_block", ["method_add_arg", ["fcall", f.ident("specify", 8)], []],
                   ["brace_block", None, [expectation]]]
        self.spec = group(example)
        self.assertFalse(self.propose()[0])
        directive = f.command("authorize", symbol("create_project"), 7)
        self.base.body.insert(1, directive)
        proof, = self.propose()[1]
        self.assertEqual(proof["calls"], [])
        self.assertEqual(proof["authorization"], dict(permission="create_project", line=7, matcher_line=11))
        self.spec = group(example, example)
        self.assertFalse(self.propose()[0])
        self.spec = group(example)
        self.base.body.insert(1, directive)
        self.assertFalse(self.propose()[0])
        self.base.body.pop(1)
        directive[2][1] = [symbol("another")]
        self.assertFalse(self.propose()[0])
        directive[2][1] = [symbol("create_project")]
        expectation[3] = f.ident("not_to")
        self.assertFalse(self.propose()[0])

    def test_dynamic_receiver_alias_or_metadata_cannot_change_the_owner(self):
        for other in (block("subject", symbol("described_class"), f.reference("Other")),
                      block("it", f.literal("run"), call(None, "stub_const", f.literal("A"))),
                      block("it", f.literal("run"), call(None, "require", f.literal("other")))):
            self.spec = group(self.include, self.subject, self.example, other)
            self.assertFalse(self.propose()[0])
        self.spec = group(self.include, self.subject, self.example)
        self.spec[1][1][1][-1][1].append(symbol("other"))
        self.assertFalse(self.propose()[0])

    def test_parser_must_return_each_expected_file_exactly_once(self):
        for trees in ([], [(PATH, self.spec), (PATH, self.spec)], [("other", self.spec)]):
            with self.assertRaises(ValueError):
                specs.propose({}, {}, {}, {}, [(f.MOUNT, self.base.mount)], set(), self.files, trees)

    def test_nonliteral_or_wrong_graphql_name_is_unresolved(self):
        field = ["call", f.call("described_class"), ["@period", ".", [10, 0]], f.ident("graphql_name", 10)]
        compare = call(None, "eq", f.literal(f.NAME))
        assertion = ["command_call", call(None, "expect", field), ["@period", ".", [11, 0]], f.ident("to"), args(compare)]
        self.spec = group(self.include, self.subject, self.example, block("it", f.literal("name"), assertion))
        self.assertTrue(self.propose()[0])
        for arg in (f.literal("OtherName"), f.call("dynamic")):
            compare[2][1][1] = [arg]
            self.assertFalse(self.propose()[0])

    def test_wrong_helper_or_missing_git_source_blocks_review(self):
        rows = {path: dict(ce_sources.source_row("spec", path, path, 1), ce_blob=oid)
                for path, oid in specs.PINS.items()}
        specs.check_dependencies(rows)
        for key in list(rows):
            with self.assertRaises(ValueError):
                specs.check_dependencies(rows | {key: rows[key] | {"ce_blob": "f"*40}})
            with self.assertRaises(ValueError):
                specs.check_dependencies({path: row for path, row in rows.items() if path != key})


if __name__ == "__main__":
    unittest.main()
