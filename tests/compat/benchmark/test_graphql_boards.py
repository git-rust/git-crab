"""Offline controls for group and project boards in the T03 workload."""
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import graphql_boards as boards
import ledger


class Boards(unittest.TestCase):
    def setUp(self):
        self.ids = dict(parents=[[8, 11], [9, 12]], boards=dict(group=31, project=32),
                        lists=dict(group=dict(backlog=5, closed=6, label=7), project=dict(backlog=8, closed=9, label=10)),
                        owner=2, issue=17, label=6)
        self.args = SimpleNamespace(source_sha="1"*40, binary_sha256="2"*64,
                                    inventory_receipt="3"*64, scope_receipt="4"*64)
        self.report = dict(plan_sha256="5"*64, local=dict(schema_sha256="6"*64), operations={}, roots={})
        self.rows, self.docs, self.pins = {}, {}, {}
        for name, scopes in boards.QUERIES.items():
            text = "query "+name
            stem = boards.PINS[name][0]
            self.pins[name] = stem, ledger.digest(text.encode())
            source = f"app/assets/javascripts/boards/graphql/{stem}.query.graphql"
            fields = ["Query.boardList"] if name == "BoardListCount" else ["Query."+scope for scope in scopes]
            self.report["operations"][name] = dict(domain="W04", blob="b"*40, source=source, line=4, roots=fields,
                kind="query", selection="server", source_validation="valid", projected=text,
                projected_sha256=self.pins[name][1])
            self.docs[name] = dict(name=name, query=text)
            self.anchor(boards.review.OPS, name, source)
        source = "public/-/graphql/introspection_result.json"
        self.report["roots"]["Query.boardList"] = dict(domain="W04", blob="b"*40, source=source, line=4)
        self.anchor(boards.review.ROOTS, "Query.boardList", source)

    def anchor(self, family, name, source):
        self.rows[family, name] = dict(kind=family, id=name, domain="W04", ce_blob="b"*40,
            ce_source=source+"#L4", disposition="required", suite="T03", required_legs=list(ledger.LEGS),
            fixture=None, exclusion=None, roles=[], data_states=[], clients=[], scenario_ids=[])

    def inputs(self, name, phase="edited", scope="project"):
        return ledger.decode(boards.payload(self.docs[name], self.ids, phase, scope))["variables"]

    def value(self, name, phase="restart", scope="project", role="owner"):
        return boards.expected(self.ids, phase, name, scope, role)

    def observation(self, name, value, scope="project"):
        field = boards.field(name, scope)
        return boards.observe(name, scope, "http://local", 200, "application/json", dict(data={field: value}))

    def series(self):
        rows = []
        for phase, name, scope, role in boards.schedule():
            value = self.value(name, phase, scope, role)
            if value and name == "BoardListsEE":
                for item in value["board"]["lists"]["nodes"]:
                    for card in item["issues"]["nodes"]:
                        card["webUrl"] = "http://local"+card["webPath"]
            seen = self.observation(name, value, scope)
            rows.append(boards.record(self.docs[name], self.ids, phase, scope, role, seen))
        return rows

    def summary(self, rows):
        return boards.summarize(self.report, self.args, self.docs, self.ids, rows)

    def test_selected_ce_documents_require_pinned_bytes_paths_and_roots(self):
        with patch.object(boards, "PINS", self.pins):
            self.assertEqual(boards.documents(self.report), self.docs)
            for change in (dict(domain="W05"), dict(roots=["Query.group"]), dict(selection="mixed"),
                           dict(source_validation="invalid"), dict(kind="mutation"), dict(source="different"),
                           dict(projected="changed", projected_sha256=ledger.digest(b"changed"))):
                report = deepcopy(self.report)
                report["operations"]["BoardLists"].update(change)
                with self.subTest(change=change), self.assertRaises(ValueError):
                    boards.documents(report)

    def test_two_lists_have_different_variables_and_explicit_targets(self):
        group = self.inputs("BoardLists", scope="group")
        project = self.inputs("BoardListsEE")
        self.assertEqual(group, dict(fullPath="amberlane", isProject=False, isGroup=True,
                                     boardId="gid://gitlab/Board/31", listId="gid://gitlab/List/7"))
        self.assertEqual(project, dict(fullPath="amberlane/springleaf", isProject=True, isGroup=False,
                                       boardId="gid://gitlab/Board/32", id="gid://gitlab/List/10", first=10))
        with self.assertRaises(ValueError):
            self.inputs("GroupBoard")

    def test_decoy_board_or_list_keeps_the_parent(self):
        for name, key in (("ProjectBoard", "boardId"), ("BoardLists", "listId"), ("BoardListsEE", "id")):
            before, after = self.inputs(name), self.inputs(name, "decoy")
            self.assertNotEqual(before.pop(key), after.pop(key))
            self.assertEqual(before, after)
        detail = self.value("ProjectBoard", "decoy")
        self.assertEqual(detail, dict(id="gid://gitlab/Project/11", board=None))
        self.assertEqual(self.value("BoardListsEE", "decoy")["board"]["lists"], dict(nodes=[]))

    def test_label_assignment_changes_both_counts_and_cards(self):
        for scope in boards.SCOPES:
            for phase, count in (("fresh", 0), ("edited", 1), ("restart", 1), ("final", 1)):
                columns = self.value("BoardListsEE", phase, scope)["board"]["lists"]["nodes"]
                column, = (item for item in columns if item["listType"] == "label")
                result = self.value("BoardListCount", phase, scope)
                self.assertEqual(result, dict(id=column["id"], issuesCount=count))
                self.assertEqual(len(column["issues"]["nodes"]), count)
            card = column["issues"]["nodes"][0]
            self.assertEqual(card["author"], dict(id="gid://gitlab/User/2", username="tester"))
            self.assertEqual(card["labels"]["nodes"][0]["id"], "gid://gitlab/GroupLabel/6")
            self.assertEqual(self.value("BoardListCount", "decoy", scope)["issuesCount"], 0)
            self.assertEqual(self.inputs("BoardListCount", "decoy", scope)["filters"], dict(search="Draft"))

    def test_full_list_reads_check_backlog_card_and_hidden_columns(self):
        for scope in boards.SCOPES:
            for name in boards.LISTS:
                for phase in ("fresh", "restart"):
                    variables = self.inputs(name, phase, scope)
                    self.assertFalse({"id", "listId"} & variables.keys())
            fresh = self.value("BoardLists", "fresh", scope)["board"]["lists"]["nodes"]
            self.assertEqual([item["title"] for item in fresh], ["Open", "Release", "Closed"])
            first = self.value("BoardListsEE", "fresh", scope)["board"]["lists"]["nodes"]
            self.assertEqual([item["id"] for item in fresh], [item["id"] for item in first])
            self.assertEqual([len(item["issues"]["nodes"]) for item in first], [1, 0, 0])
            draft = first[0]["issues"]["nodes"][0]
            self.assertEqual((draft["title"], draft["labels"]), ("Draft", dict(nodes=[])))
            restart = self.value("BoardListsEE", "restart", scope)["board"]["lists"]["nodes"]
            kinds = ["backlog", "label"] if scope == "group" else ["label", "closed"]
            self.assertEqual([item["listType"] for item in restart], kinds)
            self.assertEqual([item["issues"]["nodes"] for item in restart if item["listType"] != "label"], [[]])
            launched = restart[kinds.index("label")]["issues"]["nodes"][0]
            self.assertEqual((launched["id"], launched["title"]), (draft["id"], "Launch"))

    def test_board_identity_survives_rename_and_distinct_list_flags(self):
        for name, scope in zip(boards.DETAILS, boards.SCOPES, strict=True):
            first = self.value(name, "fresh", scope)["board"]
            last = self.value(name, "final", scope)["board"]
            self.assertEqual(first["id"], last["id"])
            self.assertNotEqual(first["name"], last["name"])
            self.assertIs(last["hideBacklogList"], scope == "project")
            self.assertIs(last["hideClosedList"], scope == "group")

    def test_visits_are_per_actor_and_persist(self):
        for scope, visitor in (("group", "owner"), ("project", "reporter")):
            name = scope+"_recent_boards"
            self.assertEqual(self.value(name, "fresh", scope, visitor)["recentIssueBoards"]["nodes"], [])
            for role in ("owner", "reporter"):
                rows = self.value(name, "restart", scope, role)["recentIssueBoards"]["nodes"]
                self.assertEqual(len(rows), int(role == visitor))
            self.assertEqual(self.value(name, "decoy", scope)["recentIssueBoards"]["nodes"], [])
            self.assertIsNone(self.value(name, "decoy", scope, "reporter"))

    def test_outsider_and_revoked_actor_see_null_roots(self):
        for name, scopes in boards.QUERIES.items():
            for scope in scopes:
                self.assertIsNotNone(self.value(name, "restart", scope, "reporter"))
                self.assertIsNone(self.value(name, "restart", scope, "outsider"))
                for phase in ("revoked", "final"):
                    self.assertIsNone(self.value(name, phase, scope, "reporter"))
                    self.assertIsNotNone(self.value(name, phase, scope, "owner"))

    def test_project_connection_requires_matching_single_node_cursors(self):
        name = "boardsGetGroupProjects"
        body = self.value(name, scope="group")
        expected = ledger.digest(ledger.encode(body))
        for start, end in (("opaque", "opaque"), ("opaque", "other"), ("", ""), (False, False)):
            body["projects"]["pageInfo"].update(startCursor=start, endCursor=end)
            seen = self.observation(name, body, "group")
            self.assertEqual(seen["value_sha256"] == expected, start == end == "opaque")
            self.assertNotIn(b"opaque", ledger.encode(seen))
        self.assertEqual(self.value(name, "decoy", "group")["projects"]["nodes"], [])

    def test_card_cursor_and_full_origin_are_checked(self):
        name = "BoardListsEE"
        body = self.value(name)
        expected = ledger.digest(ledger.encode(body))
        issues = body["board"]["lists"]["nodes"][0]["issues"]
        issue = issues["nodes"][0]
        for base, cursor in (("http://local", "opaque"), ("http://local.invalid", "opaque"),
                             ("http://local", None), ("http://local", ""), ("", "opaque")):
            issue["webUrl"] = base+issue["webPath"]
            issues["pageInfo"]["endCursor"] = cursor
            seen = self.observation(name, body)
            self.assertEqual(seen["value_sha256"] == expected, base == "http://local" and cursor == "opaque")
            self.assertNotIn(b"opaque", ledger.encode(seen))
            self.assertNotIn(b"http://local", ledger.encode(seen))

    def test_malformed_later_list_keeps_the_entire_original_digest(self):
        for invalid in ({}, None):
            body = self.value("BoardListsEE")
            lists = body["board"]["lists"]["nodes"]
            lists[0]["issues"]["pageInfo"]["endCursor"] = "opaque"
            lists.append(invalid)
            original = ledger.encode(body)
            seen = self.observation("BoardListsEE", body)
            self.assertEqual(seen["value_sha256"], ledger.digest(original))
            self.assertNotIn(b"opaque", ledger.encode(seen))
            self.assertEqual(ledger.encode(body), original)

    def test_error_or_wrong_alias_does_not_count_as_hidden(self):
        for body in (dict(data=None), dict(data={}), dict(data={"project": None}),
                     dict(data={"namespace": None, "group": None}), dict(data={"namespace": None}, errors=[{}])):
            seen = boards.observe("ProjectBoard", "project", "", 200, "application/json", body)
            self.assertNotEqual(seen, self.observation("ProjectBoard", None))

    def test_consistent_local_observations_leave_every_leg_open(self):
        rows = self.series()
        self.assertEqual(len(set(boards.schedule())), 234)
        summary = self.summary(rows)
        self.assertEqual(summary["differences"], [])
        self.assertEqual(summary["requests_executed"], dict(ce=0, forge=234))
        self.assertEqual(summary["behavioral_passes"], 0)
        self.assertFalse(summary["paired"])
        self.assertEqual(summary["blocked_legs"], list(ledger.LEGS))

    def test_same_http_status_different_caller_is_a_difference(self):
        rows = self.series()
        key = ("final", "BoardListCount", "group", "reporter")
        rows[boards.schedule().index(key)]["observation"] = self.observation("BoardListCount",
            self.value("BoardListCount", scope="group"), "group")
        self.assertEqual(self.summary(rows)["differences"],
                         [dict(phase="final", name="BoardListCount", scope="group", role="reporter")])

    def test_replay_rejects_reordering_reassignment_or_added_fields(self):
        rows = self.series()
        for bad in (rows[::-1], rows[:-1], rows+rows[:1], [dict(rows[0], scope="project"), *rows[1:]],
                    [dict(rows[0], request_sha256="0"*64), *rows[1:]], [dict(rows[0], role="reporter"), *rows[1:]],
                    [dict(rows[0], observation=rows[0]["observation"] | dict(paired=True)), *rows[1:]]):
            with self.assertRaises(ValueError):
                self.summary(bad)

    def test_duplicate_or_invalid_identities_stop_replay(self):
        lists = deepcopy(self.ids["lists"])
        lists["project"]["closed"] = lists["group"]["backlog"]
        for change in (dict(owner=True), dict(label=-1), dict(lists=lists), dict(lists=dict(group={}, project={})),
                       dict(boards=dict(group=9, project=9)), dict(parents=[[8, 11], [8, 12]])):
            with self.assertRaises(ValueError):
                boards.check_ids(self.ids | change)

    def test_ten_queries_and_one_root_share_39_cases_and_six_writes(self):
        patches, cases = boards.propose(self.report, self.rows)
        self.assertEqual(len(cases), 39)
        self.assertEqual(len(list(ledger.plan_steps(cases))), 1440)
        self.assertEqual(len(patches), 11)
        names = {p["id"]: p["scenario_ids"] for p in patches}
        self.assertEqual(names["BoardListCount"], names["Query.boardList"])
        self.assertEqual(len(names["BoardListCount"]), 6)
        writes = [(c["role"], step["id"]) for c in cases for step in c["steps"] if step["kind"] == "write"]
        self.assertCountEqual(writes, [("owner", "rename")]*2 + [("owner", "revoke"), ("owner", "label_issue"),
                                                                ("owner", "visit"), ("reporter", "visit")])

    def test_already_planned_or_inconsistent_source_stops_binding(self):
        for change in (dict(fixture="prior"), dict(domain="W06"), dict(ce_blob="7"*40),
                       dict(e8_assignment=dict(roles="owner, developer"))):
            rows = deepcopy(self.rows)
            rows[boards.review.OPS, "group_boards"].update(change)
            with self.assertRaises(ValueError):
                boards.propose(self.report, rows)
        self.report["operations"]["BoardListCount"]["roots"] = ["Query.group"]
        with self.assertRaises(ValueError):
            boards.propose(self.report, self.rows)
