"""Offline checks for T01 source links without native RSpec execution."""

from copy import deepcopy
import unittest

import ledger
import qa_source_links as links

PATH = "qa/qa/specs/features/api/one_spec.rb"
KEY = "./qa/specs/features/api/one_spec.rb[1:1]"
BLOB = "a" * 40


def source():
    return dict(kind="ce_qa_file", id=PATH, ce_source=PATH + "#L1", ce_blob=BLOB, suite="T01",
                domain="W11", routing_hint="features", disposition="needs_review", scenario_ids=[],
                required_legs=[], exclusion=None)


def target():
    return dict(source(), kind="qa", id=KEY, domain="W01", routing_hint="token",
                disposition="required", required_legs=list(ledger.LEGS))


def example():
    title = ["string_literal", ["string_content", ["@tstring_content", "a title", [7, 8]]]]
    return ["method_add_block", ["command", ["@ident", "it", [7, 4]], ["args_add_block", [title], False]],
            ["do_block", None, ["bodystmt", [], None, None, None]]]


def tree(*children):
    group = ["command_call", ["var_ref", ["@const", "RSpec", [2, 2]]], ["@period", ".", [2, 7]],
             ["@ident", "describe", [2, 8]], ["args_add_block", [], False]]
    return ["program", [["method_add_block", group, ["do_block", None, ["bodystmt", list(children), None, None, None]]]]]


class SourceLinks(unittest.TestCase):
    def test_one_static_example(self):
        self.assertEqual(links.anchor(tree(example())), (7, 2))
        item = example()
        _, ident, args = item[1]
        item[1] = ["method_add_arg", ["fcall", ident], ["arg_paren", args]]
        self.assertEqual(links.anchor(tree(item)), (7, 2))

    def test_argumentless_setup_block_is_not_an_example(self):
        setup = ["method_add_block", ["method_add_arg", ["fcall", ["@ident", "before", [3, 0]]], []],
                 ["do_block", None, ["bodystmt", [], None, None, None]]]
        self.assertEqual(links.anchor(tree(setup, example())), (7, 2))
        setup[2][2][1].append(example())
        self.assertIsNone(links.anchor(tree(setup)))

    def test_reject_ambiguous_or_dynamic_declarations(self):
        item = example()
        item[1][-1][1][0][1].append(["string_embexpr", []])
        for ast in (tree(), tree(example(), example()), tree(item), tree(["if", [], [example()], None]),
                    tree(example(), ["vcall", ["@ident", "include_examples", [10, 0]]]),
                    tree(example(), ["vcall", ["@ident", "xit", [12, 0]]])):
            with self.subTest(ast=ast):
                self.assertIsNone(links.anchor(ast))
        with self.assertRaises(ValueError):
            links.anchor(None)

    def test_exact_link_preserves_target_and_source(self):
        rows = {PATH: source()}, {KEY: target()}
        before = deepcopy(rows)
        patches, anchors, skipped = links.propose(*rows, set(), {PATH: tree(example())})
        self.assertEqual(rows, before)
        self.assertFalse(skipped)
        self.assertEqual(patches, [dict(kind="ce_qa_file", id=PATH, domain="W01",
                                        disposition="linked", target=["qa", KEY])])
        self.assertEqual(anchors[0]["line"], 7)
        self.assertEqual(anchors[0]["ce_blob"], BLOB)

    def test_ambiguous_and_missing_declarations_stay_open(self):
        for qa in ({}, {KEY: target(), KEY[:-2] + "2]": dict(target(), id=KEY[:-2] + "2]")}):
            self.assertFalse(links.propose({PATH: source()}, qa, set(), {})[0])

    def test_no_owner_or_review_override(self):
        for changes in (dict(domain="W03"), dict(routing_hint="reviewed"), dict(exclusion={}),
                        dict(scenario_ids=["a"]), dict(disposition="linked")):
            self.assertFalse(links.propose({PATH: source() | changes}, {KEY: target()}, set(), {})[0])
        self.assertFalse(links.propose({PATH: source()}, {KEY: target()}, {("ce_qa_file", PATH)}, {})[0])

    def test_wrong_declaration_index_or_depth(self):
        for key in (KEY[:-2] + "2]", KEY[:-1] + ":1]"):
            self.assertFalse(links.propose({PATH: source()}, {key: dict(target(), id=key)}, set(),
                                           {PATH: tree(example())})[0])

    def test_source_and_contract_pins(self):
        for changes in (dict(ce_blob="b" * 40), dict(ce_source=PATH + "#L2"), dict(required_legs=[]),
                        dict(suite="T02"), dict(disposition="excluded")):
            with self.assertRaises(ValueError):
                links.propose({PATH: source()}, {KEY: target() | changes}, set(), {})
        with self.assertRaises(ValueError):
            links.propose({}, {KEY: target()}, set(), {})

    def test_replaced_blob_refused(self):
        with self.assertRaises(ValueError):
            links.parse({PATH: source()}, [(PATH, b"unrelated")])
        with self.assertRaises(ValueError):
            links.parse({PATH: source()}, [])


if __name__ == "__main__":
    unittest.main()
