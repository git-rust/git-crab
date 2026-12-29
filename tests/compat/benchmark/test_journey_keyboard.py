"""Offline R00 keyboard traces, including a real-looking HTTP 200 on the wrong issue."""

import unittest
import journey_keyboard as nav


def step(key):
    stage, actor, action = key.split(".")
    row = dict(
        selector=key,
        role=actor,
        viewport=dict(nav.PLAN[stage])[actor],
        status=200,
        api=200,
        errors=0,
        route=True,
        asset=True,
        content=True,
        identity=True,
        authorized=True,
        rest_identity=True,
        title_link=True,
    )
    if action in ("mr", "back"):
        row.update(dom_reference=True, ssr_reference=True, focused=True, in_view=True)
        if action == "mr":
            row.update(tabs=3, enter=True)
        else:
            row.update(
                history_advanced=True,
                history_restored=True,
                history=[0, 1, 0],
                entries=["mr", "issue"],
            )
    else:
        row.update(active_status=200, active_target=True)
    return row


class Navigation(unittest.TestCase):
    def setUp(self):
        self.steps = [step(k) for k in nav.selectors()]
        self.decoy = dict(
            step("reloaded.developer.enter"),
            route=False,
            content=False,
            identity=False,
            active_target=False,
            title_link=False,
        )

    def test_four_crossed_roles_and_viewports_without_component_votes(self):
        report = nav.assess(self.steps, self.decoy)
        self.assertEqual(len(self.steps), 16)
        self.assertEqual(report["observed"], 16)
        self.assertEqual(report["different"], {})
        self.assertEqual(report["component_votes"], 0)
        self.assertEqual(len({(r["role"], r["viewport"]) for r in self.steps}), 4)

    def test_false_success_and_spoofed_control_fail(self):
        for key, value in (
            ("route", True),
            ("identity", True),
            ("active_target", True),
            ("api", 404),
            ("active_status", 404),
            ("status", 404),
            ("rest_identity", False),
        ):
            with self.subTest(key), self.assertRaises(ValueError):
                nav.assess(self.steps, self.decoy | {key: value})

    def test_missing_or_duplicate_back_cannot_be_filled_by_control(self):
        for rows in (self.steps[:-1], self.steps + [self.decoy], self.steps[:-1] + [self.steps[0]]):
            with self.assertRaises(ValueError):
                nav.assess(rows, self.decoy)

    def test_role_client_and_route_authorization_are_locked(self):
        for edit in (
            dict(role="developer"),
            dict(viewport="mobile"),
            dict(authorized=False),
            dict(status=200.0),
        ):
            with self.subTest(edit), self.assertRaises(ValueError):
                nav.assess([self.steps[0] | edit] + self.steps[1:], self.decoy)

    def test_focus_visibility_and_back_history_are_independent(self):
        for index, field in (
            (0, "focused"),
            (0, "enter"),
            (0, "in_view"),
            (0, "tabs"),
            (3, "focused"),
            (3, "route"),
        ):
            rows = self.steps.copy()
            rows[index] = rows[index] | {field: False}
            self.assertEqual(
                nav.assess(rows, self.decoy)["different"], {rows[index]["selector"]: [field]}
            )

    def test_wrong_job_or_task_after_reload_is_visible(self):
        rows = self.steps.copy()
        rows[2] = rows[2] | {"active_target": False}
        self.assertEqual(
            nav.assess(rows, self.decoy)["different"], {"merged.owner.reload": ["active_target"]}
        )

    def test_one_unexpected_page_error_cannot_pass(self):
        self.steps[1]["errors"] = 1
        self.assertEqual(nav.assess(self.steps, self.decoy)["observed"], 15)

    def test_history_can_return_without_a_new_document(self):
        row = self.steps[3] | dict(status=None)
        self.assertEqual(nav.differences(row), [])
        for key in ("route", "dom_reference"):
            self.assertIn(key, nav.differences(row | {key: False}))
        self.assertIn(
            "history_restored",
            nav.differences(row | dict(history=[0, 1, 1], history_restored=False)),
        )
        with self.assertRaises(ValueError):
            nav.differences(self.steps[2] | {"status": None})

    def test_inconsistent_history_is_not_a_restored_page(self):
        for edit in (
            dict(history=[0, 0, 0]),
            dict(history=[0, 1, 1]),
            dict(entries=["issue", "mr"]),
        ):
            with self.subTest(edit), self.assertRaises(ValueError):
                nav.differences(self.steps[3] | edit)

    def test_api_identifies_all_three_dimensions(self):
        target = dict(id=183, iid=2, project_id=4)
        self.assertTrue(nav.same_item(target, target))
        for key, value in (("id", 1), ("iid", 1), ("project_id", 2), ("id", 183.0)):
            self.assertFalse(nav.same_item(target | {key: value}, target))

    def test_url_shape_for_active_issue(self):
        base = "http://127.0.0.1:19876"
        path = "/group/demo/-/work_items/2"
        self.assertEqual(nav.issue_iid(base + path, base, path), 2)
        self.assertEqual(nav.issue_iid(base + path[:-1] + "1", base, path), 1)
        for url in (
            base + path + "?x=3",
            base + path + "#footer",
            base + path + "/",
            base + path.replace("/demo/", "/demo2/"),
            base + path[:-1] + "01",
            "https://example.invalid" + path,
        ):
            self.assertIsNone(nav.issue_iid(url, base, path))
