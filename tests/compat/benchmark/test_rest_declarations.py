"""F01 links require an exact CE declaration and a matching registered path."""
from copy import deepcopy
import unittest

import ledger
import rest
import rest_declarations as routes

PATH = "lib/api/branches.rb"
ROUTE = "GET /projects/:id/repository/branches"
NAME = PATH + "#get ':id/repository/branches'@1"
BLOB = "a" * 40


def block(name, path, *body):
    arg = ["string_literal", ["string_content", ["@tstring_content", path, [7, 10]]]]
    call = ["command", ["@ident", name, [7, 6]], ["args_add_block", [arg], False]]
    return ["method_add_block", call, ["do_block", None, ["bodystmt", list(body), None, None, None]]]


def pathless(name, *options):
    item = block(name, "/")
    if options:
        pairs = [["assoc_new", ["@label", key + ":", [7, 10]],
                  ["symbol_literal", ["symbol", ["@ident", value, [7, 30]]]]] for key, value in options]
        item[1][2][1] = [["bare_assoc_hash", pairs]]
    else:
        item[1] = ["method_add_arg", ["fcall", item[1][1]], []]
    return item


def controls():
    row = dict(kind="ce_api_route", id=NAME, suite="T02", routing_hint="projects", disposition="needs_review", domain="W03",
               ce_source=PATH + "#L7", scenario_ids=[], exclusion=None, required_legs=[])
    target = dict(row, kind="rest", id=ROUTE, disposition="required", ce_blob=BLOB,
                  route_catalog=rest.CAPTURE, required_legs=list(ledger.LEGS))
    link = dict(route=ROUTE, line=7, path=PATH, owner="API::Branches", mounts=[255], ce_blob="b"*40)
    return {NAME: row}, {ROUTE: target}, [link], set()


