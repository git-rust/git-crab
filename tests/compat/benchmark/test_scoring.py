"""Offline controls for the locked behavioral denominator."""

from copy import deepcopy
import unittest

import scoring as s


def compare(events, policy, *, leg, attempt):
    # Synthetic comparator. Never derive an outcome from a saved summary.
    status = "match"
    for event, body in events:
        if body["code"] == 501:
            status = "unsupported"
        elif body["code"] != 200:
            status = "invalid_oracle" if event["side"] == "reference" else "difference"
            break
    return dict(
        case_id=policy["case_id"],
        leg=leg,
        attempt=attempt,
        status=status,
        first_step=None if status == "match" else "read",
        diff=[],
    )


class Fixture:
    def __init__(self):
        self.profile, self.events, self.inventory, self.rules = [], [], [], {}
        self.run = dict(
            run_id="one",
            ce_sha=s.CE,
            gitcrab_sha="1" * 40,
            binary_sha256="b" * 64,
            source_dirty=False,
        )
        self.scope = dict(
            ce_sha=s.CE,
            gitcrab_sha="1" * 40,
            ce_version="19.6.2",
            blockers={},
            approved=True,
            format_version=1,
        )

    def case(
        self,
        name,
        legs=("A",),
        *,
        outcome=None,
        attempts=1,
        role="owner",
        purpose="behavior",
        client="http",
        domain="W02",
        config="default",
        state="populated",
    ):
        kind = {"behavior": "read", "integrity": "transfer"}.get(purpose, "measurement")
        driver = "contract" if kind != "measurement" else "capacity"
        self.profile.append(
            dict(
                case_id=name,
                legs=list(legs),
                role=role,
                client=client,
                domain=domain,
                config=config,
                data_state=state,
                driver=driver,
                steps=[dict(id="read", kind=kind)],
            )
        )
        self.inventory.append(
            dict(
                id=name,
                kind="rest",
                scenario_ids=[name],
                roles=[role],
                clients=[client],
                data_states=[state],
                required_legs=list(legs),
                disposition="required",
                implementation="needs_tests",
                exclusion=None,
            )
        )
        self.rules[name] = dict(
            outcome=outcome or name,
            attempts=attempts,
            purpose=purpose,
            policy=dict(version=1, case_id=name, steps=[dict(id="read")]),
        )
        for leg in legs:
            for attempt in range(1, attempts + 1):
                for side in ("reference", "candidate"):
                    event = dict(
                        run_id="one",
                        case_id=name,
                        leg=leg,
                        attempt=attempt,
                        side=side,
                        state="observed",
                        step="read",
                    )
                    self.events.append((event, dict(code=200)))

    def lock(self):
        self.scope.update(
            counts={"rest": len(self.inventory)} if self.inventory else {},
            plan_sha256=s.inventory_digest(self.inventory),
        )
        self.run.update(
            plan_sha256=self.scope["plan_sha256"],
            scope_sha256=s.digest(self.scope),
            profile_sha256=s.digest(self.profile),
        )
        return s.digest([self.run, self.rules])

    def score(self, lock=None, **options):
        return s.recompute(
            (self.run, self.scope, self.profile, self.events),
            self.rules,
            compare,
            lock_sha256=lock or self.lock(),
            inventory=self.inventory,
            **options,
        )


