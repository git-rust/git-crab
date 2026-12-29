"""Offline F01 controls for T04 browser cases and unique entrypoint links."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import inventory
import ledger
import test_ui_topic
import ui
import ui_binding_evidence as evidence
import ui_bindings as bindings
import ui_topic as topic


PLAN = "1" * 64
BINARY = "2" * 64
LOCK = dict(plan_sha256=PLAN, gitcrab_sha="3" * 40, approved=False)


def guide(web):
    observations = []
    for client in ui.CLIENTS:
        for state, role, variant in (("sign-in/form", "anonymous", "form"), ("wiki/page", "owner", "wiki"),
                                     ("wiki/page", "guest", "wiki"), ("repository/text", "reporter", "README.md"),
                                     ("repository/text", "reporter", "README.ru.md")):
            route = web[state]
            row = dict(id=state, role=role, variant=variant, viewport=client["viewport"], locale=client["locale"],
                       status=404 if role == "guest" else 200, blocked=0, failed=0, errors=0)
            if role != "guest":
                row.update(keyboard=True, refresh_status=200, readback=True)
                for step in ("opened", "refreshed"):
                    name = "-".join((row["viewport"], row["locale"], role, variant, step)) + ".webp"
                    snapshot = row[step] = dict(width=client["width"], height=client["height"],
                        scroll_width=client["width"], visible_loaders=0, scripts=[ui.entry(route)],
                        page_id=route["action"].replace("/", ":"), content=True, route_matches=True,
                        target_visible=True, image=name, rgb_sha256="b" * 64)
                    if role != "anonymous":
                        snapshot.update(fragment=True, anchor=dict(top=12, bottom=25, uncovered=True))
            observations.append(row)
    return ui.evaluate(dict(observations=observations), web, LOCK)


def subject(kind, key, domain, source, blob="a" * 40):
    required = kind == "web_state"
    return dict(kind=kind, id=key, suite="T04", domain=domain, ce_source=source + "#L1", ce_blob=blob,
                disposition="required" if required else "needs_review", required_legs=list(ledger.LEGS) if required else [],
                exclusion=None, scenario_ids=[], roles=[], clients=[], data_states=[], fixture=None,
                implementation="needs_review", routing_hint="source")


class Cases(unittest.TestCase):
    def setUp(self):
        _, self.web = inventory.catalogs({})
        self.guide = guide(self.web)
        self.topics = test_ui_topic.TestTopic().evidence()
        for row in self.topics["observations"]:
            for view in evidence.VIEWS:
                row[view]["projects_seen"] = len(topic.names(row["variant"]))
                if row["locale"] == "ru-RU":
                    row[view]["ce_copy_differences"] = []
        topic.evaluate(self.topics, ui.CLIENTS, PLAN)
        self.states = {}
        for state in (*ui.ADAPTERS, topic.STATE):
            spec = self.web[state]
            domain = {"repository/text": "W03", "sign-in/form": "W01"}.get(state, "W06")
            self.states[state] = dict(subject("web_state", state, domain, "page.js"),
                                      candidate_source=spec["handler"])

    def validate(self):
        evidence.check_local(self.guide, self.web, LOCK, topics=False)
        evidence.check_local(self.topics, self.web, LOCK, topics=True)

    def test_four_states_with_full_cartesian_schedule(self):
        self.validate()
        proposals, cases, proof = bindings.propose(self.states, self.web, self.guide, self.topics, set())
        self.assertEqual(len(proposals), 4)
        self.assertEqual(len(cases), 36)
        self.assertEqual(len(proof), 36)
        self.assertEqual(sum(1 for _ in ledger.plan_steps(cases)), 36 * 2 * len(ledger.LEGS))
        for row in proposals:
            route = self.web[row["id"]]
            self.assertEqual([route["role"]], row["roles"])
            self.assertEqual(len(row["clients"]), 4)
            self.assertEqual(len(row["scenario_ids"]), 4 * len(row["data_states"]))
            update = {k: v for k, v in row.items() if k not in ("kind", "id")}
            revised = inventory.review(self.states[row["id"]], update, {})
            self.assertEqual(inventory.blockers(revised), [])
            self.assertEqual(revised["implementation"], "needs_review")
            self.assertEqual(revised["disposition"], "required")
        guest = [item for item in proof if item["id"] == "wiki/page"]
        self.assertEqual([r["role"] for r in guest], ["guest"] * 4)
        self.assertEqual([r["status"] for r in guest], [404] * 4)
        self.assertTrue(all(r["issues"] and not r["snapshots"] for r in guest))

    def test_owner_never_substitutes_for_guest(self):
        self.guide["observations"][2]["role"] = "owner"
        with self.assertRaises(ValueError):
            self.validate()

    def test_rejects_stale_outcome_or_foreign_scope(self):
        row = self.guide["observations"][0]
        for field, value in (("plan_sha256", "9"*64), ("issues", ["unrelated"]), ("baseline", "present"),
                             ("leg", "B"), ("side", "reference"), ("status", True)):
            with self.subTest(field=field), patch.dict(row, {field: value}), self.assertRaises(ValueError):
                self.validate()

    def test_no_incomplete_or_invented_browser_read(self):
        for index, updates in ((0, {"incomplete": "Error"}), (0, {"opened": {}}),
                               (2, {"readback": True}), (2, {"status": 200})):
            row = self.guide["observations"][index]
            with self.subTest(index=index), patch.dict(row, updates), self.assertRaises(ValueError):
                self.validate()

    def test_changed_control_cannot_supply_a_real_case(self):
        row = self.topics["controls"][0]
        row["changed"]["destinations"] = True
        topic.evaluate(self.topics, ui.CLIENTS, PLAN)
        with self.assertRaises(ValueError):
            self.validate()

    def test_cannot_add_votes_or_an_incomplete_topic_read(self):
        for row in (self.guide["observations"][0], self.topics["observations"][0], self.topics["controls"][0]):
            with patch.dict(row, {"component_votes": 1}), self.assertRaises(ValueError):
                self.validate()
        for change in (dict(status=True), dict(browser_locale=False), dict(projects_seen=999),
                       dict(ce_copy_differences=["heading"])):
            with self.subTest(change=change), patch.dict(self.topics["observations"][0]["opened"], change):
                changed = deepcopy(self.topics)
                topic.evaluate(changed, ui.CLIENTS, PLAN)
                with self.assertRaises(ValueError):
                    evidence.check_local(changed, self.web, LOCK, topics=True)

    def test_wrong_picture_receipt_or_unreported_extras_are_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            path = directory / "ui.json"
            path.write_bytes(b"{}")
            self.assertEqual(evidence.pinned(directory, "ui.json", ledger.digest(b"{}")), b"{}")
            with self.assertRaises(ValueError):
                evidence.pinned(directory, "ui.json", ledger.digest(b"changed"))
            out = directory / "reports"
            bindings.publish(out, {"summary.json": b"{}"}, "write")
            (out / "unexpected.json").write_bytes(b"[]")
            with self.assertRaises(ValueError):
                bindings.publish(out, {"summary.json": b"{}"}, "verify")

    def test_topic_missing_or_repeated_client(self):
        self.topics["observations"][-1] = deepcopy(self.topics["observations"][0])
        with self.assertRaises(ValueError):
            self.validate()

    def test_cannot_invent_script_or_redirect_image(self):
        row = self.guide["observations"][0]["opened"]
        for field, value in (("scripts", []), ("image", "../untrusted.webp"), ("rgb_sha256", "wrong")):
            with self.subTest(field=field), patch.dict(row, {field: value}), self.assertRaises(ValueError):
                self.validate()

    def test_recomputed_diagnostics_cannot_replace_the_requested_page(self):
        for bad in (dict(route_matches=False), dict(page_id="wrong"), dict(scripts=["foreign"])):
            with self.subTest(bad=bad):
                data = deepcopy(self.guide)
                data["observations"][0]["opened"].update(bad)
                ui.evaluate(data, self.web, LOCK)
                with self.assertRaises(ValueError):
                    evidence.check_local(data, self.web, LOCK, topics=False)

    def test_no_reassignment_or_shorter_schedule(self):
        row = self.states["sign-in/form"]
        for change in (dict(fixture="bound"), dict(domain="W04"), dict(required_legs=["A"]),
                       dict(disposition="linked"), dict(exclusion="private"), dict(scenario_ids=["old"])):
            with self.subTest(change=change), patch.dict(row, change), self.assertRaises(ValueError):
                bindings.propose(self.states, self.web, self.guide, self.topics, set())
        _, profile, _ = bindings.propose(self.states, self.web, self.guide, self.topics, set())
        with self.assertRaises(ValueError):
            bindings.propose(self.states, self.web, self.guide, self.topics, {profile[0]["case_id"]})

    def test_reports_require_the_same_anchor_after_scope_change(self):
        old = deepcopy(self.states)
        evidence.same_states(old, self.states, ui.ADAPTERS)
        for key in ("domain", "ce_blob", "ce_source", "candidate_source", "roles"):
            with patch.dict(old["wiki/page"], {key: "changed"}), self.assertRaises(ValueError):
                evidence.same_states(old, self.states, ui.ADAPTERS)

    def test_prior_schedule_must_agree_in_both_directions(self):
        patches, profile, _ = bindings.propose(self.states, self.web, self.guide, self.topics, set())
        rows = [self.states[r["id"]] | r for r in patches]
        reserved, _ = bindings.previous(rows, profile)
        self.assertEqual(len(reserved), len(profile))
        for field, value in (("role", "owner"), ("config", "another"), ("domain", "W09"), ("legs", ["A"])):
            with self.subTest(field=field), patch.dict(profile[0], {field: value}), self.assertRaises(ValueError):
                bindings.previous(rows, profile)
        for incomplete, cases in ((rows[:-1], profile), (rows, profile[:-1]), (rows, profile + profile)):
            with self.assertRaises(ValueError):
                bindings.previous(incomplete, cases)

    def test_append_preserves_old_bytes_and_rejects_duplicate_review(self):
        review = dict(kind="web_state", id="sign-in/form", roles=["anonymous"])
        raw = b'{"kind": "web_state", "id": "wiki/page", "roles": ["guest"]}\n'
        self.assertEqual(bindings.append(raw, [review]), raw + ledger.encode(review))
        for prefix, rows in ((raw * 2, [review]), (raw, [review] * 2), (ledger.encode(review), [review]),
                             (raw.rstrip(), [review])):
            with self.assertRaises(ValueError):
                bindings.append(prefix, rows)

    def test_changed_or_extra_output_is_not_reproducible(self):
        with tempfile.TemporaryDirectory() as root:
            out = Path(root) / "new"
            files = {"profile.json": b"[]"}
            bindings.publish(out, files, "write")
            bindings.publish(out, files, "verify")
            (out / "profile.json").write_bytes(b"{}")
            with self.assertRaises(ValueError):
                bindings.publish(out, files, "verify")


class SourceLinks(unittest.TestCase):
    def setUp(self):
        source = "app/assets/javascripts/pages/sessions/new/index.js"
        self.key = "sign-in/form"
        self.entry = "pages.sessions.new"
        self.web = {self.key: inventory.catalogs({})[1][self.key]}
        self.page = subject("page_entry", self.entry, "W01", source)
        self.state = subject("web_state", self.key, "W01", source)
        self.frontend = subject("ce_frontend", source, "W01", source)
        self.selected = {"page_entry": {self.entry: self.page}, "web_state": {self.key: self.state}}

    def links(self):
        return bindings.links(self.selected, {self.frontend["id"]: self.frontend}, self.web)[0]

    def test_unique_same_domain_exact_file_and_blob_only(self):
        links = self.links()
        self.assertEqual({row["kind"] for row in links}, {"page_entry", "ce_frontend"})
        for row in links:
            self.assertEqual(row["target"], ["web_state", self.key])
            self.assertEqual(row["disposition"], "linked")
            self.assertEqual(set(row), {"kind", "id", "disposition", "target"})

    def test_shared_entry_remains_unassigned(self):
        self.web["releases/denied"] = dict(self.web[self.key])
        self.assertEqual(self.links(), [])

    def test_cross_domain_file_is_untouched(self):
        self.frontend["domain"] = "W09"
        self.assertEqual([r["kind"] for r in self.links()], ["page_entry"])

    def test_rejects_changed_blob_or_role_of_source(self):
        for change in (dict(ce_source="wrong#L1"), dict(ce_blob="7"*40), dict(suite="T05")):
            with patch.dict(self.frontend, change), self.assertRaises(ValueError):
                self.links()

    def test_preexisting_disposition_never_overwritten(self):
        self.frontend.update(disposition="support", reason="previous")
        self.page.update(disposition="linked", target=["web_state", self.key])
        self.assertEqual(self.links(), [])


if __name__ == "__main__":
    unittest.main()
