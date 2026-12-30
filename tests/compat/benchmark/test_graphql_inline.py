"""F01 controls for Query fields backed by methods on the type itself."""
import unittest

import graphql_inline as inline
import graphql_queries as query
import ledger
from test_graphql_mutations import command, path
from test_graphql_queries import query as query_tree

KEY = "Query.milestone"
METHOD = query.ROOT + "#milestone@1"


def candidate():
    symbol = ["symbol_literal", ["symbol", ["@ident", "milestone"]]]
    nullable = ["assoc_new", ["@label", "null:"], ["var_ref", ["@kw", "true"]]]
    field = command("field", symbol, path("Types::MilestoneType"), ["bare_assoc_hash", [nullable]], line=139)
    keywords = [[["@label", "id:"], False], [["@label", "lookahead:"], False]]
    method = ["def", ["@ident", "milestone", [339, 8]],
              ["paren", ["params", None, None, None, None, keywords, None, None]]]
    return field, method


def inputs():
    source = dict(kind="ce_graphql", id=query.ROOT, ce_blob=inline.BLOB, ce_source=query.ROOT+"#L1",
                  domain="W11", suite="T03", disposition="needs_review", routing_hint="ce_file",
                  required_legs=[], scenario_ids=[], exclusion=None)
    method = dict(source, kind="ce_method", id=METHOD, domain="W04", ce_source=query.ROOT+"#L339")
    method.pop("ce_blob")
    root = dict(method, kind="graphql_roots", id=KEY, disposition="required", required_legs=list(ledger.LEGS),
                ce_blob="b"*40, ce_source="public/-/graphql/introspection_result.json#L385509")
    return source, {METHOD: method}, {KEY: root}, {KEY: True}, query_tree(*candidate()), set()


class InlineMethodReview(unittest.TestCase):
    def test_method_link_preserves_legs_and_no_cases(self):
        args = inputs()
        patches, anchors, _ = inline.propose(*args)
        self.assertEqual(patches, [dict(id=METHOD, kind="ce_method", disposition="linked",
                                        target=["graphql_roots", KEY])])
        self.assertEqual(anchors[0]["line"], 339)
        self.assertEqual(anchors[0]["mount_line"], 139)
        self.assertEqual(anchors[0]["keywords"], ["id", "lookahead"])
        self.assertEqual(anchors[0]["ce_blob"], inline.BLOB)
        self.assertEqual(args[2][KEY]["required_legs"], list(ledger.LEGS))
        self.assertNotIn("scenario_ids", anchors[0])

    def test_wrong_query_blob_or_file(self):
        for change in (dict(ce_blob="a"*40), dict(id="different"), dict(ce_source=query.ROOT+"#L2")):
            args = inputs()
            args[0].update(change)
            with self.assertRaises(ValueError):
                inline.propose(*args)

    def test_ambiguous_declarations_including_block_fields(self):
        field, method = candidate()
        for extra in (field, ["method_add_block", field, ["do_block"]], method):
            self.assertEqual(inline.propose(*inputs()[:4], query_tree(field, method, extra), set())[0], [])

    def test_no_default_shadow_or_different_location(self):
        for change in ("default", "anonymous", "different", "shifted", "missing"):
            field, method = candidate()
            params = method[2][1]
            if change == "default":
                params[5][0][1] = ["var_ref", ["@kw", "nil"]]
            elif change == "anonymous":
                params[6] = ["kwrest_param", None]
            elif change == "different":
                params[5][1][0][1] = "other:"
            elif change == "shifted":
                method[1][2][0] += 1
            else:
                params[5].pop()
            self.assertEqual(inline.propose(*inputs()[:4], query_tree(field, method), set())[0], [])

    def test_field_with_changed_location_or_dispatch(self):
        for change in ("shift", "alias", "resolver", "splat"):
            field, method = candidate()
            if change == "shift":
                field[1][2][0] += 1
            else:
                field[2][1][-1][1].append(["assoc_splat", []] if change == "splat" else
                                           ["assoc_new", ["@label", change+":"], []])
            self.assertEqual(inline.propose(*inputs()[:4], query_tree(field, method), set())[0], [])

    def test_method_must_be_unique_available_and_at_exact_line(self):
        for change in ("duplicate", "reserved", "missing", "line", "kind"):
            args = inputs()
            if change == "duplicate":
                args[1][query.ROOT+"#milestone@2"] = args[1][METHOD]
            elif change == "reserved":
                args[-1].add(("ce_method", METHOD))
            elif change == "missing":
                args[1].clear()
            elif change == "line":
                args[1][METHOD]["ce_source"] = query.ROOT+"#L338"
            else:
                args[1][METHOD]["kind"] = "ce_file"
            self.assertEqual(inline.propose(*args)[0], [])

    def test_cross_domain_or_incomplete_target(self):
        for change in (dict(domain="W03"), dict(disposition="linked"), dict(required_legs=[]),
                       dict(id="Query.note"), dict(suite="T02"), dict(exclusion="reviewed")):
            args = inputs()
            args[2][KEY].update(change)
            self.assertEqual(inline.propose(*args)[0], [])

    def test_missing_or_different_nullability(self):
        for schema in ({}, {KEY: False}, {KEY: 1}):
            args = inputs()
            self.assertEqual(inline.propose(*args[:3], schema, *args[4:])[0], [])

    def test_without_parameters(self):
        self.assertEqual(inline.keywords(["params", None, None, None, None, None, None, None]), ())
        self.assertIsNone(inline.keywords(["params", [["@ident", "id"]], None, None, None, None, None, None]))