class Score(unittest.TestCase):
    def setUp(self):
        self.f = Fixture()

    def test_epic_example_and_missing_shard(self):
        for i in range(10):
            self.f.case(str(i))
        self.f.events[15][1]["code"] = 404
        del self.f.events[16:]
        report = self.f.score()
        score = report["full"]
        self.assertEqual((score["N"], score["P"], score["D"], score["unresolved"]), (10, 7, 1, 2))
        self.assertEqual(
            [score[k]["percent"] for k in ("compatibility", "coverage", "agreement")],
            ["70%", "80%", "87.5%"],
        )
        self.assertEqual(score["compatibility"], dict(numerator=7, denominator=10, percent="70%"))
        self.assertEqual(report["execution"]["missing"], 4)
        self.assertFalse(report["decisions"]["functional"])

    def test_empty_and_no_conclusive(self):
        report = self.f.score()
        self.assertFalse(any(report["decisions"].values()))
        self.assertEqual(report["full"]["compatibility"]["percent"], "N/A")
        self.f.case("a")
        self.f.events.clear()
        self.assertEqual(self.f.score()["full"]["agreement"]["percent"], "N/A")

    def test_no_rounding_to_green(self):
        close = s.tally(["match"] * 9999 + ["unresolved"])
        self.assertEqual(close["compatibility"]["percent"], "99.99%")
        self.assertEqual((close["P"], close["N"]), (9999, 10000))
        self.assertEqual(s.ratio(999999, 1000000)["percent"], "99.99%")
        for pair in ((5, 4), (-1, 4), (True, 1)):
            with self.assertRaises(ValueError):
                s.ratio(*pair)

    def test_difference_over_blocker_and_directional_intersection(self):
        self.f.case("x", ("A", "B", "C"))
        self.f.events[3][1]["code"] = 404
        self.f.events[5][0]["state"] = "blocked"
        report = self.f.score()
        self.assertEqual(report["full"]["D"], 1)
        self.assertEqual(report["domains"]["W02"]["directions"]["C"]["unresolved"], 1)
        self.assertEqual(report["directions"]["B"]["D"], 1)
        self.assertTrue(report["decisions"]["functional"])
        self.assertFalse(report["decisions"]["direct"])
        self.assertEqual(
            {row["reason"] for row in report["blockers"] if "case_id" in row},
            {"difference", "blocked"},
        )

    def test_roles_states_config_aliases_clients_and_links(self):
        self.f.case("x", attempts=2)
        self.f.case("alias", outcome="x")
        self.f.case("other", outcome="x", client="git")
        self.f.case("user", outcome="x", role="guest")
        self.f.case("fresh", outcome="x", state="empty")
        self.f.case("custom", outcome="x", config="custom", domain="W06")
        link = dict(self.f.inventory[0], id="second", scenario_ids=["x", "alias"])
        self.f.inventory.append(link)
        report = self.f.score()
        self.assertEqual(report["full"]["P"], 4)
        self.assertEqual(report["domains"]["W02"]["full"]["N"], 3)
        self.assertEqual(report["review"]["rest"], dict(total=7, reviewed=7, mapped=7))
        self.f.events[7][0]["state"] = "skipped"
        self.assertEqual(self.f.score()["full"]["P"], 3)

    def test_retries_cannot_erase_failure(self):
        self.f.case("x", attempts=2)
        self.f.events[1][1]["code"] = 404
        report = self.f.score()
        self.assertEqual(report["full"]["unresolved"], 1)
        self.assertIn("flaky", {row["reason"] for row in report["blockers"]})
        self.f.events.pop(0)
        self.assertEqual(self.f.score()["full"]["P"], 0)

    def test_all_unresolved_causes(self):
        for reason in ("blocked", "missing", "lab_error", "skipped", "invalid_oracle", "flaky"):
            self.f.case(reason)
            self.f.events[-1][0]["state"] = reason
        self.f.case("unsupported")
        self.f.events[-1][0]["state"] = "blocked"
        self.f.events[-1][1]["reason"] = "unsupported"
        self.f.case("proven")
        self.f.events[-1][1]["code"] = 501
        report = self.f.score()
        self.assertEqual(report["full"]["D"], 1)
        self.assertEqual(report["full"]["unresolved"], 7)
        self.assertEqual(
            {r["reason"] for r in report["blockers"] if "case_id" in r},
            {
                "missing",
                "blocked",
                "lab_error",
                "skipped",
                "invalid_oracle",
                "flaky",
                "unsupported",
            },
        )

    def test_recompute_rejects_summary_edits_and_rechecks_raw(self):
        self.f.case("x")
        report = self.f.score()
        self.f.score(expected=report)
        for key in ("N", "P", "D"):
            edited = deepcopy(report)
            edited["full"][key] = True
            with self.assertRaises(ValueError):
                self.f.score(expected=edited)
        self.f.events[0][1]["code"] = 503
        with self.assertRaises(ValueError):
            self.f.score(expected=report)
        self.assertEqual(self.f.score()["full"]["unresolved"], 1)

    def test_unsealed_and_unreviewed(self):
        self.f.case("x")
        self.f.scope.update(approved=False, blockers={"unknown_flag": 1})
        report = self.f.score()
        self.assertTrue(report["provisional"])
        self.assertFalse(any(report["decisions"].values()))
        self.f.scope.update(approved=True, blockers={})
        self.f.inventory[0]["implementation"] = "needs_review"
        self.assertTrue(self.f.score()["provisional"])

    def test_pin_and_binary_changes(self):
        self.f.case("x")
        lock = self.f.lock()
        for key, value in (("ce_sha", "d" * 40), ("source_dirty", True), ("gitcrab_sha", "3" * 40)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                f = deepcopy(self.f)
                f.run[key] = value
                f.score()
        self.f.run["binary_sha256"] = "f" * 64
        with self.assertRaises(ValueError):
            self.f.score(lock)

    def test_omissions_and_extra_events(self):
        self.f.case("x")
        self.f.case("z")
        lock = self.f.lock()
        with self.assertRaises(ValueError):
            self.f.events.append(self.f.events[0])
            self.f.score()
        self.f.events.pop()
        self.f.events[-1][0]["run_id"] = "foreign"
        with self.assertRaises(ValueError):
            self.f.score()
        self.f.profile.pop()
        del self.f.events[2:], self.f.rules["z"]
        with self.assertRaises(ValueError):
            self.f.score(lock)
        self.assertTrue(self.f.score()["provisional"])

    def test_disabled_leg_or_role_invalidates_seal(self):
        self.f.case("x")
        for key, value in (
            ("required_legs", "C"),
            ("roles", "reader"),
            ("clients", "ssh"),
            ("data_states", "empty"),
        ):
            with self.subTest(key=key):
                f = deepcopy(self.f)
                f.inventory[0][key].append(value)
                self.assertTrue(f.score()["provisional"])

    def test_partial_oracle_policy(self):
        self.f.case("x")
        self.f.profile[0]["steps"].append(dict(id="effect", kind="effect"))
        with self.assertRaises(ValueError):
            self.f.score()

    def test_unknown_attempt_and_edited_rule(self):
        self.f.case("x")
        self.f.events[1][0]["attempt"] = 2
        with self.assertRaises(ValueError):
            self.f.score()
        self.f.events[1][0]["attempt"] = 1
        lock = self.f.lock()
        self.f.rules["x"]["outcome"] = "other"
        with self.assertRaises(ValueError):
            self.f.score(lock)

    def test_no_hidden_exclusion_or_renamed_behavioral_case(self):
        self.f.case("x")
        self.f.inventory[0]["exclusion"] = "known_issue"
        with self.assertRaises(ValueError):
            self.f.score()
        self.f.inventory[0]["exclusion"] = None
        self.f.rules["x"]["purpose"] = "service_limit"
        with self.assertRaises(ValueError):
            self.f.score()

    def test_inventory_products_and_digest(self):
        self.f.case("x")
        self.f.case("y", role="guest", client="browser")
        self.f.inventory.pop()
        self.f.inventory[0].update(
            roles=["owner", "guest"], clients=["http", "browser"], scenario_ids=["x", "y"]
        )
        self.assertTrue(self.f.score()["provisional"])
        lock = self.f.lock()
        self.f.inventory[0]["id"] = "changed"
        with self.assertRaises(ValueError):
            self.f.score(lock)

    def test_release_requires_all_dimensions(self):
        self.f.case("x", s.LEGS)
        self.assertFalse(self.f.score()["decisions"]["release"])
        self.f.case("integrity", s.LEGS[1:], purpose="integrity")
        self.f.case("performance", purpose="performance")
        self.f.case("limits", purpose="service_limit")
        report = self.f.score()
        self.assertTrue(all(report["decisions"].values()))
        self.assertEqual(report["full"]["N"], 1)
        self.f.events[-1][0]["state"] = "lab_error"
        result = self.f.score()
        self.assertTrue(result["decisions"]["performance"])
        self.assertFalse(result["decisions"]["release"])
        self.assertEqual(result["full"]["P"], 1)


if __name__ == "__main__":
    unittest.main()
