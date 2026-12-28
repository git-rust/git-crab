"""Offline R00 controls for visible content and REST handoffs."""

import unittest
import journey_browser as q


class Browser(unittest.TestCase):
    def setUp(self):
        self.base = "http://127.0.0.1:9888"
        self.path = "/r00owner/journey/-/work_items/2"
        self.good = dict(
            status=200,
            api=200,
            authorized=True,
            route=True,
            content=True,
            asset=True,
            identity=True,
            errors=0,
        )

    def test_title_fragment_keeps_the_same_project_and_identity(self):
        target = self.base + self.path
        self.assertTrue(q.title_link([(target + "#top", "  Overview ")], target, "Overview"))
        for bad in (
            target.replace("/2", "/1"),
            target + "?other=true",
            "https://example.invalid" + self.path,
        ):
            self.assertFalse(q.title_link([(bad, "Overview")], target, "Overview"))
        self.assertFalse(q.title_link([(target, "Another")], target, "Overview"))

    def test_resolved_link(self):
        self.assertTrue(q.reference([self.base + self.path], self.base, self.path))
        self.assertTrue(
            q.reference(
                [self.base + self.path.replace("work_items", "issues")], self.base, self.path
            )
        )

    def test_link_must_reach_correct_issue(self):
        for bad in (
            [],
            ["https://example.invalid" + self.path],
            [self.base + self.path[:-1] + "1"],
            [self.base + self.path] * 2,
        ):
            self.assertFalse(q.reference(bad, self.base, self.path))

    def test_ssr_text_is_not_a_link(self):
        value = '<div data-testid="description-content"><div class="md">Related to #2</div></div><a href="/elsewhere">#2</a>'
        self.assertEqual(q.description(value, "#2", self.base), (True, []))

    def test_ssr_anchor(self):
        value = f'<div data-testid="description-content"><div class="md">Related to <a href="{self.path}">#2</a></div></div>'
        self.assertEqual(q.description(value, "#2", self.base), (True, [self.base + self.path]))

    def test_no_hidden_source(self):
        source = (
            '<div data-testid="description-content"><textarea data-value="#2"></textarea></div>'
        )
        self.assertEqual(q.description(source, "#2", self.base), (False, []))

    def test_both_200_but_unrelated(self):
        self.assertEqual(q.differences(self.good), [])
        self.assertIn("identity", q.differences(dict(self.good, identity=False)))

    def test_revoked(self):
        denied = dict(
            status=404, api=404, authorized=False, route=True, private_content=False, errors=0
        )
        self.assertEqual(q.differences(denied), [])
        for bad in (dict(status=200), dict(api=200), dict(private_content=True), dict(route=False)):
            self.assertTrue(q.differences(denied | bad))

    def test_missing_assets(self):
        self.assertIn("asset", q.differences(dict(self.good, asset=False)))

    def test_both_markups(self):
        valid = dict(self.good, dom_reference=True, ssr_reference=True)
        for key in ("ssr_reference", "dom_reference"):
            self.assertEqual(q.differences(valid | {key: False}), [key])

    def test_phase_count(self):
        self.assertEqual(q.views("merged", "owner", "issue"), ["open"])
        self.assertEqual(q.views("merged", "developer", "issue"), ["open", "reload"])
        keys = q.selectors()
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(len(keys), 32)
