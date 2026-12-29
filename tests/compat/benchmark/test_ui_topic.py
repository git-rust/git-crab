"""Offline controls for the T04 topic browser adapter."""

import unittest
from copy import deepcopy

import ui
import ui_topic as topic


class TestTopic(unittest.TestCase):
    def setUp(self):
        self.ids = {name: i for i, name in enumerate(topic.PUBLIC, 1)}
        self.ids[topic.HIDDEN] = 22
        self.ids[topic.OTHER] = 23

    def test_seed_verifies_owner_private_and_unrelated_controls(self):
        projects = {}

        def create(payload):
            name = payload["path"]
            projects[name] = payload
            return dict(payload, id=self.ids[name], path_with_namespace=topic.OWNER + "/" + name)

        self.assertEqual(topic.seed(create), self.ids)
        self.assertEqual(projects[topic.HIDDEN]["visibility"], "private")
        self.assertEqual(projects[topic.HIDDEN]["topics"], [topic.TOPIC])
        self.assertNotEqual(projects[topic.OTHER]["topics"], [topic.TOPIC])
        for fault in (
            dict(id=True),
            dict(id=1),
            dict(visibility="public"),
            dict(path_with_namespace="other"),
        ):
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                topic.seed(lambda payload: create(payload) | fault)

    def test_pagination_and_short_filter_are_distinct(self):
        self.assertEqual(len(topic.names("first")), 20)
        self.assertEqual(topic.names("next"), ["topic-01"])
        self.assertEqual(topic.names("first") + topic.names("next"), list(reversed(topic.PUBLIC)))
        self.assertEqual(topic.names("short"), [])
        self.assertEqual(topic.names("short", api=True), topic.names("first"))
        self.assertEqual(topic.names("empty"), [])
        self.assertEqual(topic.names("filtered"), ["topic-21"])
        self.assertEqual(
            topic.path("next"), "/explore/projects/topics/guide%252Frust%252Bweb?name=&page=2"
        )

    def test_anonymous_api_checks_identity_order_topic_and_visibility(self):
        def project(name):
            return dict(
                id=self.ids[name],
                name=name,
                path_with_namespace=topic.OWNER + "/" + name,
                visibility="public",
                topics=[topic.TOPIC],
            )

        rows = [project(name) for name in topic.names("first")]
        self.assertTrue(topic.readback(rows, self.ids, "first"))
        for bad in [
            rows[::-1],
            rows[:-1],
            rows + [project(topic.HIDDEN)],
            rows + [project(topic.OTHER)],
        ]:
            self.assertFalse(topic.readback(bad, self.ids, "first"))
        for change in (
            dict(id=True),
            dict(visibility="private"),
            dict(topics=[]),
            dict(path_with_namespace="other"),
        ):
            row = project("topic-01") | change
            self.assertFalse(topic.readback([row], self.ids, "next"))

    def test_changed_response_preserves_label_and_breaks_destination(self):
        original = b'<a href="/topicowner/topic-21">topic-21</a>'
        changed = topic.change_links(original)
        self.assertEqual(changed, b'<a href="/topicowner/topic-20">topic-21</a>')
        with self.assertRaises(ValueError):
            topic.change_links(changed)

    def evidence(self):
        normal, controls = [], []
        for client in ui.CLIENTS:
            row = dict(
                viewport=client["viewport"],
                locale=client["locale"],
                role="anonymous",
                id=topic.STATE,
            )
            valid = dict.fromkeys(topic.CHECKS, True)
            valid.update(
                status=200,
                api_status=200,
                actor_status=401,
                private_status=404,
                failed=0,
                errors=0,
                blocked=0,
                visible_loaders=0,
                width=client["width"],
                height=client["height"],
                scroll_width=client["width"],
                page_id="explore:projects:topic",
            )

            def picture(case, step):
                image = f"{row['viewport']}-{row['locale']}-topic-{case}-{step}.webp"
                return dict(valid, image=image, rgb_sha256="b" * 64)

            for case in topic.CASES:
                normal.append(
                    dict(
                        row,
                        variant=case,
                        opened=picture(case, "opened"),
                        refreshed=picture(case, "refreshed"),
                    )
                )
            controls.append(
                dict(
                    row,
                    variant="filtered",
                    changed=dict(picture("filtered", "changed"), destinations=False),
                )
            )
        return dict(observations=normal, controls=controls)

    def test_schedule_binds_locked_state_and_control_without_a_page_script(self):
        data = self.evidence()
        self.assertFalse(topic.evaluate(data, ui.CLIENTS, "a" * 64))
        self.assertEqual((len(data["observations"]), len(data["controls"])), (20, 4))
        for row in data["observations"]:
            self.assertEqual(
                (row["kind"], row["leg"], row["id"], row["plan_sha256"]),
                ("web_state", "A", "explore/project topic", "a" * 64),
            )
            self.assertIsNone(row["page_entry"])
            self.assertEqual(row["issues"], [])
        for row in data["controls"]:
            self.assertEqual(row["issues"], ["changed:destinations"])

    def test_rejects_missing_duplicate_or_unbound_client(self):
        for key in ("observations", "controls"):
            for fault in ("missing", "duplicate", "role", "id", "locale"):
                data = self.evidence()
                if fault == "missing":
                    data[key].pop()
                elif fault == "duplicate":
                    data[key].append(deepcopy(data[key][0]))
                else:
                    data[key][0][fault] = "unknown"
                with self.subTest(key=key, fault=fault), self.assertRaises(ValueError):
                    topic.evaluate(data, ui.CLIENTS, "a" * 64)

    def test_refresh_and_control_failures_are_reported(self):
        for key, step, field, value in (
            ("observations", "refreshed", "readback", False),
            ("observations", "opened", "localized", False),
            ("observations", "refreshed", "page_id", None),
            ("observations", "opened", "failed", 1),
            ("observations", "refreshed", "private_status", 200),
            ("controls", "changed", "destinations", True),
            ("controls", "changed", "api_status", 500),
        ):
            data = self.evidence()
            data[key][0][step][field] = value
            with self.subTest(field=field):
                self.assertTrue(topic.evaluate(data, ui.CLIENTS, "a" * 64))

    def test_rejects_reused_or_missing_image_evidence(self):
        for key in ("image", "rgb_sha256"):
            data = self.evidence()
            refreshed = data["observations"][0]["refreshed"]
            refreshed[key] = data["observations"][0]["opened"]["image"]
            with self.subTest(key=key), self.assertRaises(ValueError):
                topic.evaluate(data, ui.CLIENTS, "a" * 64)

    def test_russian_prompt_is_compared_only_for_short_filter(self):
        labels = topic.LABELS["ru-RU"]
        self.assertEqual(topic.copy_differences("short", labels, labels), [])
        changed = (labels[0], labels[1], "Different")
        self.assertEqual(topic.copy_differences("short", labels, changed), ["prompt"])
        self.assertEqual(topic.copy_differences("empty", labels, changed), [])


if __name__ == "__main__":
    unittest.main()
