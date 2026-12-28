"""Offline selector attribution and denominator controls."""

import json
from pathlib import Path
import tempfile
import unittest

import ledger
import selector_inventory as s
import selector_inventory_formats as f
import users


A = "GET /user"
B = "GET /users/:id"


def report():
    return dict(
        ce_sha=ledger.CE,
        source_sha_declared="1" * 40,
        binary_sha256="2" * 64,
        driver_dirty=False,
        driver_sha="3" * 40,
        paired=False,
        behavioral_passes=0,
        stage="finished",
        blocked_legs=list(ledger.LEGS),
        requested_routes=[A],
        steps=[dict(route=A, selector="seed", status=200)],
    )


def profile():
    item = dict(case_id="case", steps=[dict(id="read"), dict(id="restart")])
    data = report()
    del data["requested_routes"], data["steps"]
    return dict(
        data,
        review=[dict(id=A, kind="rest", scenario_ids=["case"])],
        profile=[item],
        profile_sha256=ledger.digest(ledger.encode([item])),
        cases={"case": dict(route=A)},
        records=[dict(case_id="case", step="read", status=404)],
    )


class TestSelectors(unittest.TestCase):
    def test_exact_identity(self):
        data = report()
        data["steps"].append(dict(route="GET /users/:other", selector="other", status=200))
        data["requested_routes"].append("GET /users/:other")
        parsed = f.parse("projects", data)
        self.assertNotIn(B, parsed["declared"])
        self.assertIn("GET /users/:other", parsed["declared"])

    def test_declared_does_not_make_call(self):
        data = report()
        data["requested_routes"].append(B)
        parsed = f.parse("projects", data)
        self.assertEqual({row["id"] for row in parsed["steps"] if row["state"] == "called"}, {A})
        self.assertIn(B, parsed["declared"])

    def test_duplicate_declaration(self):
        data = report()
        data["requested_routes"].append(A)
        with self.assertRaises(ValueError):
            f.parse("projects", data)

    def test_duplicate_selector(self):
        data = report()
        data["steps"] *= 2
        with self.assertRaises(ValueError):
            f.parse("projects", data)

    def test_skipped_and_non_http(self):
        data = report()
        data["steps"] = [
            dict(route=A, selector="blocked", status="blocked"),
            dict(route=B, selector="skipped", status="skipped"),
            dict(route=None, selector="queue", status=[1, 0]),
        ]
        parsed = f.parse("effects", data)
        self.assertEqual([x["state"] for x in parsed["steps"]], ["blocked", "skipped"])
        self.assertEqual(parsed["non_rest"], 1)

    def test_extensions_stay_outside_registry(self):
        data = report()
        data["steps"].append(
            dict(selector="health", route=None, extension="GET /-/health", status=200)
        )
        parsed = f.parse("admin", data)
        self.assertEqual(len(parsed["steps"]), 1)
        self.assertEqual(parsed["extensions"][0]["id"], "GET /-/health")

    def test_dependency_can_block_a_numeric_read(self):
        data = profile()
        data["records"][0].update(outcome="blocked", status=200)
        parsed = f.parse("reviews", data)
        self.assertEqual(parsed["steps"][0]["state"], "blocked")
        self.assertEqual(parsed["steps"][0]["http_status"], 200)

    def test_unregistered_exact_route(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            (folder / "projects.json").write_bytes(ledger.encode(report()))
            summary, rows, steps = s.collect({B: "W01"}, folder, "1" * 40, "2" * 64)
            self.assertEqual(summary["unknown"][0]["id"], A)
            self.assertEqual(rows[0]["status"], "unmapped")
            self.assertFalse(steps[0]["registered"])

    def test_content_stage_binding(self):
        data = profile()
        row = data.pop("records")[0]
        data["results"] = [dict(stage=row.pop("step"), api=[row])]
        parsed = f.parse("content", data)
        self.assertEqual(parsed["steps"][0]["step"], "read")
        self.assertEqual(parsed["steps"][0]["http_status"], 404)

    def test_releases_must_have_one_unambiguous_operation(self):
        data = profile()
        data["plan"] = [dict(case_id="case", operation="download")]
        data["contracts"] = dict(download=dict(route=A))
        del data["cases"], data["records"][0]["step"]
        with self.assertRaises(ValueError):
            f.parse("releases", data)
        data["profile"][0]["steps"].pop()
        data["profile_sha256"] = ledger.digest(ledger.encode(data["profile"]))
        self.assertEqual(f.parse("releases", data)["steps"][0]["http_status"], 404)

    def test_invalid_status(self):
        for status in (True, 0, 600, "200", None):
            data = report()
            data["steps"][0]["status"] = status
            with self.assertRaises(ValueError):
                f.parse("effects", data)

    def test_review_missing(self):
        parsed = f.parse("reviews", profile())
        self.assertEqual({r["state"] for r in parsed["steps"]}, {"missing", "called"})

    def test_profile_binding(self):
        data = profile()
        data["cases"]["case"]["route"] = B
        with self.assertRaises(ValueError):
            f.parse("reviews", data)
        data = profile()
        data["review"] *= 2
        with self.assertRaises(ValueError):
            f.parse("reviews", data)

    def test_changed_profile(self):
        data = profile()
        data["profile"][0]["steps"].pop()
        with self.assertRaises(ValueError):
            f.parse("reviews", data)

    def test_duplicate_record(self):
        data = profile()
        data["records"] *= 2
        with self.assertRaises(ValueError):
            f.parse("reviews", data)

    def test_unplanned_record(self):
        data = profile()
        data["records"][0]["step"] = "other"
        with self.assertRaises(ValueError):
            f.parse("reviews", data)

    def test_w01_sidecar(self):
        users_data = dict(
            plan_sha256=ledger.digest(ledger.encode(users.plan())),
            profile_sha256=ledger.digest(ledger.encode(users.profile())),
            records=[],
        )
        review = list(users.reviews())
        self.assertTrue(
            all(x["state"] == "missing" for x in f.parse("users", users_data, review)["steps"])
        )
        with self.assertRaises(ValueError):
            f.parse("users", users_data, review[:1])

    def test_reviewed_wiki_clients_preserve_denial_observations(self):
        client = Path(__file__).with_name("collaboration_wiki.py")
        self.assertEqual(ledger.digest(client.read_bytes()), f.WIKI_SHA)
        data = dict(selectors=list(f.WIKI))
        for phase in ("initial", "revised", "restart"):
            data[phase] = dict(reporter_post=403, private_outsider_get=404, anonymous_get=404)
        for sha in (f.WIKI_SHA, f.PREVIOUS_WIKI_SHA):
            data["implementation_sha256"] = sha
            steps = f.parse("wiki", data)["steps"]
            self.assertEqual(len(steps), 9)
            self.assertEqual({row["state"] for row in steps}, {"called"})
        data["implementation_sha256"] = "0" * 64
        self.assertEqual(f.parse("wiki", data)["steps"], [])

    def test_wiki_declaration_vs_saved_status(self):
        data = dict(
            selectors=list(f.WIKI) + ["git-http .wiki.git"],
            implementation_sha256=f.WIKI_SHA,
            initial=dict(reporter_post=403),
            revised={},
            restart={},
        )
        parsed = f.parse("wiki", data)
        self.assertIn("GET /projects/:id/search", parsed["declared"])
        self.assertEqual(
            {x["id"] for x in parsed["steps"] if x["state"] == "called"},
            {"POST /projects/:id/wikis"},
        )
        self.assertEqual(parsed["non_rest"], 1)

    def test_duplicate_keys(self):
        with self.assertRaises(ValueError):
            ledger.decode(b'{"x":3,"x":4}')

    def test_revision_and_parity(self):
        for bad in (
            dict(paired=True),
            dict(behavioral_passes=1),
            dict(driver_dirty=True),
            dict(ce_sha="a" * 40),
            dict(driver_sha=None),
            dict(blocked_legs=[]),
        ):
            with self.assertRaises(ValueError):
                s.pins("projects", dict(report(), **bad))

    def test_mixed_versions_and_missing_module(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            (folder / "projects.json").write_bytes(ledger.encode(report()))
            (folder / "effects.json").write_bytes(ledger.encode(report()))
            (folder / "planning.json").write_bytes(
                ledger.encode(dict(report(), source_sha_declared="f" * 40))
            )
            summary, rows, steps = s.collect({A: "W01", B: "W01"}, folder, "1" * 40, "2" * 64)
            self.assertEqual(summary["counts"], {"current_called": 1, "unmapped": 1})
            self.assertEqual(len(steps), 3)
            self.assertIn("users", summary["absent_modules"])
            self.assertEqual(rows[0]["current_modules"], "effects|projects")
            self.assertEqual(rows[0]["historical_modules"], "planning")
            self.assertEqual(summary["behavioral_passes"], 0)

    def test_same_revision_multiple_inputs(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            for name in ("projects.json", "projects-fixed.json"):
                (folder / name).write_bytes(ledger.encode(report()))
            with self.assertRaises(ValueError):
                s.collect({A: "W01"}, folder, "1" * 40, "2" * 64)

    def test_wrong_binary_is_historical(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            (folder / "projects.json").write_text(json.dumps(report()))
            summary, rows, _ = s.collect({A: "W01"}, folder, "1" * 40, "b" * 64)
            self.assertEqual(rows[0]["status"], "historical_called")
            self.assertEqual(summary["counts"], {"historical_called": 1})


if __name__ == "__main__":
    unittest.main()
