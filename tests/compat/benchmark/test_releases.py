"""Offline checks for W09. No network, server, registry or deployment target."""

import unittest
from unittest.mock import Mock, patch

import ledger
import releases_contracts as releases
import releases_local


def step(operation, stage=None):
    return next(row for row in releases.plan() if row["operation"] == operation and (not stage or row["stage"] == stage))


def description(tag, html=False, updated=False):
    first = tag == "v1.0"
    sha = ("a" if first else "b") * 40
    path = "/benchowner/probe-http/-/"
    archive = f"http://127.0.0.1:9021{path}archive/{tag}/probe-http-{tag}."
    formats = ["zip", "tar", "tar.bz2", "tar.gz"]
    title = tag + (" revised" if updated else "")
    result = dict(tag_name=tag, name=title, description="Notes for " + title, commit=dict(id=sha),
                  released_at="2024-01-01T01:00:00+01:00" if first else "2024-02-01T00:00:00.000Z",
                  commit_path=path + "commit/" + sha, tag_path=path + "tags/" + tag,
                  author=dict(username="benchowner"), upcoming_release=False,
                  assets=dict(count=4, links=[], sources=[dict(format=f, url=archive + f) for f in formats]))
    if html:
        result["description_html"] = "<p>" + result["description"] + "</p>"
    return result


def asset():
    return dict(id=19, name="one", url="http://127.0.0.1:9021/w09/one.bin", link_type="package",
                direct_asset_url="http://127.0.0.1:9021/benchowner/probe-http/-/releases/v2.0/downloads/files/one.bin")


def timeline():
    return [dict(case_id=row["case_id"], status=releases.ROUTES[row["operation"]][2],
                 outcome="local_match", differences=[]) for row in releases.plan()]


