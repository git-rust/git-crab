"""Private upload transport, handoffs, denial and replay controls."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import ledger
import rest_tag_bindings as bindings
import rest_uploads as uploads


class Uploads(unittest.TestCase):
    def setUp(self):
        self.filename = "keep.bin"
        self.secret = "a"*32
        self.url = f"/uploads/{self.secret}/{self.filename}"
        self.item = dict(id=21, url=self.url, full_path="/-/project/9"+self.url, alt=self.filename,
                         markdown=f"[{self.filename}]({self.url})")
        self.files = {self.filename: (21, self.secret)}

    def test_multipart_and_binary(self):
        media, raw = uploads.multipart(self.filename)
        boundary = media.split("boundary=")[1].encode()
        content = uploads.CONTENT[self.filename]
        self.assertGreater(len(content), 512*1024)
        self.assertEqual(raw.count(boundary), 2)
        self.assertIn(b'name="file"; filename="keep.bin"', raw)
        self.assertIn(b"\r\n\r\n"+content+b"\r\n--", raw)

    def test_id_and_location_are_independent_of_caption(self):
        self.assertEqual(uploads.handle(self.item, self.filename), (21, self.secret))
        for change in (dict(id=True), dict(url=self.url+"?"), dict(url="//outside"),
                       dict(url=self.url.replace(self.secret, "g"*32)), dict(url=self.url.replace("keep", "gone"))):
            with self.subTest(change=change), self.assertRaises(ValueError):
                uploads.handle(self.item | change, self.filename)

    def test_each_byte_matters(self):
        request = next(req for req in uploads.requests(False) if req["expected"] == 200 and req["id"] == uploads.BY_ID)
        raw = uploads.CONTENT[request["file"]]
        for value in (raw[:-1], raw[:-1]+bytes([raw[-1]^1]), raw+b"\0"):
            self.assertFalse(uploads.body_ok(request, value, {}, 1, 2))
        self.assertTrue(uploads.body_ok(request, raw, {}, 1, 2))

    def test_list_scope_owner_size_and_filename(self):
        request = next(req for req in uploads.requests(True) if req["id"] == uploads.LIST and req["expected"] == 200)
        item = dict(filename=self.filename, size=len(uploads.CONTENT[self.filename]), id=21,
                    created_at="2026-12-28T12:00:00Z", uploaded_by=dict(id=33, username="reporter"))
        def matches(items):
            return uploads.body_ok(request, ledger.encode(items), self.files, 9, 33)
        self.assertTrue(matches([item]))
        for change in (dict(size=100), dict(filename="other.bin"), dict(uploaded_by=dict(id=33, username="other")),
                       dict(id=22), dict(created_at=None)):
            self.assertFalse(matches([item | change]))
        self.assertFalse(matches([item, item]))

    def test_transport_refuses_unowned_origin(self):
        origin = SimpleNamespace(lease=SimpleNamespace(base="http://127.0.0.1:10011"), verify=lambda: None)
        with patch("http.client.HTTPConnection") as connect, self.assertRaises(ValueError):
            uploads.exchange(origin, "", "GET", "/api/v4/projects/9/uploads", None)
        connect.assert_not_called()

    def test_early_rejection_reads_the_actual_reply_without_retransmission(self):
        with patch.object(uploads.rest_client, "endpoint", return_value=10011), patch("http.client.HTTPConnection") as conn:
            peer = conn.return_value
            peer.request.side_effect = BrokenPipeError
            reply = peer.getresponse.return_value
            reply.status, reply.length = 404, 0
            reply.read.return_value = b'{"message":"missing"}'
            reply.getheader.return_value = "application/json"
            result = uploads.exchange(None, "", "POST", "/api/v4/groups/9/uploads", self.filename)
            self.assertEqual(result, (404, "application/json", reply.read.return_value))
            peer.request.assert_called_once()
            peer.getresponse.assert_called_once()
            peer.close.assert_called_once()

    def test_partial_write_cannot_become_a_success_or_truncated_denial(self):
        with patch.object(uploads.rest_client, "endpoint", return_value=10011), patch("http.client.HTTPConnection") as conn:
            peer = conn.return_value
            peer.request.side_effect = BrokenPipeError
            reply = peer.getresponse.return_value
            for reply.status, reply.length in ((201, 0), (404, 1)):
                with self.assertRaises(ValueError):
                    uploads.exchange(None, "", "POST", "/api/v4/groups/9/uploads", self.filename)
            peer.getresponse.side_effect = ConnectionResetError
            with self.assertRaises(ConnectionResetError):
                uploads.exchange(None, "", "POST", "/api/v4/groups/9/uploads", self.filename)
            with self.assertRaises(BrokenPipeError):
                uploads.exchange(None, "", "GET", "/api/v4/groups/9/uploads", self.filename)

    def test_plan_coverage(self):
        first, second = list(uploads.requests(False)), list(uploads.requests(True))
        self.assertEqual({r["id"] for r in first}, set(uploads.ROUTES))
        self.assertEqual(first[-len(second):], second)
        self.assertEqual({r["id"] for r in second}, {uploads.BY_ID, uploads.BY_NAME, uploads.LIST})
        self.assertTrue(all(r["role"] in ("maintainer", "reporter", "outsider", "anonymous") for r in first))
        self.assertEqual(uploads.digest(), bindings.UPLOADS)

    def capture(self):
        data = dict(format_version=1, ce_sha=ledger.CE, driver_dirty=False, driver_sha="2"*40,
                    source_sha_declared="3"*40, binary_sha256="4"*64, postgres="17.12", commit="5"*40,
                    stage="finished", outcome="local_match", paired=False, blocked_legs=list(ledger.LEGS),
                    behavioral_passes=0, unchanged=True, request_plan_sha256=uploads.digest(),
                    routes=list(uploads.ROUTES), mode=uploads.MODE)
        for phase in ("initial", "reloaded"):
            data[phase] = [uploads.project(req, req["expected"], True, True)
                           for req in uploads.requests(phase == "reloaded")]
        return data

    def replay(self, data):
        return bindings.replay(data, "3"*40, "4"*64, "2"*40, markdown_uploads=True)

    def group_capture(self):
        data = self.capture()
        data.update(mode=uploads.GROUP_MODE, routes=list(uploads.GROUP_ROUTES),
                    request_plan_sha256=uploads.digest(group=True))
        for phase in ("initial", "reloaded"):
            data[phase] = [uploads.project(req, req["expected"], True, True)
                           for req in uploads.requests(phase == "reloaded", group=True)]
        return data

    def replay_group(self, data):
        return bindings.replay(data, "3"*40, "4"*64, "2"*40, group_uploads=True)

    def test_distinct_group_routes_and_selectors(self):
        cases, links = self.replay_group(self.group_capture())
        self.assertEqual((len(cases), len(links)), (19, 56))
        self.assertEqual({item["route"] for item in links}, set(uploads.GROUP_ROUTES))
        self.assertTrue(all(item["case_id"].startswith("t02.markdown.group.") for item in cases))
        self.assertEqual({item["config"] for item in cases}, {uploads.GROUP_FIXTURE})
        self.assertEqual(bindings.GROUP_UPLOADS, uploads.digest(group=True))
        self.assertNotEqual(uploads.digest(), uploads.digest(group=True))
        self.assertEqual(len(list(ledger.plan_steps(cases))), 56*len(ledger.LEGS))

    def test_reject_mixed_project_and_group_plans(self):
        with self.assertRaises(ValueError):
            self.replay(self.group_capture())
        with self.assertRaises(ValueError):
            self.replay_group(self.capture())
        for key in ("routes", "initial", "mode", "request_plan_sha256", "reloaded"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.replay_group(self.group_capture() | {key: self.capture()[key]})

    def test_group_path_cannot_name_a_project_or_sibling(self):
        request = next(r for r in uploads.requests(False, group=True) if r["expected"] == 201)
        for prefix in ("/-/project/9", "/-/group/10", "/-/group/9"):
            data = ledger.encode(self.item | dict(full_path=prefix+self.url))
            self.assertEqual(uploads.body_ok(request, data, self.files, 9, 33), prefix == "/-/group/9")

    def test_both_sibling_downloads_and_deletes_are_denied(self):
        for restart in (True, False):
            steps = list(uploads.requests(restart, group=True))
            denied = [r for r in steps if r["step"] == "sibling" and r["expected"] == 404]
            self.assertEqual(len(denied), 2 if restart else 4)
            self.assertEqual(len({r["id"] for r in denied}), len(denied))
            self.assertTrue(all(r["file"] == uploads.KEEP and r["role"] == uploads.ADMIN for r in denied))
            empty = next(r for r in steps if r["step"] == "sibling" and r["expected"] == 200)
            self.assertTrue(uploads.body_ok(empty, b"[]", self.files, 10, 33))
            self.assertFalse(uploads.body_ok(empty, b"[{}]", self.files, 10, 33))

    def test_one_sibling_read_succeeds_unexpectedly(self):
        data = self.group_capture()
        row = next(r for r in data["reloaded"] if r["step"] == "sibling" and r["status"] == 404)
        row.update(status=200, differences=["status"])
        with self.assertRaises(ValueError):
            self.replay_group(data)
        data.update(unchanged=False, outcome="difference")
        _, links = self.replay_group(data)
        self.assertEqual([x["differences"] for x in links if x["differences"]], [["status"]])

    def test_group_proposals_require_their_own_fixture(self):
        cases, _ = self.replay_group(self.group_capture())
        for route, alias in uploads.GROUP_ROUTES.items():
            row = dict(id=route, kind="rest", domain="W06", suite="T02", route_catalog=bindings.rest.CAPTURE,
                       disposition="required", exclusion=None, required_legs=list(ledger.LEGS), fixture=None,
                       scenario_ids=[], clients=[], data_states=[], roles=[])
            group = [c for c in cases if c["case_id"].startswith("t02.markdown."+alias+".")]
            self.assertEqual(bindings.bind(row.copy(), group, route)["roles"], sorted(c["role"] for c in group))
            with self.assertRaises(ValueError):
                bindings.bind(row.copy(), [dict(c, config=uploads.FIXTURE) for c in group], route)

    def test_binding_keeps_roles_and_writes(self):
        data = self.capture()
        cases, links = self.replay(data)
        self.assertEqual(len(links), sum(len(data[p]) for p in ("initial", "reloaded")))
        self.assertEqual({s["kind"] for c in cases for s in c["steps"]}, {"write", "read", "readback"})
        self.assertEqual({c["domain"] for c in cases}, {"W06"})
        self.assertEqual(len(list(ledger.plan_steps(cases))), len(links)*len(ledger.LEGS))

    def test_missing_or_changed_attempt(self):
        for change in ("dropped", "role", "status", "verdict", "secret", "swapped", "restart"):
            data = self.capture()
            item = data["initial"][0]
            if change == "dropped":
                data["reloaded"].pop()
            elif change == "role":
                item["role"] = "owner"
            elif change == "status":
                item["status"] = 204
            elif change == "verdict":
                item["body_ok"] = False
            elif change == "secret":
                item["url"] = self.url
            elif change == "swapped":
                data["initial"].reverse()
            else:
                row = data["reloaded"][-1]
                row.update(body_ok=False, differences=["body"])
                data.update(outcome="difference")
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.replay(data)

    def test_failure_stays_visible(self):
        data = self.capture()
        row = data["initial"][0]
        row.update(body_ok=False, differences=["body"])
        data.update(outcome="difference")
        cases, links = self.replay(data)
        self.assertEqual(links[0]["differences"], ["body"])
        self.assertEqual(links[0]["route"], row["id"])
        self.assertNotIn(self.secret, str(links))

    def test_route_by_role_exactly_once(self):
        cases, _ = self.replay(self.capture())
        for route, alias in uploads.ROUTES.items():
            row = dict(id=route, kind="rest", domain="W06", suite="T02", route_catalog=bindings.rest.CAPTURE,
                       disposition="required", exclusion=None, required_legs=list(ledger.LEGS), fixture=None,
                       scenario_ids=[], clients=[], data_states=[], roles=[])
            group = [c for c in cases if c["case_id"].startswith("t02.markdown."+alias+".")]
            proposal = bindings.bind(row.copy(), group, route)
            self.assertEqual(proposal["roles"], sorted(c["role"] for c in group))
            for changed in (group[1:], group + group[:1], [dict(c, role="owner") for c in group]):
                with self.subTest(route=route), self.assertRaises(ValueError):
                    bindings.bind(row.copy(), changed, route)
            with self.assertRaises(ValueError):
                bindings.bind(dict(row, fixture="previous"), group, route)

    def test_mutating_one_role_does_not_change_the_other_observations(self):
        data = self.capture()
        _, control = self.replay(data)
        for row in data["reloaded"]:
            if row["role"] == "reporter" and row["id"] == uploads.BY_NAME:
                row.update(body_ok=False, differences=["body"])
        data.update(outcome="difference", unchanged=False)
        _, links = self.replay(data)
        changes = [r for c, r in zip(control, links, strict=True) if r != c]
        self.assertEqual([r["case_id"] for r in changes], ["t02.markdown.download.name.reporter"])
        self.assertEqual(changes[0]["phase"], "reloaded")
