"""Offline controls for wiki slug reuse after an explicit move."""

import unittest
from unittest.mock import Mock, patch

import wiki_follow as wiki
import wiki_reuse_local as reuse


class WikiReuse(unittest.TestCase):
    def test_map_is_cleared_on_creation(self):
        self.assertTrue(reuse.mapped("---\nDocs/Start-Here: Guide/Install\n"))
        self.assertFalse(reuse.mapped("--- {}\n"))
        for raw in ("", "---\nUnknown: Elsewhere\n", "Docs/Start-Here: Other/Install"):
            with self.assertRaises(ValueError):
                reuse.mapped(raw)

    def test_moved_document_has_exact_destination(self):
        audit = reuse.web_result("moved", "reporter", 302, reuse.LOCATION, None)
        self.assertEqual(audit["failures"], [])
        for code, location in [(307, reuse.LOCATION), (302, reuse.LOCATION + "x"), (200, None)]:
            row = reuse.web_result("moved", "reporter", code, location, None)
            self.assertEqual(row["failures"], ["redirect"])

    def test_replacement_is_a_distinct_article(self):
        body = dict(
            slug=wiki.OLD,
            content=reuse.REPLACEMENT,
            container_full_path=wiki.PROJECT,
            persisted=True,
        )
        for key, value in (
            ("content", wiki.body(wiki.OLD, False)),
            ("slug", wiki.NEW),
            ("container_full_path", "other/project"),
            ("persisted", False),
        ):
            row = reuse.web_result("reused", "reporter", 200, None, body | {key: value})
            self.assertEqual(row["failures"], ["article"])
        self.assertEqual(reuse.web_result("reused", "owner", 200, None, body)["failures"], [])

    def test_stale_redirect_and_writer_fallback_are_distinct(self):
        stale = reuse.web_result("deleted", "owner", 302, reuse.LOCATION, None)
        editing = reuse.web_result(
            "deleted", "owner", 307, wiki.PREFIX + wiki.OLD + "?view=create", None
        )
        self.assertEqual(stale["failures"], ["stale_redirect"])
        self.assertEqual(editing["failures"], ["missing_status"])
        self.assertEqual(reuse.web_result("deleted", "reporter", 404, None, None)["failures"], [])

    def test_identical_body_cannot_substitute_for_new_id(self):
        payload = dict(slug=wiki.OLD, content=reuse.REPLACEMENT, wiki_page_meta_id=4)
        self.assertEqual(
            reuse.replacement_id(payload, {wiki.NEW: 1, wiki.OTHER: 2, wiki.HOME: 3}), 4
        )
        for value in (1, True, "4", 2.0, None):
            with self.assertRaises(ValueError):
                reuse.replacement_id(payload | {"wiki_page_meta_id": value}, {wiki.NEW: 1})

    def test_no_external_destination(self):
        with patch("wiki_reuse_local.http.client.HTTPConnection") as connector:
            for base in ("http://example.invalid", "http://127.0.0.1:8000/other"):
                with self.assertRaises(ValueError):
                    reuse.web(None, dict(base=base), "moved", "owner")
            connector.assert_not_called()

    def test_old_redirect_is_not_restored_after_replacement_deletion(self):
        driver = Mock()
        driver.seed.return_value = (
            "/projects/1/wikis",
            {wiki.OLD: 1, wiki.OTHER: 2, wiki.HOME: 3},
            7,
        )
        driver.save.side_effect = [1, 3]
        driver.browser.fixture.api.side_effect = [
            [{"id": 7, "access_level": 20}],
            dict(slug=wiki.OLD, content=reuse.REPLACEMENT, wiki_page_meta_id=4),
        ]
        driver.git_read.side_effect = [{"head": "a" * 40}, {"head": "b" * 40}]

        def query(person, path, case):
            self.assertEqual(person, case.role)
            if case.method == "DELETE":
                self.assertEqual(case.slug, wiki.OLD)
                return 204, {}
            if case.status == 404:
                return 404, {}
            replaced = case.slug == wiki.OLD
            return 200, dict(
                slug=case.slug,
                format="markdown",
                wiki_page_meta_id=4 if replaced else 1,
                content=reuse.REPLACEMENT if replaced else wiki.body(wiki.NEW, True),
            )

        def site(driver, person, phase, role):
            if phase == "missing":
                return reuse.web_result(phase, role, 404, None, None)
            if phase == "reused":
                return reuse.web_result(
                    phase,
                    role,
                    200,
                    None,
                    dict(
                        slug=wiki.OLD,
                        content=reuse.REPLACEMENT,
                        container_full_path=wiki.PROJECT,
                        persisted=True,
                    ),
                )
            return reuse.web_result(phase, role, 302, reuse.LOCATION, None)

        trees = [
            dict(selector=p + ".git", head=h * 40, failures=["stale_map"])
            for p, h in (("reused", "c"), ("deleted", "d"))
        ]
        out = dict(steps=[], heads={})
        with (
            patch("wiki_reuse_local.versions.request", side_effect=query),
            patch("wiki_reuse_local.measure_tree", side_effect=trees),
            patch("wiki_reuse_local.web", side_effect=site),
        ):
            reuse.exercise(driver, None, None, {"owner": "owner", "reporter": "reporter"}, out)
        self.assertEqual(len(out["steps"]), 23)
        self.assertEqual(
            out["differences"],
            ["reused.git", "deleted.git", "deleted.owner.web", "deleted.reporter.web"],
        )
