"""T01 offline protocol controls for the pinned repository file example."""
import unittest

import ledger
import rspec_file_bridge as bridge
import rspec_repository_local as repo


NAME = "api-basics-0123456789abcdef"
ROOT = "/api/v4/projects"
PROJECT = ROOT + "/swap-lab%2F" + NAME
FILE = PROJECT + "/repository/files/f%C3%B8o%2Fb%C3%A3%C2%AE%2Ff%C3%B8o%2Fb%C3%A3%C2%AE"
REMOVE = "?branch=main&commit_message=Remove+README.md"
CREATE = dict(path=NAME, name=NAME)
WRITE = dict(branch="main", commit_message="Add README.md", content="Hello world")


def requests():
    operations = [
        ("POST", ROOT, CREATE), ("POST", FILE, WRITE), ("GET", FILE + "?ref=main", None),
        ("DELETE", FILE + REMOVE, None), ("GET", PROJECT + "/repository/tree", None), ("DELETE", PROJECT, None),
    ]
    return [dict(id=repo.FILE_ID, method=verb, url=url + ("&" if "?" in url else "?") + "private_token=",
                 payload=payload) for verb, url, payload in operations]


def response(status, body):
    return status, {"content-type": "application/json; charset=utf-8"}, ledger.encode(body)


def results():
    return [
        response(201, dict(CREATE, path_with_namespace="swap-lab/"+NAME, id=42, private="omit")),
        response(201, dict(branch="main", file_path=repo.FILE_PATH, private="omit")),
        response(200, dict(repo.FILE_RESPONSE, private="omit")),
        (204, {}, b""), response(200, []), response(202, {"message": "202 Accepted"}),
    ]


def summary(state):
    return dict(examples=[dict(id=repo.FILE_ID, line=16, result=state)])


