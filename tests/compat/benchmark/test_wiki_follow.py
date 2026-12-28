"""Offline controls for the T04/W06 wiki browser journey."""

import unittest

import wiki_follow as wiki


BASE = "http://127.0.0.1:8123"
IDS = {wiki.HOME: 1, wiki.OLD: 2, wiki.NEW: 2, wiki.OTHER: 3}


def record(step="follow", moved=True):
    slug = wiki.NEW if moved else wiki.OLD
    target = wiki.HOME if step == "home" else slug
    content = wiki.body(target, moved)
    path = wiki.PREFIX + target
    return dict(
        status=200,
        api_status=200,
        active=BASE + path,
        response=BASE + path,
        info=dict(
            persisted=True,
            content=content,
            slug=target,
            path=path,
            container_full_path=wiki.PROJECT,
            format="markdown",
        ),
        api=dict(content=content, slug=target, wiki_page_meta_id=IDS[target], format="markdown"),
        visible=wiki.marker(target),
        entry=True,
        page="projects:wikis:show",
        size=[1440, 900],
        link=BASE + wiki.PREFIX + slug if step == "home" else None,
        redirects=[],
        errors=0,
    )


def evaluate(row, step="follow", moved=True):
    return wiki.failures(row, BASE, IDS, "desktop", step, moved)


class WikiFollow(unittest.TestCase):
    def test_before_and_after(self):
        for moved in (False, True):
            for step in ("home", "follow", "reload"):
                self.assertEqual(evaluate(record(step, moved), step, moved), [])

    def test_stale_markdown_destination(self):
        row = record("home")
        row["link"] = BASE + wiki.PREFIX + wiki.OLD
        self.assertIn("link", evaluate(row, "home"))

    def test_wrong_active_identity_with_same_content(self):
        row = record()
        other = wiki.OTHER
        path = wiki.PREFIX + other
        row.update(active=BASE + path, response=BASE + path)
        row["api"].update(slug=other, wiki_page_meta_id=IDS[other])
        row["info"].update(slug=other, path=path)
        self.assertEqual(wiki.body(other, True), wiki.body(wiki.NEW, True))
        self.assertEqual(set(evaluate(row)), {"active", "response", "info", "api_slug", "identity"})

        self.assertTrue(wiki.rejected_decoy(row, evaluate(row), BASE, IDS))
        row["api"]["wiki_page_meta_id"] = 3.0
        self.assertFalse(wiki.rejected_decoy(row, evaluate(row), BASE, IDS))

    def test_rest_identity_is_required(self):
        for value in (None, True, 2.0, "2", 3):
            row = record()
            row["api"]["wiki_page_meta_id"] = value
            self.assertIn("identity", evaluate(row))

    def test_reloaded_view_must_agree_with_api(self):
        row = record()
        row["visible"] = wiki.marker(wiki.OLD)
        row["info"]["content"] = wiki.body(wiki.OLD, False)
        self.assertEqual(set(evaluate(row, "reload")), {"info", "content"})

    def test_missing_entry_or_wrong_viewport(self):
        for key, value in (
            ("entry", False),
            ("size", [390, 844]),
            ("page", "projects:wikis:index"),
            ("errors", 1),
            ("api_status", 404),
            ("status", 404),
        ):
            row = record()
            row[key] = value
            self.assertTrue(evaluate(row))

    def test_historical_url_requires_found_and_notice(self):
        row = record()
        old = BASE + wiki.PREFIX + wiki.OLD
        dest = row["active"] + "?redirected_from=" + wiki.OLD
        row.update(
            active=dest,
            response=dest,
            redirects=[(old, 302, dest)],
            notice=True,
            old_api_status=404,
        )
        self.assertEqual(evaluate(row, "legacy"), [])
        for chain in ([], [(old, 307, dest)], [(old, 302, dest), (dest, 302, old)]):
            self.assertIn("redirect", evaluate(row | {"redirects": chain}, "legacy"))
        self.assertIn("notice", evaluate(row | {"notice": False}, "legacy"))

        self.assertIn("old_api", evaluate(row | {"old_api_status": 200}, "legacy"))

    def test_decoy_control_is_not_a_product_difference(self):
        rows = [dict(selector=s, failures=[]) for s in wiki.expected()]
        self.assertEqual(wiki.differences(rows), [])
        rows[-1]["failures"] = ["negative-control"]
        self.assertEqual(wiki.differences(rows), [rows[-1]["selector"]])

    def test_missing_repeated_or_misordered_probe(self):
        rows = [dict(selector=s, failures=[]) for s in wiki.expected()]
        for invalid in (rows[:-1], rows + [rows[-1]], rows[::-1], rows[1:] + [rows[-1]]):
            with self.assertRaises(ValueError):
                wiki.differences(invalid)

    def test_project_and_source_are_pinned(self):
        row = record()
        row["active"] = "http://127.0.0.1:8124" + wiki.PREFIX + wiki.NEW
        row["info"]["container_full_path"] = "other/wiki"
        self.assertEqual(set(evaluate(row)), {"active", "info"})