class StaticRoutes(unittest.TestCase):
    def test_only_direct_base_in_static_modules(self):
        def name(value):
            return ["const_ref", ["@const", value, [3, 4]]]

        parent = ["const_path_ref", ["top_const_ref", name("API")[1]], name("Base")[1]]
        body = [block("get", "branches")]
        item = ["class", name("Branches"), parent, ["bodystmt", body]]
        scope = ["module", name("API"), ["bodystmt", [item]]]
        self.assertEqual(list(routes.classes([scope])), [("API::Branches", body)])
        for base in (None, name("Base"), ["const_path_ref", name("API"), name("Base")[1]]):
            item[2] = base
            self.assertFalse(list(routes.classes([scope])))

    def test_mount_namespace_boundaries(self):
        lines = [""] * 467
        lines[67] = "    version 'v4', using: :path"
        lines[230], lines[465] = "    namespace do", "    end"
        lines[236] = lines[255] = lines[466] = "      mount ::API::Branches"
        lines[256] = "        mount ::API::Nested"
        lines[257] = "      mount ::API::Indirect if enabled?"
        self.assertEqual(routes.mounts("\n".join(lines).encode()), {"API::Branches": [237, 256]})
        lines[230] = "    namespace :internal do"
        for data in (b"", "\n".join(lines).encode()):
            with self.assertRaises(ValueError):
                routes.mounts(data)

    def test_nested_parameters_and_root(self):
        get = block("get", "/")
        items = [block("resource", "projects", block("resource", ":id/repository/branches", get))]
        self.assertEqual(list(routes.methods(items)), [(7, ROUTE)])

    def test_segment_preserves_parameters_and_direct_parent(self):
        read = block("get", "/lists/:list_id")
        board = block("segment", ":id/boards/:board_id", read)
        for parent in ("groups", "projects"):
            wrapped = block("resource", parent, board)
            self.assertEqual(list(routes.methods([wrapped])),
                             [(7, f"GET /{parent}/:id/boards/:board_id/lists/:list_id")])

    def test_segment_must_be_one_static_string(self):
        segment = block("segment", ":id", pathless("get"))
        for extra in (["splat", ["vcall"]], ["bare_assoc_hash", []], segment[1][2][1][0]):
            wrapped = deepcopy(segment)
            wrapped[1][2][1].append(extra)
            self.assertFalse(list(routes.methods([wrapped])))
        segment[1][2][1][0][1].append(["string_embexpr", []])
        self.assertFalse(list(routes.methods([segment])))

    def test_route_param_adds_a_named_parameter(self):
        param = block("route_param", "id", block("resource", "users", pathless("get")))
        wrapped = block("resource", "organizations", param)
        self.assertFalse(list(routes.methods([wrapped])))
        args = param[1][2][1]
        args[0] = ["symbol_literal", ["symbol", ["@ident", "id", [2, 3]]]]
        self.assertEqual(list(routes.methods([wrapped])), [(7, "GET /organizations/:id/users")])
        integer = ["assoc_new", ["@label", "type:", [2, 7]], ["var_ref", ["@const", "Integer", [2, 12]]]]
        desc = ["assoc_new", ["@label", "desc:", [2, 20]], block("get", "Organization ID")[1][2][1][0]]
        args.append(["bare_assoc_hash", [integer, desc]])
        self.assertEqual(list(routes.methods([wrapped])), [(7, "GET /organizations/:id/users")])
        for bad in ("other:", "desc:", "requirements:"):
            integer[1][1] = bad
            self.assertFalse(list(routes.methods([wrapped])))

    def test_segment_and_ordinary_declarations_can_collide(self):
        items = [block("segment", "projects/:id", block("get", "repository/branches")),
                 block("resource", "projects", block("get", ":id/repository/branches"))]
        self.assertEqual(list(routes.methods(items)), [(7, ROUTE)] * 2)
        sources, targets, links, reviewed = controls()
        links.append(dict(links[0], line=11))
        self.assertFalse(routes.propose(sources, targets, links, reviewed)[0])

    def test_bare_verbs_require_an_explicit_resource_path(self):
        for verb in sorted(routes.VERBS):
            item = pathless(verb)
            with self.subTest(verb=verb):
                self.assertFalse(list(routes.methods([item])))
                wrapped = block("resources", "projects", block("namespace", ":id/repository/branches", item))
                self.assertEqual(list(routes.methods([wrapped])), [(7, verb.upper() + " " + ROUTE.split(" ")[1])])

    def test_symbol_metadata_does_not_change_the_path(self):
        item = pathless("get", ("feature_category", "source_code_management"), ("urgency", "low"))
        self.assertEqual(list(routes.methods([block("resource", "projects/:id/repository/branches", item)])),
                         [(7, ROUTE)])

    def test_unknown_keywords_computed_values_and_optional_arguments_stay_unresolved(self):
        computed = pathless("get", ("urgency", "low"))
        computed[1][2][1][0][1][0][2] = ["vcall", ["@ident", "rate", [7, 30]]]
        indirect = pathless("get")
        indirect[1][1][0] = "call"
        args = pathless("get")
        args[1][2] = ["arg_paren", None]
        items = [computed, indirect, args, pathless("get", ("format", "xml")), pathless("other"),
                 pathless("get", ("urgency", "low"), ("urgency", "high"))]
        self.assertFalse(list(routes.methods([block("resource", "projects", *items)])))

    def test_bare_and_slash_duplicates_prevent_linking(self):
        nodes = [block("resource", "projects/:id/repository/branches", pathless("get"), block("get", "/"))]
        self.assertEqual(list(routes.methods(nodes)), [(7, ROUTE), (7, ROUTE)])
        sources, targets, links, prior = controls()
        links.append(dict(links[0], line=8))
        self.assertFalse(routes.propose(sources, targets, links, prior)[0])

    def test_reject_dynamic_or_indirect_dispatch(self):
        item = block("get", ":id/repository/branches")
        dynamic = deepcopy(item)
        dynamic[1][2][1][0][1].append(["string_embexpr", []])
        for node in (block("each", "projects", item), block("resource", "projects", dynamic),
                     ["if", [], [item], None], block("scope", "projects", item),
                     block("resource", "projects", block("get", "a//b"))):
            self.assertFalse(list(routes.methods([node])))

    def test_link_preserves_both_rows(self):
        args = controls()
        before = deepcopy(args)
        patches, evidence, skipped = routes.propose(*args)
        self.assertEqual(args, before)
        self.assertEqual(patches, [dict(kind="ce_api_route", id=NAME, disposition="linked", target=["rest", ROUTE])])
        self.assertEqual(evidence[0]["line"], 7)
        self.assertTrue(evidence[0]["source_only"])
        self.assertFalse(skipped)

    def test_no_alias_or_line_inference(self):
        for override in (dict(line=8), dict(path="lib/api/private.rb"), dict(route=ROUTE.replace(":id", ":project")),
                         dict(route=ROUTE.replace("GET", "POST")), dict(mounts=[])):
            args = controls()
            args[2][0].update(override)
            self.assertEqual(routes.propose(*args)[0], [])

    def test_ambiguous_target_or_lexical_source_is_unresolved(self):
        args = controls()
        args[2].append(dict(args[2][0], line=9))
        self.assertFalse(routes.propose(*args)[0])
        args = controls()
        args[2].append(dict(args[2][0], route=ROUTE + "/:branch"))
        self.assertFalse(routes.propose(*args)[0])

    def test_reviewed_owner_or_unsupported_target_is_preserved(self):
        args = controls()
        args[3].add(("ce_api_route", NAME))
        self.assertFalse(routes.propose(*args)[0])
        for edits in (dict(domain="W02"), dict(required_legs=["A"]), dict(exclusion={}),
                      dict(disposition="excluded"), dict(route_catalog="other")):
            args = controls()
            args[1][ROUTE].update(edits)
            self.assertFalse(routes.propose(*args)[0])

    def test_shared_fallback_domain_is_not_ownership_evidence(self):
        for side, key in ((0, NAME), (1, ROUTE)):
            args = controls()
            args[0][NAME]["domain"] = args[1][ROUTE]["domain"] = "W11"
            args[side][key]["routing_hint"] = "unclassified"
            self.assertFalse(routes.propose(*args)[0])

    def test_declared_source_bindings_are_not_overwritten(self):
        for edits in (dict(scenario_ids=["existing"]), dict(exclusion={}), dict(disposition="support"),
                      dict(required_legs=["B"]), dict(suite="T03"), dict(routing_hint="reviewed")):
            args = controls()
            args[0][NAME].update(edits)
            self.assertFalse(routes.propose(*args)[0])


