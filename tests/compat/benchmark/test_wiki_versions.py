"""Offline controls for the W06 REST history matrix."""

import unittest
from unittest.mock import Mock, patch

import wiki_follow as wiki
import wiki_versions_local as versions


HEADS = {"original": "a" * 40, "moved": "b" * 40, "deleted": "c" * 40}
IDS = {wiki.OLD: 1, wiki.NEW: 1, wiki.OTHER: 2, wiki.HOME: 3}


def payload(slug):
    return dict(
        slug=slug,
        wiki_page_meta_id=IDS[slug],
        format="markdown",
        content=wiki.body(slug, slug != wiki.OLD),
    )


def observations():
    rows = []
    for case in versions.plan(HEADS):
        status = case.status
        rows.append(
            versions.observation(case, status, payload(case.slug) if status == 200 else {}, IDS)
        )
    return rows


class WikiVersions(unittest.TestCase):
    def test_exact_matrix_and_delete(self):
        rows = observations()
        self.assertEqual(len(rows), 45)
        self.assertEqual(versions.differences(rows, HEADS), [])
        self.assertEqual(sum(r["status"] == 204 for r in rows), 1)
        self.assertEqual(len({r["selector"] for r in rows}), len(rows))

    def test_explicit_and_unversioned_old_slug_are_both_missing(self):
        cases = {c.key: c for c in versions.plan(HEADS)}
        for role in ("owner", "reporter"):
            for suffix in ("live", "moved"):
                case = cases[f"moved.{role}.old.{suffix}"]
                self.assertEqual(case.status, 404)
                self.assertEqual(
                    versions.observation(case, 200, payload(wiki.NEW), IDS)["failures"], ["status"]
                )
            self.assertEqual(cases[f"moved.{role}.old.original"].status, 200)

    def test_old_head_keeps_old_text_after_deletion(self):
        cases = {c.key: c for c in versions.plan(HEADS)}
        case = cases["deleted.reporter.old.original"]
        self.assertEqual(case.status, 200)
        row = versions.observation(
            case, 200, payload(wiki.OLD) | {"content": wiki.body(wiki.NEW, True)}, IDS
        )
        self.assertEqual(row["failures"], ["content"])
        self.assertEqual(cases["deleted.reporter.new.moved"].status, 200)
        self.assertEqual(cases["deleted.reporter.new.deleted"].status, 404)

    def test_same_text_at_another_id_is_rejected(self):
        case = next(c for c in versions.plan(HEADS) if c.key == "moved.owner.new.live")
        self.assertEqual(payload(wiki.OTHER)["content"], payload(wiki.NEW)["content"])
        row = versions.observation(case, 200, payload(wiki.OTHER), IDS)
        self.assertEqual(set(row["failures"]), {"identity", "slug"})
        for value in (None, True, 1.0, "1"):
            row = versions.observation(
                case, 200, payload(wiki.NEW) | {"wiki_page_meta_id": value}, IDS
            )
            self.assertEqual(row["failures"], ["identity"])

    def test_missing_and_repeated_rows_are_incomplete(self):
        rows = observations()
        for bad in (rows[:-1], rows + rows[-1:], rows[::-1], rows[1:] + rows[-1:]):
            with self.assertRaises(ValueError):
                versions.differences(bad, HEADS)

    def test_wrong_version_binding(self):
        rows = observations()
        altered = [
            r | {"version": HEADS["deleted"]} if r["version"] == HEADS["moved"] else r for r in rows
        ]
        with self.assertRaises(ValueError):
            versions.differences(altered, HEADS)

    def test_equal_or_abbreviated_heads_are_invalid(self):
        for bad in (HEADS["moved"], "deadbeef", None):
            with self.assertRaises(ValueError):
                versions.differences(observations(), HEADS | {"original": bad})

    def test_404_cannot_be_a_redirect(self):
        case = next(c for c in versions.plan(HEADS) if c.key == "moved.reporter.old.live")
        for code in (301, 302, 307, 403, 500):
            self.assertEqual(versions.observation(case, code, {}, IDS)["failures"], ["status"])

    def test_only_owned_loopback_origins(self):
        case = next(versions.plan(HEADS))
        with patch("wiki_versions_local.http.client.HTTPConnection") as connector:
            for base in (
                "https://example.invalid",
                "http://127.0.0.1:8000/x",
                "http://localhost:9000",
            ):
                with self.assertRaises(ValueError):
                    versions.request(dict(base=base, token="fixture"), "/projects/1/wikis", case)
            connector.assert_not_called()

    def test_query_uses_the_captured_commit_and_an_encoded_slug(self):
        case = next(c for c in versions.plan(HEADS) if c.key == "moved.owner.old.original")
        with patch("wiki_versions_local.http.client.HTTPConnection") as connector:
            connection = connector.return_value
            response = connection.getresponse.return_value
            response.status = 404
            response.read.return_value = b'{"message":"missing"}'
            versions.request(
                dict(base="http://127.0.0.1:8010", token="fixture"), "/projects/2/wikis", case
            )
            self.assertEqual(
                connection.request.call_args.args,
                ("GET", "/api/v4/projects/2/wikis/Docs%2FStart-Here?version=" + HEADS["original"]),
            )
            connection.close.assert_called_once_with()

    def scripted(self, delete_status):
        driver = Mock()
        driver.seed.return_value = ("/projects/7/wikis", dict(IDS), 11)
        driver.browser.fixture.api.return_value = [{"access_level": 20, "id": 11}]
        driver.save.side_effect = [1, 3]
        driver.git_read.side_effect = [{"head": HEADS[key]} for key in ("original", "moved")]
        people = {"owner": "writer", "reporter": "reader"}
        out = {"heads": {}, "steps": []}

        def reply(person, path, case):
            self.assertEqual(person, people[case.role])
            self.assertEqual(path, "/projects/7/wikis")
            if case.method == "DELETE":
                self.assertEqual(person, "writer")
                return delete_status, {}
            if case.key in ("moved.owner.old.live", "moved.reporter.old.live"):
                return 200, payload(wiki.NEW)
            return case.status, payload(case.slug) if case.status == 200 else {}

        with (
            patch("wiki_versions_local.request", side_effect=reply),
            patch("wiki_versions_local.after_delete", return_value=HEADS["deleted"]) as deleted,
        ):
            if delete_status == 204:
                versions.exercise(driver, None, None, people, out)
                deleted.assert_called_once()
            else:
                with self.assertRaisesRegex(ValueError, "delete failed"):
                    versions.exercise(driver, None, None, people, out)
                deleted.assert_not_called()
        return out

    def test_driver_preserves_both_1009_failures_before_deletion(self):
        out = self.scripted(204)
        self.assertEqual(out["heads"], HEADS)
        self.assertEqual(out["differences"], ["moved.owner.old.live", "moved.reporter.old.live"])
        self.assertEqual(len(out["steps"]), 45)

    def test_failed_delete_blocks_all_subsequent_checks(self):
        out = self.scripted(403)
        self.assertNotIn("differences", out)
        self.assertEqual(out["steps"][-1]["selector"], "delete.owner.new")
        self.assertNotIn("deleted", out["heads"])
