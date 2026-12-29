"""One literal splat route needs a unique mount, source, request heading and captured target."""
from copy import deepcopy
import unittest
from unittest.mock import patch

import ce_sources
import inventory
import ledger
import rest
import rest_declarations as routes
import rest_wildcards as links

PATH = "lib/api/maven_packages.rb"
OWNER = "API::MavenPackages"
SPEC = "spec/requests/api/maven_packages_spec.rb"
SEGMENT = ":id/packages/maven/*path/:file_name"
ROUTE = "GET /projects/" + SEGMENT
KEY = f"{PATH}#get '{SEGMENT}'@1"
SOURCE = f"""module API
  class MavenPackages < ::API::Base
    resource :projects do
      get '{SEGMENT}' do
      end
    end
  end
end
""".encode()


def const(name):
    return ["@const", name, [2, 8]]


def block(call, *statements):
    return ["method_add_block", call, ["do_block", None, ["bodystmt", list(statements), None, None, None]]]


def command(name, value, *body, line=4):
    literal = ["string_literal", ["string_content", ["@tstring_content", value, [line, 12]]]]
    return block(["command", ["@ident", name, [line, 6]], ["args_add_block", [literal], False]], *body)


def tree(*body, owner="MavenPackages", base=True):
    parent = ["const_path_ref", ["top_const_ref", const("API")], const("Base")]
    cls = ["class", ["const_ref", const(owner)], parent if base else None,
           ["bodystmt", list(body), None, None, None]]
    scope = ["module", ["const_ref", const("API")], ["bodystmt", [cls], None, None, None]]
    return ["program", [scope]]


def spec(*groups, owner="MavenPackages"):
    name = ["const_path_ref", ["var_ref", const("API")], const(owner)]
    call = ["command_call", ["var_ref", const("RSpec")], ["@period", ".", [1, 5]],
            ["@ident", "describe", [1, 6]], ["args_add_block", [name], False]]
    return ["program", [block(call, *groups)]]


class Paths(unittest.TestCase):
    def test_namespace_and_suffix_are_literal(self):
        handler = command("get", ":module_version.info")
        root = command("namespace", ":id/packages/go/*module_name/@v", handler, line=3)
        rows = list(links.handlers([command("resource", "projects", root, line=2)]))
        self.assertEqual(rows, [(4, "GET /projects/:id/packages/go/*module_name/@v/:module_version.info", [2, 3])])

    def test_chained_splats_retain_order(self):
        route = "download/*package_name/*package_version/*package_filename"
        self.assertEqual(list(links.handlers([command("get", route)])), [(4, "GET /" + route, [])])

    def test_optional_malformed_and_repeated_parameters_stay_open(self):
        for value in ("packages/:path", "*", "**path", "*path.txt", "a//b/*path", "*path/*path",
                      ":path/*path", "../*path", "(*path/):file", "*version(/)", "*name?x=y", "prefix*path"):
            with self.subTest(value=value):
                self.assertFalse(list(links.handlers([command("get", value)])))

    def test_indirect_conditional_and_computed_routes(self):
        handler = command("get", SEGMENT)
        wrap = ["if", ["vcall", ["@ident", "enabled?", [1, 3]]], [handler], None]
        for node in (wrap, command("each", "projects", handler), command("helpers", "other", handler)):
            self.assertFalse(list(links.handlers([node])))
        handler[1][2][1][0][1].append(["string_embexpr", []])
        self.assertFalse(list(links.handlers([handler])))

    def test_extra_positional_and_dynamic_options_are_not_paths(self):
        for arg in (["vcall", ["@ident", "other", [4, 17]]], ["bare_assoc_hash", [["assoc_splat", []]]],
                    ["bare_assoc_hash", [["assoc_new", ["@label", "path:", [4, 21]], ["vcall", []]]]]):
            handler = command("get", SEGMENT)
            handler[1][2][1].append(arg)
            self.assertFalse(list(links.handlers([handler])))

    def test_requirements_accept_static_references_only(self):
        handler = command("get", SEGMENT)
        ref = ["var_ref", const("MAVEN_ENDPOINT_REQUIREMENTS")]
        pair = ["assoc_new", ["@label", "requirements:", [4, 20]], ref]
        handler[1][2][1].append(["bare_assoc_hash", [pair]])
        self.assertEqual(list(links.handlers([handler])), [(4, "GET /" + SEGMENT, [])])
        pair[2] = ["vcall", ["@ident", "requirements", [4, 34]]]
        self.assertFalse(list(links.handlers([handler])))
        pair[2] = ref
        handler[1][2][1][-1][1].append(pair)
        self.assertFalse(list(links.handlers([handler])))

    def test_only_the_reviewed_pypi_context_allows_a_nested_heading(self):
        nested = command("context", "file download endpoint", command("describe", ROUTE))
        for owner in ("MavenPackages", "PypiPackages"):
            descriptions = links.descriptions(spec(nested, owner=owner), "API::" + owner)
            self.assertEqual(ROUTE in descriptions, owner == "PypiPackages")

    def test_renamed_splat_in_a_second_heading_is_ambiguous(self):
        names = spec(command("describe", ROUTE), command("describe", ROUTE.replace("*path", "*dir")))
        self.assertFalse(links.descriptions(names, OWNER))


