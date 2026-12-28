"""Offline negative controls for pinned browser diagnostics."""

import unittest
from copy import deepcopy

import ui


class TestUI(unittest.TestCase):
    def setUp(self):
        self.row = dict(
            status=200,
            page_id="projects:blob:show",
            entry_loaded=True,
            target_visible=True,
            width=390,
            height=844,
            scroll_width=390,
            blocked=0,
            failed=0,
            errors=0,
            visible_loaders=0,
            keyboard=True,
            role="reporter",
            route_matches=True,
            readback=True,
            content=True,
            anchor=dict(top=100, bottom=124, uncovered=True),
            fragment=True,
        )
        self.route = dict(action="projects/blob/show", role="reporter")

    def check(self, **changes):
        return ui.failures(self.row | changes, self.route, "mobile")

    def test_control(self):
        self.assertEqual(self.check(), [])

    def test_only_one_pixel(self):
        self.assertIn("clipped-anchor", self.check(anchor=dict(top=-23, bottom=1, uncovered=True)))

    def test_overlay(self):
        self.assertIn("occluded", self.check(anchor=dict(top=22, bottom=46, uncovered=False)))
        self.assertIn("keyboard", self.check(keyboard=False))

    def test_background_and_request_policy(self):
        for key in ("errors", "failed", "blocked", "visible_loaders"):
            self.assertIn(key, self.check(**{key: 1}))

    def test_fallback(self):
        self.assertIn("entry_loaded", self.check(entry_loaded=False))
        self.assertIn("page_id", self.check(page_id=None))

    def test_wrong_role_and_viewport(self):
        self.assertIn("role", self.check(role="owner"))
        self.assertIn("viewport", self.check(width=1440, height=900))
        self.assertIn("overflow", self.check(scroll_width=391))

    def test_refresh(self):
        self.assertIn("readback", self.check(readback=False))
        self.assertIn("fragment", self.check(fragment=False))
        self.assertIn("content", self.check(content=False))
        self.assertIn("route_matches", self.check(route_matches=False))

    def test_missing_is_not_zero(self):
        del self.row["failed"]
        self.assertIn("failed", self.check())

    def test_actual_routes(self):
        base, web = ui.inventory.catalogs({})
        mapping = ui.bind(web, base["page_entry"])
        self.assertEqual((len(mapping), sum(map(len, mapping.values()))), (358, 128))
        self.assertEqual(sum(bool(v) for v in mapping.values()), 108)
        self.assertIsNone(ui.entry(web["explore/project topic"]))
        self.assertIn("wiki/page", mapping["pages.projects.wikis.show"])
        self.assertEqual(len(ui.CLIENTS), 4)

    def test_unbound(self):
        base, web = ui.inventory.catalogs({})
        with self.assertRaises(ValueError):
            ui.bind(web, base["page_entry"][1:] + [base["page_entry"][1]])
        altered = deepcopy(web)
        altered["wiki/page"]["entry"] = "wiki/absent"
        with self.assertRaises(ValueError):
            ui.bind(altered, base["page_entry"])

    def test_source_pins(self):
        base, web = ui.inventory.catalogs({})
        path = "app/assets/javascripts/pages/sessions/new/index.js"
        tree = {path: "a" * 40}
        row = dict(
            kind="web_state",
            id="sign-in/form",
            ce_source=path + "#L1",
            ce_blob=tree[path],
            suite="T04",
            disposition="required",
            required_legs=list(ui.ledger.LEGS),
            exclusion=None,
        )
        ui.validate(row, base, web, tree)
        for changes in (
            dict(ce_source=path + "#L2"),
            dict(ce_blob="b" * 40),
            dict(required_legs=["A"]),
            dict(disposition="linked"),
            dict(suite="T02"),
            dict(exclusion="other"),
        ):
            with self.assertRaises(ValueError):
                ui.validate(row | changes, base, web, tree)

    def test_repeated_and_missing_client(self):
        _, web = ui.inventory.catalogs({})
        rows = [
            dict(id=k, role=role, variant=v, locale=l, viewport=p)
            for k, role, v, p, l in sorted(ui.expected(web))
        ]
        self.assertEqual(len(rows), 20)
        scope = dict(plan_sha256="b" * 64)
        for invalid in [rows[:-1], rows + rows[:1]]:
            with self.assertRaises(ValueError):
                ui.evaluate(dict(observations=invalid), web, scope)
        report = ui.evaluate(dict(observations=rows), web, scope)
        self.assertTrue(
            all(r["issues"] and r["baseline"] == "missing" for r in report["observations"])
        )
        self.assertEqual(sum("additional-role" in r["issues"] for r in rows), 4)

    def test_refresh_rechecks_assets_and_status(self):
        _, web = ui.inventory.catalogs({})
        rows = [
            dict(id=k, role=role, variant=v, locale=l, viewport=p)
            for k, role, v, p, l in sorted(ui.expected(web))
        ]
        row = next(r for r in rows if r["id"] == "repository/text" and r["viewport"] == "mobile")
        row.update(
            self.row,
            opened=self.row | dict(scripts=["pages.projects.blob.show"]),
            refreshed=self.row | dict(scripts=[]),
            refresh_status=503,
        )
        ui.evaluate(dict(observations=rows), web, dict(plan_sha256="b" * 64))
        self.assertEqual(set(row["issues"]), {"refreshed:entry_loaded", "refreshed:status"})