class InheritedPaths(unittest.TestCase):
    @staticmethod
    def wrapper(name, *body):
        item = pathless(name)
        item[2][2][1] = list(body)
        return item

    def test_anonymous_wrappers_keep_parent_path_and_sibling_scope(self):
        for kind in ("namespace", "resource"):
            group = self.wrapper(kind, block("get", ":id/repository/branches"), pathless("post"))
            parent = block("resource", "projects", group, block("delete", ":id"))
            self.assertEqual(list(routes.methods([parent])),
                             [(7, ROUTE), (7, "POST /projects"), (7, "DELETE /projects/:id")])

    def test_no_root_fallback_or_dynamic_wrapper(self):
        child = block("get", ":id/repository/branches")
        self.assertFalse(list(routes.methods([self.wrapper("resource", child)])))
        computed = self.wrapper("namespace", child)
        computed[1][2] = ["arg_paren", ["vcall", ["@ident", "path", [1, 0]]]]
        parameterized = self.wrapper("resource", child)
        parameterized[2][1] = ["block_var"]
        conditional = self.wrapper("resource", ["if", [], [child], None])
        items = [computed, parameterized, conditional, self.wrapper("helpers", child),
                 self.wrapper("before", child), self.wrapper("segment", child)]
        self.assertFalse(list(routes.methods([block("resource", "projects", *items)])))

    def test_anonymous_wrapper_cannot_hide_a_duplicate(self):
        child = block("get", ":id/repository/branches")
        parent = block("resource", "projects", child, self.wrapper("namespace", child))
        self.assertEqual(list(routes.methods([parent])), [(7, ROUTE), (7, ROUTE)])

    @staticmethod
    def nested():
        def ref(name):
            return ["const_ref", ["@const", name, [3, 5]]]

        base = ["const_path_ref", ["top_const_ref", ref("API")[1]], ref("Base")[1]]
        body = [block("resource", "integrations", pathless("post"))]
        child = ["class", ref("Subscriptions"), base, ["bodystmt", body]]
        inner = ["module", ref("JiraForge"), ["bodystmt", [child]]]
        parent = ["class", ref("Integrations"), None, ["bodystmt", [inner]]]
        tree = ["module", ref("API"), ["bodystmt", [parent]]]
        return tree, parent, child

    def test_nested_class_in_a_reopened_owner_preserves_its_module(self):
        tree, _, child = self.nested()
        mounted = {"API::Integrations": [318], "API::Integrations::JiraForge::Subscriptions": [324]}
        self.assertEqual(list(routes.classes([tree], mounted)),
                         [("API::Integrations::JiraForge::Subscriptions", child[3][1])])

    def test_missing_outer_mount_or_unrelated_superclass_cannot_supply_a_prefix(self):
        tree, parent, child = self.nested()
        for mounted in ({}, {"Other::Integrations": [318]}, {"API::Integrations": []}):
            self.assertFalse(list(routes.classes([tree], mounted)))
        parent[2] = ["var_ref", ["@const", "Other", [1, 0]]]
        self.assertFalse(list(routes.classes([tree], {"API::Integrations": [318]})))
        parent[2] = None
        child[2] = ["var_ref", ["@const", "Base", [3, 0]]]
        self.assertFalse(list(routes.classes([tree], {"API::Integrations": [318]})))

    def test_reopened_parent_mount_does_not_register_an_unmounted_child(self):
        from unittest.mock import patch
        tree, _, _ = self.nested()
        mounted = {"API::Integrations": [318], "API::Integrations::JiraConnect::Subscriptions": [322]}
        path = "lib/api/integrations/jira_forge/subscriptions.rb"
        files = {path: {"ce_blob": BLOB}}
        with (patch.object(routes.rest, "git_blob", return_value=b""),
              patch.object(routes, "mounts", return_value=mounted),
              patch.object(routes, "nested_mounts", return_value={}),
              patch.object(routes.ruby_sources, "parse", return_value={path: ["program", [tree]]})):
            self.assertFalse(routes.collect(None, files, [path]))
            mounted["API::Integrations::JiraForge::Subscriptions"] = [324]
            item, = routes.collect(None, files, [path])
        self.assertEqual(item["mounts"], [324])
        self.assertEqual(item["route"], "POST /integrations")

    def test_outer_owner_is_not_the_endpoint(self):
        tree, parent, child = self.nested()
        parent[3][1] = [block("get", "wrong"), ["if", [], [child], None]]
        self.assertFalse(list(routes.classes([tree], {"API::Integrations": [318]})))