class Wildcards(unittest.TestCase):
    def setUp(self):
        self.raw = {PATH: SOURCE, SPEC: b"request spec", routes.MOUNT: b"v4 registry"}
        self.mounts = {OWNER: [332]}
        self.handler = command("get", SEGMENT)
        self.trees = {PATH: tree(command("resource", "projects", self.handler, line=3))}
        self.heading = command("describe", ROUTE.replace(" /", " /api/v4/"), line=8)
        self.spec = spec(self.heading)
        self.files = {p: dict(ce_sources.source_row("api", p, p, 1), ce_blob=routes.blob_id(self.raw[p]))
                      for p in (PATH, routes.MOUNT)}
        source = ce_sources.source_row("api_route", KEY, PATH, 4)
        self.sources = {KEY: source}
        self.targets = {ROUTE: dict(source, kind="rest", id=ROUTE, disposition="required",
                                    matrix_id=inventory.normalize(ROUTE), ce_blob=self.files[routes.MOUNT]["ce_blob"],
                                    ce_source=routes.MOUNT + "#L4", route_catalog=rest.CAPTURE,
                                    required_legs=list(ledger.LEGS))}
        self.reviewed = set()

    def propose(self):
        pins = {PATH: (routes.blob_id(SOURCE), routes.blob_id(b"request spec"))}
        with (patch.object(links, "PINS", pins), patch.object(routes, "mounts", return_value=self.mounts),
              patch.object(links.ruby_sources, "trees", return_value=self.trees.items()),
              patch.object(rest, "git_blob", side_effect=lambda _, _rev, path: self.raw[path]),
              patch.object(links.ruby_sources, "parse", return_value={SPEC: self.spec})):
            return links.propose(None, self.files, self.sources, self.targets, self.reviewed)

    def test_one_link_with_both_locations_no_votes(self):
        self.targets[ROUTE]["scenario_ids"] = ["existing"]
        self.reviewed.add(("rest", ROUTE))
        before = deepcopy((self.files, self.sources, self.targets))
        patches, anchors, skipped = self.propose()
        self.assertEqual((self.files, self.sources, self.targets), before)
        self.assertEqual(patches, [dict(kind="ce_api_route", id=KEY, disposition="linked", target=["rest", ROUTE])])
        proof, = anchors
        self.assertEqual((proof["scope_lines"], proof["line"], proof["mounts"]), ([3], 4, [332]))
        self.assertEqual((proof["request_spec"]["path"], proof["request_spec"]["line"]), (SPEC, 8))
        self.assertTrue(proof["source_only"])
        self.assertFalse(skipped)

    def test_wrong_owner_and_duplicate_or_conditional_headings(self):
        for variant in (spec(self.heading, owner="Other"), spec(self.heading, self.heading),
                        spec(["if", [], [self.heading], None]), spec(command("context", "other", self.heading))):
            self.spec = variant
            self.assertFalse(self.propose()[0])

    def test_request_parameter_aliases_and_suffixes_do_not_match(self):
        for title in (ROUTE.replace("*path", ":path"), ROUTE.replace("*path", "*file"),
                      ROUTE.replace("GET", "PUT"), ROUTE + ".json", ROUTE.replace(" /", " /api/v3/")):
            self.spec = spec(command("describe", title))
            self.assertFalse(self.propose()[0])

    def test_ambiguous_or_unregistered_owner(self):
        for values in ([], [332, 333]):
            self.mounts[OWNER] = values
            self.assertFalse(self.propose()[0])
        self.mounts[OWNER] = [332]
        self.trees["lib/api/other.rb"] = tree(base=False)
        self.assertFalse(self.propose()[0])

    def test_unreviewed_competing_class_blocks_renamed_splat_too(self):
        other = "lib/api/other.rb"
        self.files[other] = {"ce_blob": "f" * 40}
        self.mounts["API::Other"] = [333]
        for route in (SEGMENT, SEGMENT.replace("*path", "*dir")):
            self.trees[other] = tree(command("get", "projects/" + route), owner="Other")
            self.assertFalse(self.propose()[0])

    def test_competing_literal_with_unsupported_metadata_still_blocks(self):
        other = command("get", "projects/" + SEGMENT)
        opt = ["assoc_new", ["@label", "format:", [4, 24]], ["vcall", ["@ident", "type", [4, 33]]]]
        other[1][2][1].append(["bare_assoc_hash", [opt]])
        self.trees["lib/api/other.rb"] = tree(other, owner="Other")
        self.mounts["API::Other"] = [333]
        self.assertFalse(self.propose()[0])

    def test_duplicate_registered_signature_or_source_line(self):
        alias = ROUTE.replace("*path", "*dir")
        self.targets[alias] = dict(self.targets[ROUTE], id=alias)
        self.assertFalse(self.propose()[0])
        del self.targets[alias]
        self.sources[KEY[:-2]+"2"] = dict(self.sources[KEY], id=KEY[:-2]+"2")
        self.assertFalse(self.propose()[0])

    def test_target_review_and_source_identity(self):
        for rows, key, edits in (
                (self.targets, ROUTE, [dict(domain="W09"), dict(matrix_id=ROUTE), dict(required_legs=["A"]),
                                       dict(ce_source=routes.MOUNT + "#L5"), dict(ce_blob="b" * 40)]),
                (self.sources, KEY, [dict(disposition="support"), dict(ce_source=PATH + "#L5"), dict(fixture="used")])):
            original = rows[key]
            for edit in edits:
                rows[key] = original | edit
                self.assertFalse(self.propose()[0])
            rows[key] = original
        self.reviewed.add(("ce_api_route", KEY))
        self.assertFalse(self.propose()[0])

    def test_already_bound_target_remains_unique(self):
        self.sources["another"] = dict(self.sources[KEY], id="another", ce_source=PATH + "#L5",
                                       disposition="linked", target=["rest", ROUTE])
        self.assertFalse(self.propose()[0])

    def test_independent_source_spec_and_mount_pins(self):
        for key in (PATH, SPEC, routes.MOUNT):
            prior = self.raw[key]
            self.raw[key] += b"changed"
            with self.assertRaises(ValueError):
                self.propose()
            self.raw[key] = prior


if __name__ == "__main__":
    unittest.main()
