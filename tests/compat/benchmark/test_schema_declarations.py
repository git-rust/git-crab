"""Source and catalog substitutions in the F01 and D02 cross-check."""
from copy import deepcopy
import unittest

import ledger
import schema_declarations as tool


DDL = b"""CREATE TABLE projects (
    id bigint NOT NULL
);
CREATE SEQUENCE projects_id_seq
CREATE TABLE other.projects (
    id bigint NOT NULL
);
CREATE UNIQUE INDEX "ByName" ON ONLY other.projects USING btree (id);
CREATE TRIGGER mark AFTER UPDATE ON other.projects FOR EACH ROW EXECUTE FUNCTION sync();
CREATE TRIGGER mark AFTER UPDATE ON projects FOR EACH ROW EXECUTE FUNCTION sync();
CREATE FUNCTION sync() RETURNS trigger
CREATE FUNCTION lookup(p_ids bigint[], hint timestamp with time zone) RETURNS boolean
CREATE VIEW visible_projects AS
"""
TABLE = ("table", "public", "projects", "")
INDEX = ("index", "other", "projects", "ByName")
TRIGGER = ("trigger", "public", "projects", "mark")


class DeclarationTest(unittest.TestCase):
    def setUp(self):
        self.catalog = {
            TABLE: dict(kind="p"), INDEX: dict(unique=True, valid=True),
            ("table", "other", "projects", ""): dict(kind="r"),
            ("sequence", "public", "projects_id_seq", ""): {},
            ("function", "public", "", "sync()"): {},
            ("function", "public", "", "lookup(p_ids bigint[], hint timestamp with time zone)"): {},
            ("view", "public", "visible_projects", ""): {},
            TRIGGER: dict(enabled="O"),
            ("trigger", "other", "projects", "mark"): dict(enabled="O"),
        }
        self.sources = tool.declarations(DDL)
        self.rows = {key: value["line"] for key, value in self.sources.items()}

    def links(self):
        return tool.link(self.rows, self.sources, self.catalog, {TABLE: {"kind": "r"}})

    def test_exact_identity_includes_quoted_names_only_namespace_and_full_signature(self):
        records, generated = self.links()
        self.assertEqual(len(records), 9)
        self.assertEqual(generated, {})
        links = {tuple(row["catalog_key"]): row for row in records}
        self.assertEqual(links.keys(), self.catalog.keys())
        self.assertEqual(links[TABLE]["status"], "changed")
        self.assertEqual(links[INDEX]["status"], "ce_only")
        self.assertEqual(links[TRIGGER]["source"], "db/structure.sql#L10")
        self.assertIn("TRIGGER mark@2", links[TRIGGER]["id"])

    def test_wrong_namespace_cannot_substitute_for_same_object_name(self):
        self.catalog[("index", "public", "projects", "ByName")] = self.catalog.pop(INDEX)
        with self.assertRaises(ValueError):
            self.links()

    def test_wrong_trigger_table_with_unchanged_count(self):
        self.catalog[("trigger", "public", "other_table", "mark")] = self.catalog.pop(TRIGGER)
        with self.assertRaises(ValueError):
            self.links()

    def test_lexical_function_identifier_is_not_a_full_signature(self):
        key = next(k for k in self.catalog if k[3].startswith("lookup("))
        self.catalog[(*key[:3], "lookup(p_ids bigint[], hint integer)")] = self.catalog.pop(key)
        with self.assertRaises(ValueError):
            self.links()

    def test_unique_and_ordinary_indexes_are_distinct(self):
        self.catalog[INDEX]["unique"] = False
        with self.assertRaises(ValueError):
            self.links()

    def test_only_constraint_indexes_and_partition_triggers_can_be_implicit(self):
        self.catalog[("index", "public", "projects", "pkey")] = dict(unique=True, primary=True)
        with self.assertRaises(ValueError):
            self.links()
        self.catalog[("constraint", "public", "projects", "pkey")] = {"type": "p"}
        self.catalog[("table", "other", "projects", "")].update(partition=True, parents=["projects"])
        self.catalog[("trigger", "other", "projects", "extra")] = dict(enabled="O")
        with self.assertRaises(ValueError):
            self.links()
        del self.catalog[("trigger", "other", "projects", "extra")]
        _, counts = self.links()
        self.assertEqual(counts, {"constraint_indexes": 1})

    def test_inherited_trigger_requires_a_matching_parent_on_the_right_table(self):
        key = ("trigger", "other", "projects", "mark")
        del self.rows["db/structure.sql#TRIGGER mark@1"]
        del self.sources["db/structure.sql#TRIGGER mark@1"]
        self.catalog[("table", "other", "projects", "")].update(partition=True, parents=["projects"])
        self.catalog[TRIGGER].update(definition="trigger ON public.projects for each row")
        self.catalog[key].update(definition="trigger ON other.projects for each row")
        self.assertEqual(self.links()[1], {"partition_triggers": 1})
        self.catalog[("table", "other", "projects", "")]["parents"] = ["unrelated"]
        with self.assertRaises(ValueError):
            self.links()
        self.assertIn(key, self.catalog)

    def test_missing_duplicated_or_shifted_anchors_are_rejected(self):
        key = next(iter(self.rows))
        self.rows[key] += 1
        with self.assertRaises(ValueError):
            self.links()
        del self.rows[key]
        with self.assertRaises(ValueError):
            self.links()
        with self.assertRaises(ValueError):
            tool.declarations(DDL + b"CREATE TABLE projects (\n")

    def test_catalog_parser_rejects_repeated_paths_and_ambiguous_types(self):
        line = ledger.encode([*TABLE, {}])
        with self.assertRaises(ValueError):
            tool.catalog(line + line)
        for malformed in ([*TABLE, []], [1, *TABLE[1:], {}], [*TABLE[:2], {}]):
            with self.assertRaises(ValueError):
                tool.catalog(ledger.encode(malformed))

    def test_old_comparison_cannot_cover_altered_catalog_projections(self):
        other = deepcopy(self.catalog)
        comparison = tool.schema.compare(self.catalog, other)
        tool.reconcile(self.catalog, other, comparison)
        other[INDEX]["unique"] = False
        with self.assertRaises(ValueError):
            tool.reconcile(self.catalog, other, comparison)

    def test_observed_case_retains_its_catalog_fingerprint(self):
        prior = self.links()[0]
        self.catalog[TABLE]["parents"] = ["other.projects"]
        current = self.links()[0]
        different = [x["catalog_key"] for x, y in zip(current, prior, strict=True) if x != y]
        self.assertEqual(different, [TABLE])

    def test_synthetic_rows_cannot_claim_a_different_driver_or_source(self):
        key = next(iter(self.rows))
        source = f"db/structure.sql#L{self.rows[key]}"
        row = dict(kind="ce_ddl", id=key, domain="D02", suite="T05", ce_source=source)
        self.assertEqual(tool.anchors([row]), {key: self.rows[key]})
        for altered in ([row, row], [dict(row, domain="W03")], [dict(row, ce_source="unrelated.sql#L1")]):
            with self.assertRaises(ValueError):
                tool.anchors(altered)

    def test_equal_table_metadata_cannot_conceal_column_changes(self):
        left = {**self.catalog,
                ("column", "public", "projects", "id"): dict(type="bigint", ordinal=1),
                ("column", "public", "projects", "name"): dict(type="text", ordinal=2)}
        right = {TABLE: left[TABLE],
                 ("column", "public", "projects", "id"): dict(type="uuid", ordinal=1),
                 ("column", "public", "projects", "path"): dict(type="text", ordinal=2)}
        records, _ = tool.link(self.rows, self.sources, left, right)
        row = next(item for item in records if item["catalog_key"] == TABLE)
        self.assertEqual(row["status"], "changed")
        self.assertEqual(row["columns"], {"changed": 1, "ce_only": 1, "rust_only": 1})
        self.assertTrue(row["same_object_metadata"])
        self.assertNotEqual(row["ce_sha256"], row["native_sha256"])

    def test_column_types_are_not_coerced_and_order_of_catalog_is_irrelevant(self):
        key = ("column", "public", "projects", "name")
        self.catalog[key] = dict(nullable=True)
        other = dict(reversed(self.catalog.items()))
        records, _ = tool.link(self.rows, self.sources, self.catalog, other)
        self.assertEqual({row["status"] for row in records}, {"same_projection"})
        other[key] = dict(nullable=1)
        records, _ = tool.link(self.rows, self.sources, self.catalog, other)
        self.assertEqual([row["catalog_key"] for row in records if row["status"] == "changed"], [TABLE])

    def test_copied_trigger_must_match_parent_definition_and_enablement(self):
        explicit = {TRIGGER, ("table", "other", "shard", "")}
        child = ("trigger", "other", "shard", "mark")
        base = dict(enabled="O", definition="CREATE TRIGGER mark AFTER INSERT ON public.projects FOR EACH ROW")
        copy = dict(enabled="O", definition="CREATE TRIGGER mark AFTER INSERT ON other.shard FOR EACH ROW")
        entries = {TRIGGER: base, ("table", "other", "shard", ""): dict(partition=True, parents=["projects"])}
        self.assertEqual(tool.generated({**entries, child: copy}, explicit), {"partition_triggers": 1})
        for altered in (dict(copy, enabled="D"), dict(copy, definition=copy["definition"].replace("INSERT", "DELETE"))):
            with self.assertRaises((ValueError, KeyError)):
                tool.generated({**entries, child: altered}, explicit)
