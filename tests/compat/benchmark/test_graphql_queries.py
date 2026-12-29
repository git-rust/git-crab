"""F01 controls for literal Query fields and resolver file identities."""
import unittest

import graphql_queries as q
import ledger
from test_graphql_mutations import command, literal, path

OWNER = "Resolvers::BoardListResolver"
FILE = "app/graphql/resolvers/board_list_resolver.rb"
KEY = "Query.boardList"


def query(*fields):
    body = [command("graphql_name", literal("Query"), line=5), *fields]
    item = ["class", ["const_ref", ["@const", "QueryType"]], path("BaseObject"), ["bodystmt", body]]
    return ["program", [["module", ["const_ref", ["@const", "Types"]], ["bodystmt", [item]]]]]


def field(name="board_list", owner=None, extras=()):
    return command("field", ["symbol_literal", ["symbol", ["@ident", name]]], ["bare_assoc_hash", [
        ["assoc_new", ["@label", "resolver:"], owner or path(OWNER)],
        ["assoc_new", ["@label", "null:"], ["var_ref", ["@kw", "true"]]], *extras]])


def inputs():
    source = dict(kind="ce_graphql", id=FILE, suite="T03", domain="W04", routing_hint="boards",
                  disposition="needs_review", ce_blob="a"*40, ce_source=FILE+"#L1",
                  scenario_ids=[], required_legs=[], exclusion=None)
    name = FILE+"#resolve@1"
    method = dict(source, kind="ce_method", id=name, ce_source=FILE+"#L21")
    target = dict(source, kind="graphql_roots", id=KEY, disposition="required", required_legs=list(ledger.LEGS),
                  ce_blob="b"*40, ce_source="public/-/graphql/introspection_result.json#L99")
    return ({FILE: source}, {name: method}, {KEY: target}, {KEY: True}, {FILE: (OWNER, 21)},
            q.mounts(query(field())), set())


class QuerySources(unittest.TestCase):
    def test_both_constant_forms(self):
        ref = path(OWNER)
        ref[1][0] = "top_const_ref"
        self.assertEqual(q.mounts(query(field(owner=ref))), q.mounts(query(field())))
        self.assertEqual(q.mounts(query(field())), {OWNER: (KEY, 9, True)})

    def test_shared_resolver_or_duplicate_key(self):
        self.assertFalse(q.mounts(query(field(), field("second"))))
        self.assertFalse(q.mounts(query(field(), field(owner=path("Resolvers::OtherResolver")))))

    def test_block_cannot_hide_shared_resolver(self):
        block = ["method_add_block", field("second"), ["do_block"]]
        self.assertFalse(q.mounts(query(block)))
        self.assertFalse(q.mounts(query(field(), block)))

    def test_dynamic_field_alias_override_and_splat(self):
        for extra in (["assoc_splat", path("Options")], ["assoc_new", ["@label", "method:"], path("Other")],
                      ["assoc_new", ["@label", "null:"], path("Other")]):
            self.assertFalse(q.mounts(query(field(extras=[extra]))))
        self.assertFalse(q.mounts(query(field(owner=["call", path(OWNER), ".", ["@ident", "new"]]))))
        self.assertFalse(q.mounts(query(field("bad__case"))))

    def test_schema_requires_explicit_query_and_unique_field(self):
        item = dict(name="boardList", type=dict(kind="OBJECT"))
        root = dict(name="Query", fields=[item])
        body = dict(queryType=dict(name="Query"), types=[root])
        schema = {"data": {"__schema": body}}
        self.assertEqual(q.fields(schema), {KEY: True})
        root["fields"].append(item)
        with self.assertRaises(ValueError):
            q.fields(schema)
        root["fields"].pop()
        body["queryType"]["name"] = "Other"
        with self.assertRaises(ValueError):
            q.fields(schema)

    def test_links_have_specific_source_and_no_execution(self):
        proposals, evidence, _ = q.propose(*inputs())
        self.assertEqual([r["kind"] for r in proposals], ["ce_graphql", "ce_method"])
        self.assertEqual([r["line"] for r in evidence], [1, 21])
        for item in evidence:
            self.assertEqual(item["target"], ["graphql_roots", KEY])
            self.assertTrue(item["source_only"])
            self.assertEqual(item["mount_line"], 9)
            self.assertNotIn("scenario_ids", item)

    def test_missing_or_different_schema_and_domain(self):
        for change in ("missing", "nonnull", "domain", "excluded", "legs", "suite"):
            args = inputs()
            if change == "missing":
                args[3].clear()
            elif change == "nonnull":
                args[3][KEY] = False
            else:
                args[2][KEY].update(dict(domain=dict(domain="W01"), excluded=dict(exclusion="review"),
                                         legs=dict(required_legs=[]), suite=dict(suite="T02"))[change])
            self.assertFalse(q.propose(*args)[0])

    def test_reserved_or_reopened_source(self):
        for change in ("duplicate", "reviewed", "shifted"):
            args = inputs()
            if change == "duplicate":
                args[4]["other.rb"] = (OWNER, 11)
            elif change == "reviewed":
                args[6].add(("ce_graphql", FILE))
            else:
                args[0][FILE]["ce_source"] = FILE+"#L99"
            self.assertFalse(q.propose(*args)[0])

    def test_no_inherited_duplicate_shifted_or_reserved_method(self):
        for change in ("inherited", "duplicate", "shifted", "reviewed"):
            args = inputs()
            name = FILE+"#resolve@1"
            if change == "inherited":
                args[4][FILE] = (OWNER, None)
            elif change == "duplicate":
                args[1][FILE+"#resolve@2"] = args[1][name]
            elif change == "shifted":
                args[1][name]["ce_source"] = FILE+"#L22"
            else:
                args[6].add(("ce_method", name))
            self.assertEqual([row["kind"] for row in q.propose(*args)[0]], ["ce_graphql"])
