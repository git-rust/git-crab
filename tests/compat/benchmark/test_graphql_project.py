"""Project query variables, permission changes, Git readback and replay coverage."""
from copy import deepcopy
from types import SimpleNamespace
import unittest

import graphql_project as project
import graphql_viewer as viewer
import ledger


class ProjectQueries(unittest.TestCase):
    def setUp(self):
        self.args = SimpleNamespace(source_sha="b"*40, binary_sha256="c"*64, inventory_receipt="d"*64,
                                    scope_receipt="e"*64)
        self.report = dict(plan_sha256="a"*64, local=dict(schema_sha256="f"*64), operations={})
        self.keys = {}
        for name, var in project.OPERATIONS.items():
            query = f"query {name}(${var}: ID!) {{\n  project(fullPath: ${var}) {{\n    id\n  }}\n}}"
            self.report["operations"][name] = dict(projected=query, projected_sha256=ledger.digest(query.encode()),
                kind="query", selection="server", variables=[dict(name=var, type="ID!", default=None)],
                source_validation="valid", domain="W03", source=name+".graphql", line=1, blob="1"*40,
                roots=["Query.project"])
            family = viewer.review.OPS
            self.keys[family, name] = dict(id=name, kind=family, suite="T03", domain="W03",
                ce_blob="1"*40, ce_source=name+".graphql#L1", disposition="required", exclusion=None,
                fixture=None, required_legs=list(ledger.LEGS), roles=[], clients=[], scenario_ids=[], data_states=[])
        self.docs = project.documents(self.report)
        self.rows = []
        for phase, name, role in project.schedule():
            value = project.response(name, role, phase, 9)
            seen = self.observe(dict(project=value))
            self.rows.append(project.record(self.docs[name], role, phase, seen))

    def observe(self, data):
        return viewer.reads.observe("project", 200, "application/json", dict(data=data), 1)

    def result(self):
        return viewer.summarize(self.report, self.args, self.docs, 9, self.rows, project=True)

    def lookup(self, name, role="owner", phase="restart"):
        return next(r for r in self.rows if (r["operation_id"], r["role"], r["phase"]) == (name, role, phase))

    def test_schedule_reserves_no_parity(self):
        result = self.result()
        self.assertEqual(result["requests_executed"], dict(ce=0, forge=172))
        self.assertEqual(result["differences"], [])
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertIs(result["paired"], False)
        self.assertEqual(result["blocked_legs"], list(ledger.LEGS))

    def test_original_variable_names_and_missing_control(self):
        for name, var in (("getProjectRootRef", "projectFullPath"), ("getPermissions", "projectPath"),
                          ("getCiCatalogSettings", "fullPath")):
            doc = self.docs[name]
            self.assertEqual(ledger.decode(project.payload(doc, "restart"))["variables"], {var: "tester/sample"})
            self.assertEqual(ledger.decode(project.payload(doc, "missing"))["variables"], {var: "tester/absent"})
            self.assertNotEqual(self.lookup(name)["request_sha256"],
                                self.lookup(name, phase="missing")["request_sha256"])

    def test_selection_and_variable_contract_are_pinned(self):
        for override in (dict(selection="mixed"), dict(variables=[]), dict(source_validation="invalid"),
                         dict(variables=[dict(name="fullPath", type="String!", default=None)]),
                         dict(projected_sha256="0"*64), dict(roots=["Query.currentUser"]), dict(kind="mutation")):
            source = deepcopy(self.report)
            source["operations"]["getCiCatalogSettings"].update(override)
            with self.assertRaises(ValueError):
                project.documents(source)

    def test_rights_are_bound_to_distinct_actors(self):
        before = project.response("getProjectInfo", "reporter", "fresh", 9)
        self.assertEqual(before, dict(id="gid://gitlab/Project/9", repository=dict(rootRef="main"),
            userPermissions=dict(pushCode=False, downloadCode=True, createMergeRequestIn=True, forkProject=True)))
        self.lookup("getProjectInfo", "reporter")["observation"] = self.lookup("getProjectInfo")["observation"]
        self.assertEqual(self.result()["differences"], [dict(phase="restart", name="getProjectInfo", role="reporter")])

    def test_null_project_is_distinct_from_null_data_errors_and_omission(self):
        row = self.lookup("getPermissions", "outsider")
        for data in (None, {}, {"project": {"id": "other"}}):
            row["observation"] = self.observe(data)
            self.assertEqual(len(self.result()["differences"]), 1)
        row["observation"] = dict(self.observe({"project": None}), errors=[dict(kind="denied", path=["project"])])
        self.assertEqual(len(self.result()["differences"]), 1)

    def test_wrong_global_id_default_branch_and_catalog_null(self):
        for name, change in (("getProjectRootRef", dict(repository=dict(rootRef="main"))),
                             ("getCiCatalogSettings", dict(isPublished=False)),
                             ("ProjectAutoRemediationProfileCE", dict(id="gid://gitlab/Project/8"))):
            row = self.lookup(name)
            original = row["observation"]
            row["observation"] = self.observe(dict(project=project.response(name, "owner", "restart", 9) | change))
            self.assertEqual(self.result()["differences"], [dict(phase="restart", name=name, role="owner")])
            row["observation"] = original

    def test_reordered_dropped_or_extra_response_rejected(self):
        original = self.rows
        for self.rows in (original[:-1], original[::-1], original+original[:1]):
            with self.assertRaises(ValueError):
                self.result()

    def test_cross_replay_or_invented_receipt_rejected(self):
        original = self.rows[0]
        for override in (dict(request_sha256="a"*64), dict(phase="missing"), dict(role="outsider"),
                         dict(observation=original["observation"] | dict(paired=True))):
            self.rows[0] = original | override
            with self.assertRaises(ValueError):
                self.result()

    def test_git_symbolic_head_must_move_even_when_hashes_match(self):
        oid = "3"*40
        raw = f"ref: refs/heads/next\tHEAD\n{oid}\tHEAD\n{oid}\trefs/heads/main\n{oid}\trefs/heads/next\n"
        project.check_refs(raw, oid, "next")
        for bad in (raw.replace("next", "main", 1), raw.replace(oid, "4"*40, 1), raw + raw, raw.splitlines()[0]):
            with self.assertRaises(ValueError):
                project.check_refs(bad, oid, "next")

    def test_proposed_profile_binds_original_actors_and_only_real_writes(self):
        patches, cases = viewer.propose(self.report, self.keys, project=True)
        self.assertEqual(len(patches), 16)
        self.assertEqual(len(cases), 52)
        self.assertEqual(len(list(ledger.plan_steps(cases))), 1044)
        self.assertEqual({p["kind"] for p in patches}, {"graphql_operations"})
        self.assertEqual([c["case_id"] for c in cases for s in c["steps"] if s["kind"] == "write"],
                         ["t03.project.getProjectRootRef.owner"]*2)
        names = {p["id"]: p["roles"] for p in patches}
        self.assertIn("developer", names["getMRCodequalityAndSecurityReports"])
        self.assertIn("reporter", names["getProjectInfo"])

    def test_inconsistent_e8_roles_or_occupied_bindings_stop_review(self):
        for change in (dict(e8_assignment=dict(roles="owner, maintainer")), dict(domain="W05"), dict(fixture="prior")):
            keys = deepcopy(self.keys)
            keys[viewer.review.OPS, "getPermissions"].update(change)
            with self.assertRaises(ValueError):
                viewer.propose(self.report, keys, project=True)
