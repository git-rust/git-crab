"""Keep direct mutation provenance separate from execution and review decisions."""
from copy import deepcopy
import unittest

import graphql_mutations as mutations
import ledger

OWNER = "Mutations::Projects::Create"
NAME = "ProjectCreate"
ROOT = "Mutation.projectCreate"
PATH = "app/graphql/mutations/projects/create.rb"


def path(name):
    first, *rest = name.split("::")
    node = ["var_ref", ["@const", first]]
    for part in rest:
        node = ["const_path_ref", node, ["@const", part]]
    return node


def command(name, *args, line=9):
    return ["command", ["@ident", name, [line, 4]], ["args_add_block", list(args), False]]


def literal(name):
    return ["string_literal", ["string_content", ["@tstring_content", name]]]


def tree(*commands):
    body = [command("graphql_name", literal("Mutation"), line=5),
            command("include", path("Gitlab::Graphql::MountMutation")), *commands]
    item = ["class", ["const_ref", ["@const", "MutationType"]], path("BaseObject"), ["bodystmt", body]]
    module = ["module", ["const_ref", ["@const", "Types"]], ["bodystmt", [item]]]
    return ["program", [module]]


def controls():
    source = dict(kind="ce_graphql", id=PATH, suite="T03", domain="W02", routing_hint="projects",
                  disposition="needs_review", ce_blob="a"*40, scenario_ids=[], required_legs=[], exclusion=None)
    target = dict(source, kind="graphql_roots", id=ROOT, disposition="required", required_legs=list(ledger.LEGS),
                  ce_blob="b"*40, ce_source="public/-/graphql/introspection_result.json#L234")
    arg = dict(kind="INPUT_OBJECT", name=NAME + "Input", ofType=None)
    field = dict(type=dict(kind="OBJECT", name=NAME + "Payload", ofType=None),
                 args=[dict(name="input", type=dict(kind="NON_NULL", name=None, ofType=arg))])
    return {PATH: source}, {ROOT: target}, {ROOT: field}, {PATH: (OWNER, 6, NAME)}, {OWNER: 9}, set()


class MutationLinks(unittest.TestCase):
    def test_literal_direct_owner(self):
        direct = command("mount_mutation", path(OWNER))
        self.assertEqual(mutations.mounts(tree(direct)), {OWNER: 9})
        self.assertEqual(mutations.literal_name([command("graphql_name", literal(NAME))]), (9, NAME))

    def test_only_known_non_naming_options(self):
        def options(key):
            return ["bare_assoc_hash", [["assoc_new", ["@label", key], ["var_ref", ["@kw", "true"]]]]]

        for key in ("experiment:", "scopes:", "deprecated:", "calls_gitaly:"):
            item = command("mount_mutation", path(OWNER), options(key))
            self.assertEqual(mutations.mounts(tree(item)), {OWNER: 9})
        for arg in (options("name:"), options("mutation:"), ["bare_assoc_hash", [["assoc_splat", []]]]):
            self.assertFalse(mutations.mounts(tree(command("mount_mutation", path(OWNER), arg))))

    def test_alias_indirect_or_multiple_mounts_do_not_link(self):
        direct = command("mount_mutation", path(OWNER))
        alias = command("mount_aliased_mutation", literal("Other"), path(OWNER))
        for items in ((direct, direct), (alias,), (direct, alias), (["if", [], [direct], None],),
                      (command("mount_mutation", ["method_add_arg", []]),)):
            self.assertFalse(mutations.mounts(tree(*items)))

    def test_ambiguous_or_interpolated_graphql_name(self):
        value = literal(NAME)
        call = command("graphql_name", value)
        self.assertIsNone(mutations.literal_name([call, call]))
        value[1].append(["string_embexpr", []])
        self.assertIsNone(mutations.literal_name([call]))

    def test_source_and_target_unchanged(self):
        args = controls()
        before = deepcopy(args)
        patches, proof, skipped = mutations.propose(*args)
        self.assertEqual(args, before)
        self.assertEqual(patches, [dict(kind="ce_graphql", id=PATH, disposition="linked", target=["graphql_roots", ROOT])])
        self.assertEqual((proof[0]["line"], proof[0]["mount_line"], proof[0]["owner"]), (6, 9, OWNER))
        self.assertTrue(proof[0]["source_only"])
        self.assertFalse(skipped)

    def test_input_and_payload_must_both_agree(self):
        for field in ("type", "name", "ofType", "extra"):
            args = controls()
            spec = args[2][ROOT]
            if field == "type":
                spec["type"]["name"] = NAME + "Result"
            elif field == "extra":
                spec["args"].append(spec["args"][0])
            else:
                spec["args"][0]["type"][field] = "changed"
            self.assertFalse(mutations.propose(*args)[0])

    def test_ambiguous_class_or_field_and_unmounted_source(self):
        for declaration in ((OWNER, 12, "OtherName"), ("Mutations::Other", 12, NAME)):
            args = controls()
            args[3]["other.rb"] = declaration
            self.assertFalse(mutations.propose(*args)[0])
        for index in (1, 2, 3, 4):
            args = controls()
            args[index].clear()
            self.assertFalse(mutations.propose(*args)[0])

    def test_preserve_reserved_rows_and_denied_targets(self):
        args = controls()
        args[5].add(("ce_graphql", PATH))
        self.assertFalse(mutations.propose(*args)[0])
        for patch in (dict(scenario_ids=["existing"]), dict(suite="T02"), dict(routing_hint="reviewed"),
                      dict(disposition="linked"), dict(required_legs=["A"])):
            args = controls()
            args[0][PATH].update(patch)
            self.assertFalse(mutations.propose(*args)[0])
        for patch in (dict(domain="W03"), dict(exclusion={}), dict(required_legs=["A"]), dict(suite="T01")):
            args = controls()
            args[1][ROOT].update(patch)
            self.assertFalse(mutations.propose(*args)[0])

    def test_no_guessing_acronyms(self):
        args = controls()
        args[3][PATH] = (OWNER, 6, "APIKey")
        self.assertEqual(mutations.propose(*args)[2]["unsupported_name"], 1)