class NestedMounts(unittest.TestCase):
    def setUp(self):
        self.name = "API::Ml::Mlflow"
        self.entry = self.name+"::Entrypoint"
        self.owner = self.name+"::Runs"
        self.mounts = {self.entry: [464]}
        self.file = [""]*59
        self.file[10] = "        MLFLOW_API_PREFIX = ':id/ml/mlflow/api/2.0/mlflow/'"
        self.file[42] = "        resource :projects, requirements: ::API::NAMESPACE_OR_PROJECT_REQUIREMENTS do"
        self.file[47] = "          namespace MLFLOW_API_PREFIX do"
        self.file[48:53] = ["            mount ::"+self.name+"::"+child
                            for child in ("Experiments", "Metrics", "ModelVersions", "Runs", "RegisteredModels")]
        self.file[53] = "          end"

    def nested(self):
        return routes.entrypoint(self.file, self.name, self.mounts, 43)

    def test_entrypoint_reaches_literal_action_and_preserves_both_anchors(self):
        via = self.nested()[self.owner]
        self.assertEqual(via["line"], 52)
        self.assertEqual(via["parent"], self.entry)
        self.assertEqual(via["mounts"], [464])
        body = [block("resource", "runs", block("post", "create"))]
        self.assertEqual(list(routes.methods(body, via["prefix"])),
                         [(7, "POST /projects/:id/ml/mlflow/api/2.0/mlflow/runs/create")])

    def test_entrypoint_must_be_mounted_once_and_children_must_not_conflict(self):
        for mounts in ({}, {self.entry: [464, 465]}, {self.entry: [464], self.owner: [245]}):
            with self.subTest(mounts=mounts), self.assertRaises(ValueError):
                routes.entrypoint(self.file, self.name, mounts, 43)

    def test_conditional_dynamic_duplicate_or_unrelated_mount_blocks_the_whole_entrypoint(self):
        original = self.file[51]
        for line in (original+" if enabled?", original+"()", self.file[50],
                     original.replace("Mlflow", "MlflowArtifacts"), "            mount child"):
            with self.subTest(line=line), self.assertRaises(ValueError):
                self.file[51] = line
                self.nested()

    def test_dynamic_prefix_or_changed_enclosing_blocks_are_rejected(self):
        for index in (10, 42, 47, 53):
            lines = self.file.copy()
            lines[index] += " if enabled?"
            with self.subTest(index=index), self.assertRaises(ValueError):
                routes.entrypoint(lines, self.name, self.mounts, 43)

    def test_independently_pinned_entrypoint_bytes_are_required(self):
        from unittest.mock import patch
        files = {name: {"ce_blob": pin} for name, (pin, _, _) in routes.ENTRYPOINTS.items()}
        with patch.object(routes.rest, "git_blob", return_value=b"changed"), self.assertRaises(ValueError):
            routes.nested_mounts(None, files, self.mounts)

    def test_artifacts_have_a_separate_prefix_and_no_wildcard_inference(self):
        name = self.name+"Artifacts"
        lines = self.file.copy()
        lines[10] = lines[10].replace("2.0/mlflow/", "2.0/mlflow-artifacts/")
        lines[48:54] = ["            mount ::"+name+"::Artifacts", "          end"]
        result = routes.entrypoint(lines, name, {name+"::Entrypoint": [465]}, 43)
        via = result[name+"::Artifacts"]
        self.assertEqual(via["prefix"], "/projects/:id/ml/mlflow/api/2.0/mlflow-artifacts")
        self.assertEqual(list(routes.methods([block("get", "artifacts/:id/*path")], via["prefix"])), [])
        lines[10] = self.file[10]
        with self.assertRaises(ValueError):
            routes.entrypoint(lines, name, {name+"::Entrypoint": [465]}, 43)


if __name__ == "__main__":
    unittest.main()