class FileBridge(unittest.TestCase):
    def play(self, frames=None, responses=None, change=False):
        self.calls, self.sent = [], []
        self.report = dict(requests=[], change=change)
        rx = iter(requests() if frames is None else frames)
        tx = iter(results() if responses is None else responses)

        def exchange(method, path, payload):
            self.calls.append((method, path, payload))
            return next(tx)

        bridge.dialogue(lambda: next(rx), self.sent.append, exchange, self.report)

    def test_exact_six_exchanges_and_filtered_projection(self):
        self.play()
        self.assertEqual(self.calls, [
            ("POST", ROOT, CREATE), ("POST", FILE, WRITE), ("GET", FILE + "?ref=main", None),
            ("DELETE", FILE + REMOVE, None), ("GET", PROJECT + "/repository/tree", None), ("DELETE", PROJECT, None),
        ])
        self.assertNotIn("omit", str(self.sent))
        self.assertNotIn(NAME, str(self.report))
        self.assertEqual(self.sent[2]["body"], repo.FILE_RESPONSE)
        self.assertEqual(bridge.check(summary("passed"), 0, self.report), "local_match")

    def test_branch_projection_and_fixture_fallback(self):
        for branch in ("main", "", None):
            rows = results()
            rows[0] = response(201, dict(ledger.decode(rows[0][2]), default_branch=branch))
            self.play(responses=rows)
            self.assertEqual(self.sent[0]["body"], dict(CREATE, default_branch=branch))
            self.assertEqual(bridge.check(summary("passed"), 0, self.report), "local_match")

    def test_changed_control_must_reach_matching_file_read(self):
        rows = results()
        rows[0] = response(409, {})
        self.play(responses=rows, change=True)
        self.assertEqual(len(self.calls), 1)
        with self.assertRaises(ValueError):
            bridge.check(summary("failed"), 1, self.report)

    def test_changed_read_is_a_real_assertion_failure(self):
        self.play(change=True)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.sent[2]["status"], 200)
        self.assertNotEqual(self.sent[2]["body"]["content"], repo.FILE_RESPONSE["content"])
        self.assertEqual(bridge.check(summary("failed"), 1, self.report), "difference")
        with self.assertRaises(ValueError):
            bridge.check(summary("passed"), 0, self.report)

    def test_broken_baseline_cannot_satisfy_change(self):
        for status, value in ((200, "different"), (404, repo.FILE_RESPONSE["content"])):
            rows = results()
            rows[2] = response(status, dict(repo.FILE_RESPONSE, content=value))
            with self.assertRaises(ValueError):
                self.play(responses=rows, change=True)
            self.assertEqual(len(self.calls), 3)

    def test_identity_and_extra_fields_rejected_before_create(self):
        for update in (dict(payload=None), dict(id=repo.BRANCH_ID), dict(extra=True), dict(method="DELETE"),
                       dict(payload=dict(CREATE, name="foreign")), dict(payload=dict(CREATE, public=True)),
                       dict(payload=dict(name="x", path="x")), dict(url=ROOT+"?private_token=nonempty")):
            frames = requests()
            frames[0].update(update)
            with self.assertRaises(ValueError):
                self.play(frames)
            self.assertFalse(self.calls)

    def test_cross_project_or_changed_request_stops_before_dispatch(self):
        for position, update in (
            (1, dict(payload=dict(WRITE, branch="other"))),
            (1, dict(url=FILE.replace("swap-lab", "another")+"?private_token=")),
            (2, dict(url=FILE+"?ref=main&ref=main&private_token=")),
            (3, dict(url=FILE+"?branch=main&private_token=")),
            (4, dict(method="DELETE")), (5, dict(payload={})),
            (5, dict(url="https://example.invalid"+PROJECT+"?private_token=")),
        ):
            frames = requests()
            frames[position].update(update)
            with self.assertRaises(ValueError):
                self.play(frames)
            self.assertEqual(len(self.calls), position)

    def test_wrong_project_metadata_blocks_writes(self):
        for patch in (dict(id=True), dict(id=-1), dict(path_with_namespace="other/"+NAME), dict(default_branch="dev")):
            rows = results()
            rows[0] = response(201, dict(ledger.decode(rows[0][2]), **patch))
            with self.assertRaises(ValueError):
                self.play(responses=rows)
            self.assertEqual(len(self.calls), 1)

    def test_mismatch_stops_at_affected_step(self):
        for i, row in enumerate((response(403, {}), response(201, dict(branch="changed")),
                                 response(200, dict(repo.FILE_RESPONSE, ref="other")), (403, {}, b""),
                                 response(200, ["extra"]), response(202, {"message": "unexpected"}))):
            rows = results()
            rows[i] = row
            self.play(responses=rows)
            self.assertEqual(len(self.calls), i+1)
            self.assertEqual(bridge.check(summary("failed"), 1, self.report), "difference")
            with self.assertRaises(ValueError):
                bridge.check(summary("passed"), 0, self.report)

    def test_no_implicit_empty_tree(self):
        for body in (None, {}, False, "not a list"):
            rows = results()
            rows[4] = response(200, body)
            self.play(responses=rows)
            self.assertEqual(len(self.calls), 5)
            self.assertNotEqual(self.sent[-1]["body"], [])

    def test_invalid_wire_shape_blocks_the_runner(self):
        for i, row in ((2, (200, {}, b"{}")), (2, (200, {"content-type": "application/json"}, b"")),
                       (3, (204, {}, b"unexpected")), (3, (True, {}, b""))):
            rows = results()
            rows[i] = row
            with self.assertRaises(ValueError):
                self.play(responses=rows)

    def test_filter_id_line_result_and_exit_are_mandatory(self):
        self.play()
        for key, value in (("id", repo.BRANCH_ID), ("line", 17), ("result", "error"), ("result", "pending")):
            data = summary("passed")
            data["examples"][0][key] = value
            with self.assertRaises(ValueError):
                bridge.check(data, 0, self.report)
        for data, code in (({"examples": []}, 0), ({"examples": summary("passed")["examples"]*2}, 0),
                           (summary("passed"), 1), (summary("failed"), 1)):
            with self.assertRaises(ValueError):
                bridge.check(data, code, self.report)


if __name__ == "__main__":
    unittest.main()