METHOD = PATH+"#resolve@1"


def method_args():
    args = controls()
    row = args[0][PATH]
    row.update(ce_source=PATH+"#L1", disposition="linked", target=["graphql_roots", ROOT],
               routing_hint="reviewed")
    args[5].add(("ce_graphql", PATH))
    method = dict(kind="ce_method", id=METHOD, suite="T03", domain="W02", ce_source=PATH+"#L26",
                  disposition="needs_review", routing_hint="projects", exclusion=None, required_legs=[], scenario_ids=[])
    return args, dict(resolvers={PATH: 26}, methods={METHOD: method})


class MutationMethods(unittest.TestCase):
    def test_direct_instance_definition(self):
        node = ["def", ["@ident", "resolve", [26, 8]], ["params"], ["bodystmt", []]]
        self.assertEqual(mutations.resolver([node]), 26)
        for body in ([], [node, node], [["defs", ["var_ref"], ["@period"], node[1]]],
                     [["if", ["var_ref"], [node], None]], [["def", ["@ident", "resolve!", [26, 8]]]]):
            self.assertIsNone(mutations.resolver(body))

    def test_checked_source_method_is_not_an_execution(self):
        args, kw = method_args()
        before = deepcopy((args, kw))
        patches, proof, skipped = mutations.propose(*args, **kw)
        self.assertEqual(before, (args, kw))
        self.assertEqual(patches, [dict(kind="ce_method", id=METHOD, disposition="linked",
                                      target=["graphql_roots", ROOT])])
        self.assertEqual(proof[0]["line"], 26)
        self.assertEqual(proof[0]["graphql_name_line"], 6)
        self.assertEqual(proof[0]["mount_line"], 9)
        self.assertEqual(proof[0]["ce_blob"], "a"*40)
        self.assertTrue(proof[0]["source_only"])
        self.assertFalse(skipped)

    def test_wrong_method_row_or_line_not_linked(self):
        for update in (dict(id=METHOD+"x"), dict(disposition="support"), dict(domain="W11"),
                       dict(suite="T02"), dict(routing_hint="reviewed"), dict(required_legs=["A"]),
                       dict(ce_source=PATH+"#L25"), dict(scenario_ids=["other"]), dict(exclusion={})):
            args, kw = method_args()
            kw["methods"][METHOD].update(update)
            with self.subTest(update=update):
                self.assertFalse(mutations.propose(*args, **kw)[0])

    def test_previously_linked_file_still_requires_mount_and_schema(self):
        for action in ("target", "type", "mount", "source", "review"):
            args, kw = method_args()
            if action == "target":
                args[0][PATH]["target"][-1] += "Other"
            elif action == "type":
                args[2][ROOT]["type"]["name"] = "OtherPayload"
            elif action == "mount":
                args[4].clear()
            elif action == "source":
                args[0][PATH]["ce_source"] = "other.rb#L1"
            else:
                args[5].clear()
            with self.subTest(action=action):
                self.assertFalse(mutations.propose(*args, **kw)[0])

    def test_duplicate_absent_or_reserved_method_not_linked(self):
        for action in ("second", "method", "missing", "reserved"):
            args, kw = method_args()
            if action == "second":
                kw["methods"][PATH+"#resolve@2"] = {}
            elif action == "method":
                kw["resolvers"].clear()
            elif action == "missing":
                kw["methods"].clear()
            else:
                args[5].add(("ce_method", METHOD))
            with self.subTest(action=action):
                self.assertFalse(mutations.propose(*args, **kw)[0])


if __name__ == "__main__":
    unittest.main()
