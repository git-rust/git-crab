"""Offline controls for W06 wiki projection and persistence."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import collaboration_wiki as wiki
import rest_client
import snapshot

BASE = "http://127.0.0.1:8137"


def markup():
    return {"Home": '<table></table><a href="Guide/Install#install">Руководство</a>',
            wiki.NEW: '<h1 id="user-content-install">Install</h1><pre><code>ok</code></pre>',
            wiki.REFERENCE: f'<p><a href="{wiki.PROJECT}/-/issues/1">#1</a></p>'}


def listings():
    expected = wiki.pages(1)
    full = [dict(title=slug, slug=slug, format="markdown", encoding="UTF-8", front_matter={},
                 content=content, wiki_page_meta_id=n) for n, (slug, content) in enumerate(expected.items(), 1)]
    basic = [{k: entry[k] for k in wiki.BASIC} for entry in full]
    return full, basic, expected


class CollaborationWiki(unittest.TestCase):
    def test_exact_issue_reference(self):
        actual = wiki.rendering(BASE, markup(), 1, wiki.NEW)
        for key in ("issue_link", "relative_link", "table", "code_block"):
            self.assertTrue(actual[key])
        self.assertEqual(actual["issue_anchor_count"], 1)
        self.assertEqual(actual["issue_route"], "issues")
        self.assertTrue(actual["issue_markup"])
        self.assertFalse(actual["literal_reference"])

    def test_work_item_address_and_serialized_anchor_are_independent(self):
        href = f'{BASE}{wiki.PROJECT}/-/work_items/1'
        for attrs, match in ((f'href="{href}" class="gfm"', True), (f'class="gfm" href="{href}"', False)):
            doc = markup()
            doc[wiki.REFERENCE] = f'<p><a {attrs}>#1</a></p>'
            result = wiki.rendering(BASE, doc, 1, wiki.NEW)
            self.assertTrue(result["issue_link"])
            self.assertEqual(result["issue_route"], "work_items")
            self.assertEqual(result["issue_markup"], match)
            doc[wiki.REFERENCE] *= 2
            self.assertFalse(wiki.rendering(BASE, doc, 1, wiki.NEW)["issue_link"])

    def test_plain_text_and_wrong_scope_fail(self):
        for text in ('<p>#1</p>\n', '<a href="/elsewhere/-/issues/1">#1</a>',
                     f'<a href="{wiki.PROJECT}/-/issues/2">#1</a>',
                     f'<a href="{wiki.PROJECT}/-/issues/1">#2</a>',
                     f'<a href="https://invalid.test{wiki.PROJECT}/-/issues/1">#1</a>'):
            doc = markup()
            doc[wiki.REFERENCE] = text
            result = wiki.rendering(BASE, doc, 1, wiki.NEW)
            self.assertFalse(result["issue_link"])
            self.assertEqual(result["literal_reference"], text.startswith("<p>"))

    def test_relative_link_needs_local_origin_current_target_and_heading(self):
        for href in ("Docs/Start-Here#install", "Guide/Install#empty", "Guide/Install",
                     "//invalid.test/Guide/Install#install"):
            doc = markup()
            doc["Home"] = f'<a href="{href}">Руководство</a>'
            self.assertFalse(wiki.rendering(BASE, doc, 1, wiki.NEW)["relative_link"])
        doc = markup()
        doc[wiki.NEW] = "<h1>Install</h1>"
        self.assertFalse(wiki.rendering(BASE, doc, 1, wiki.NEW)["relative_link"])

    def test_summary_cannot_mask_changed_bytes_or_page_identity(self):
        full, basic, expected = listings()
        self.assertEqual(wiki.listing(full, basic, expected)[wiki.REFERENCE], 3)
        for key, value in (("content", "changed"), ("wiki_page_meta_id", True),
                           ("wiki_page_meta_id", 2), ("slug", wiki.NEW), ("extra", None)):
            full, basic, expected = listings()
            full[0][key] = value
            with self.assertRaises(snapshot.CheckpointError):
                wiki.listing(full, basic, expected)
        full, basic, expected = listings()
        with self.assertRaises(snapshot.CheckpointError):
            wiki.listing(full, basic[::-1], expected)

    def test_search_rejects_stale_matches_and_wrong_project(self):
        row = dict(project_id=1, ref="main", path="Guide/Install.md", data="test")
        duration = wiki.search_time(lambda w: [row] if w == "test" else [], 1, wiki.NEW, "test", "old")
        self.assertGreaterEqual(duration, 0)
        for hits in ([], [dict(row, project_id=2)], [dict(row, ref="other")], [row, row]):
            with self.assertRaises(snapshot.CheckpointError):
                wiki.search_time(lambda w: hits if w == "test" else [], 1, wiki.NEW, "test", "old", limit=0)
        with self.assertRaises(snapshot.CheckpointError):
            wiki.search_time(lambda _: [row], 1, wiki.NEW, "test", "old", limit=0)

    def test_restart_ignores_only_timing(self):
        first = dict(head="a"*40, search_readback_ns=100, reporter_post=403, rendering=dict(issue_link=False))
        self.assertTrue(wiki.unchanged(first, dict(first, search_readback_ns=1)))
        for key, value in (("head", "b"*40), ("reporter_post", 201), ("rendering", dict(issue_link=True))):
            self.assertFalse(wiki.unchanged(first, dict(first, **{key: value})))

    def test_denial_requires_specific_status(self):
        with patch.object(rest_client, "exchange", return_value={"status": 200, "body": {}}):
            with self.assertRaises(snapshot.CheckpointError):
                wiki.request(None, "", "/projects/1/wikis/Home", status=404)

    def test_wrong_executable_fails_before_start(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name)/"wrong"
            path.write_bytes(b"fixture")
            with self.assertRaises(snapshot.CheckpointError):
                wiki.verify_binary(path, "0"*64)

    def test_rejects_low_scratch_before_postgres(self):
        with patch.object(wiki.shutil, "disk_usage") as usage, patch.object(
                snapshot, "cluster", side_effect=AssertionError):
            usage.return_value.free = 0
            with self.assertRaises(snapshot.CheckpointError):
                wiki.diagnostic({}, None, None)


if __name__ == "__main__":
    unittest.main()