class Releases(unittest.TestCase):
    def setUp(self):
        self.fixture = releases.Fixture(3, 9021, "a" * 40, "b" * 40)

    def test_selectors_roles_and_plan(self):
        catalog = {k: {"route": method + " " + path} for k, (method, path, _, _) in releases.ROUTES.items()}
        profile = list(releases.profile())
        ids = [row["case_id"] for row in profile]
        self.assertEqual(len(ids), 95)
        self.assertEqual(len(list(ledger.plan_steps(profile))), len(ids) * len(ledger.LEGS))
        mappings = list(releases.mappings(catalog))
        self.assertEqual(len(mappings), 18)
        self.assertCountEqual([cid for row in mappings for cid in row["scenario_ids"]], ids)
        self.assertEqual(set(catalog), {p["operation"] for p in releases.plan()})
        self.assertEqual({r["role"] for r in releases.plan() if r["operation"].startswith("deny_")}, {"reporter"})

    def test_paths_are_required_and_bound_to_git(self):
        payload = description("v1.0")
        self.assertEqual(self.fixture.check_release(payload, "v1.0", None, False, "detail"), [])
        del payload["tag_path"]
        payload["commit_path"] = "/wrong"
        payload["commit"]["id"] = "b" * 40
        diff = self.fixture.check_release(payload, "v1.0", None, False, "detail")
        self.assertCountEqual(diff, ["/tag_path:missing", "/commit_path:value", "/commit/id:value"])

    def test_rendered_is_opt_in_and_requires_current_description(self):
        payload = description("v2.0", updated=True)
        check = self.fixture.check_release
        self.assertIn("description_html:missing", check(payload, "v2.0", None, True, "html"))
        payload["description_html"] = "<p>Notes for v2.0</p>"
        self.assertIn("description_html:content", check(payload, "v2.0", None, True, "html"))
        self.assertIn("unexpected_html", check(payload, "v2.0", None, True, "detail"))
        self.assertEqual(check(description("v2.0", True, True), "v2.0", None, True, "html"), [])

    def test_archives_and_release_timestamp(self):
        payload = description("v1.0")
        payload["assets"]["sources"][1]["url"] += ".stale"
        payload["released_at"] = None
        self.assertCountEqual(self.fixture.check_release(payload, "v1.0", None, False, "detail"),
                              ["sources", "released_at:timestamp"])

    def test_list_order_and_mutation(self):
        row = dict(step("paths"), link=None)
        data = [description("v2.0"), description("v1.0")]
        check = self.fixture.assess
        self.assertEqual(check(row, 200, None, data), [])
        self.assertIn("0:/tag_name:value", check(row, 200, None, data[::-1]))
        self.assertEqual(check(row, 200, None, data[:1]), ["count"])
        data[0]["assets"]["links"] = [asset()]
        self.assertIn("0:/assets/links:length", check(row, 200, None, data))

    def test_duplicate_and_denied_write_readback(self):
        request = self.fixture.request
        self.assertNotEqual(request(step("duplicate"))[3]["description"], request(step("create"))[3]["description"])
        self.assertEqual(self.fixture.assess(step("duplicate"), 201, None, {}), ["status"])
        self.assertEqual(self.fixture.assess(step("deny_delete"), 200, None, {}), ["status"])
        stale = description("v2.0", updated=True)
        self.assertIn("/description:value", self.fixture.assess(step("detail"), 200, None, stale))

    def test_link_schema_and_identity(self):
        check = self.fixture.assess
        self.assertEqual(check(step("add"), 201, None, asset()), [])
        self.assertEqual(check(step("link"), 200, None, dict(asset(), id=True)), ["/id:type"])
        self.assertEqual(check(step("link"), 200, None, dict(asset(), id=23)), ["/id:value"])
        self.assertEqual(check(step("link"), 200, None, dict(asset(), extra="private")), ["unexpected_link_field"])
        self.assertEqual(check(step("link"), 200, None, dict(asset(), external=1)), ["external:type"])
        self.assertEqual(check(step("link"), 200, None, asset()), [])

    def test_latest_preserves_suffix_and_origin(self):
        self.fixture.link = 19
        check = self.fixture.assess
        target = "/api/v4/projects/3/releases/v2.0/assets/links/19"
        self.assertEqual(self.fixture.request(step("latest_link"))[2], target.replace("v2.0", "permalink/latest"))
        self.assertEqual(check(step("latest_link"), 302, target, None), [])
        self.assertEqual(check(step("latest_link"), 302, "http://127.0.0.1:9021" + target, None), [])
        self.assertEqual(check(step("latest_link"), 302, "http://127.0.0.1:9022" + target, None), ["location"])
        self.assertEqual(check(step("latest_link"), 302, target[:-3], None), ["location"])
        self.assertEqual(check(step("download"), 302, asset()["url"], None), [])
        self.assertEqual(check(step("download"), 302, "/incorrect", None), ["location"])

    def test_delete_omits_prior_link(self):
        payload = description("v2.0", updated=True)
        self.assertEqual(self.fixture.assess(step("delete"), 200, None, payload), [])
        payload["assets"]["links"] = [asset()]
        self.assertEqual(self.fixture.assess(step("delete"), 200, None, payload), ["/assets/links:length"])

    def test_environment_lifecycle(self):
        data = dict(id=7, name="w09dev", slug="w09dev", tier="development", auto_stop_setting="always",
                    description="original", state="available")
        check = self.fixture.assess
        self.assertEqual(check(step("new"), 201, None, data), [])
        self.assertEqual(self.fixture.request(step("active"))[2], "/api/v4/projects/3/environments/7")
        self.assertEqual(check(step("active"), 204, None, b""), ["status"])
        data["description"] = "revised"
        self.assertEqual(check(step("environment", "restarted"), 200, None, data), [])
        self.assertEqual(check(step("environment", "updated"), 200, None, data), ["/state:value"])
        data["state"] = "stopped"
        self.assertEqual(check(step("environment", "updated"), 200, None, data), [])
        self.assertEqual(check(step("destroy"), 204, None, b"stale"), ["body"])

    def test_failed_identity_is_not_used_for_requests(self):
        self.assertEqual(self.fixture.assess(step("new"), 201, None, {"id": True}), ["id"])
        self.assertIsNone(self.fixture.request(step("environment")))
        self.assertIsNone(self.fixture.request(step("latest_link")))
        records = []
        releases.execute("restarted", self.fixture, lambda *_: (500, None, None), records)
        self.assertIn("blocked", [r["outcome"] for r in records])
        self.assertNotIn("local_match", [r["outcome"] for r in records])

    def test_no_missing_restart_mutation_or_tag_is_credited(self):
        rows = timeline()
        refs = dict.fromkeys(releases.STAGES, True)
        self.assertEqual(releases.complete(rows, refs), "local_match")
        for stage in releases.STAGES:
            self.assertEqual(releases.complete(rows, refs | {stage: False}), "difference")
            with self.assertRaises(ValueError):
                releases.complete(rows, {k: v for k, v in refs.items() if k != stage})
        with self.assertRaises(ValueError):
            releases.complete(rows[:-1], refs)
        rows[0]["status"] = 404
        self.assertEqual(releases.complete(rows, refs), "difference")

    def test_driver_does_not_follow_location_or_echo_body(self):
        with patch.object(releases_local.http.client, "HTTPConnection") as connect:
            response = connect.return_value.getresponse.return_value
            response.status = 302
            response.getheader.return_value = "/never"
            response.read.return_value = b"ignored"
            status, location, _ = releases_local.exchange(Mock(poll=lambda: None), 9021, "fixture",
                                                         "GET", "/api/v4/projects/3/releases/permalink/latest", None)
            self.assertEqual((status, location), (302, "/never"))
            connect.assert_called_once_with("127.0.0.1", 9021, timeout=15)
            connect.return_value.request.assert_called_once()
            connect.return_value.close.assert_called_once()

    def test_fields_are_redacted_before_recording(self):
        data = description("v2.0", updated=True)
        data["name"] = "private"
        data["private"] = "sensitive"
        records = []
        releases.execute("initial", self.fixture, lambda *_: (200, None, data), records)
        self.assertNotIn(b"private", ledger.encode(records))
        self.assertNotIn(b"sensitive", ledger.encode(records))


if __name__ == "__main__":
    unittest.main()
