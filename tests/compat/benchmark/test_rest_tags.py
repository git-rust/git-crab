"""T02 tag page contracts, including the CE 19.6.2 cursor and offset distinction."""

from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

import ledger
import rest_local
import rest_tags as tags

OID = "a" * 40
BASE = "http://127.0.0.1:12345"
URL = BASE + "/api/v4/projects/42/repository/tags"
MEDIA = {"content-type": "application/json"}


def reply(names, **headers):
    return dict(status=200, headers=MEDIA | headers, body=[
        dict(name=name, target=OID, commit={"id": OID}) for name in names])


def link(rel, **params):
    q = dict(id="42", sort="asc", order_by="name", per_page="2", page="1")
    return f'<{URL}?{urlencode(q | params)}>; rel="{rel}"'


def cursor():
    return reply(["alpha", "rel-1"], link=link("next", pagination="keyset", page_token="rel-1"))


def check(key, response):
    case = next(c for c in tags.requests(42) if c["step"] == key)
    return tags.inspect(response, case, BASE, OID)["differences"]


class TagPages(unittest.TestCase):
    def test_schedule(self):
        cases = list(tags.requests(42))
        self.assertEqual(len(cases), len({c["step"] for c in cases}))
        self.assertEqual(len(cases), len({(c["role"], c["target"]) for c in cases}))
        self.assertIn("search=%5Erel-", next(c["target"] for c in cases if c["step"] == "filtered"))
        self.assertEqual("6513d04332e8db051d4924bf83b81513163f03f1a071e6a3b31de136880ae625",
                         rest_local.request_plan_sha256())
        self.assertNotEqual(tags.digest(), rest_local.request_plan_sha256())

    def test_bounded_overflow_has_no_previous_page(self):
        headers = {"x-page": "4", "x-per-page": "2", "x-total": "5", "x-total-pages": "3",
                   "x-next-page": "", "x-prev-page": "", "link": link("first") + ", " + link("last", page="3")}
        self.assertEqual(check("exhausted", reply([], **headers)), [])
        headers["x-prev-page"] = "3"
        self.assertIn("x-prev-page", check("exhausted", reply([], **headers)))

    def test_preserve_filter_and_total(self):
        links = [link(rel, page=page, search="^rel-") for rel, page in (("prev", "1"), ("first", "1"), ("last", "2"))]
        headers = {"x-page": "2", "x-per-page": "2", "x-total": "3", "x-total-pages": "2",
                   "x-prev-page": "1", "x-next-page": "", "link": ", ".join(links)}
        self.assertEqual(check("filtered-last", reply(["rel-3"], **headers)), [])
        del headers["x-total"]
        headers["link"] = headers["link"].replace("&search=%5Erel-", "", 1)
        self.assertCountEqual(check("filtered-last", reply(["rel-3"], **headers)), ["link", "x-total"])

    def test_cursor_link_is_strict(self):
        self.assertEqual(check("cursor", cursor()), [])
        real = cursor()["headers"]["link"]
        for invalid in (real.replace(BASE, BASE + "1"), real + ", " + real, real.replace("rel-1", "alpha"),
                        real.replace("id=42", "id=42&id=42"), [real]):
            response = cursor()
            response["headers"]["link"] = invalid
            self.assertEqual(check("cursor", response), ["link"])

    def test_keyset_has_no_offset_headers_or_terminal_link(self):
        self.assertEqual(check("cursor-last", reply(["zulu"])), [])
        response = reply(["zulu"], link=link("next", pagination="keyset", page_token="zulu"))
        response["headers"]["x-page"] = "1"
        self.assertCountEqual(check("cursor-last", response), ["x-page", "link"])

    def test_order_and_identity(self):
        response = cursor()
        response["body"].reverse()
        self.assertIn("names", check("cursor", response))
        response["body"][0] = response["body"][1]
        self.assertIn("names", check("cursor", response))
        for changed in (dict(target="b" * 40), dict(commit={"id": "c" * 40}), dict(commit=None)):
            response = cursor()
            response["body"][0].update(changed)
            self.assertIn("identity", check("cursor", response))

    def test_nonmembers_and_invalid_payloads(self):
        for role in ("outsider", "anonymous"):
            denied = dict(status=404, headers=MEDIA, body={"message": "404 Project Not Found"})
            self.assertEqual(check(role, denied), [])
            self.assertTrue(check(role, cursor()))
            self.assertTrue(check(role, dict(denied, body=[])))
        for body in (None, {}, [None], [1]):
            self.assertTrue(check("cursor", dict(cursor(), body=body)))

    def test_no_follow_and_no_response_data_in_report(self):
        data = cursor()
        data["headers"]["link"] = '<https://example.invalid/hidden>; rel="next"'
        data["headers"]["location"] = "hidden"
        data["body"][0]["name"] = "hidden"
        with patch.object(tags.client, "exchange", return_value=data) as exchange:
            rows, raw = tags.read(SimpleNamespace(base=BASE), dict(reporter="a", outsider="b", anonymous=""), OID, 42)
        self.assertEqual([a.args[2] for a in exchange.call_args_list], [c["target"] for c in tags.requests(42)])
        self.assertEqual(len(raw), len(rows))
        self.assertNotIn(b"hidden", ledger.encode(rows))
        self.assertTrue(all("location" in r["differences"] for r in rows))

    def test_git_readback_rejects_lost_extra_duplicate_and_wrong_refs(self):
        lines = [OID + "\trefs/tags/" + name for name in tags.TAGS]
        tags.check_refs("\n".join(reversed(lines)), OID)
        for bad in (lines[1:], lines + [lines[0]], lines + ["extra"], [lines[0].replace(OID, "b" * 40), *lines[1:]]):
            with self.assertRaises(ValueError):
                tags.check_refs("\n".join(bad), OID)


if __name__ == "__main__":
    unittest.main()
