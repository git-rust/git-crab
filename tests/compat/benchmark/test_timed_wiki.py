"""Offline wiki timing controls over the real bounded client and a synthetic HTTP connection."""

from copy import deepcopy
from email.message import Message
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import ledger
import rest_client
import timed_wiki
import workload_profiles


PORT = 18233
PROJECT = "/api/v4/projects/1"
NAME = "search-0123456789"
SEARCH = PROJECT + "/search?scope=wiki_blobs&search=fOcUs"
PAGES = (
    ("Focus Doc", "Focus-Doc", "plain content\n"),
    ("Guide/Notes", "Guide/Notes", "one\ntwo\nthree\nFOCUS\nfive\nsix\nseven\n"),
    ("Distant", "Distant", "focus one\n" + "row\n"*15 + "focus two\n"),
)


def matches():
    return [
        dict(basename=name, path=name+".md", filename=name+".md", data=excerpt, startline=line, ref="main",
             project_id=1, group_id=None, id=oid)
        for name, line, excerpt, oid in (
            ("Focus-Doc", 1, "plain content\n", "e75c2c624d2365382e19ec2e2ed1f732bb0864ad"),
            ("Distant", 1, "focus one\nrow\nrow\n", None),
            ("Distant", 15, "row\nrow\nfocus two\n", None),
            ("Guide/Notes", 2, "two\nthree\nFOCUS\nfive\nsix\n", None),
        )
    ]


def reply(data, status=200, media="application/json; charset=utf-8"):
    headers = Message()
    headers.add_header("Content-Type", media)
    body = data if isinstance(data, bytes) else ledger.encode(data)
    return SimpleNamespace(status=status, headers=headers, read=Mock(return_value=body), getheader=headers.get)


def setup_replies():
    project = dict(id=1, name=NAME, path=NAME, path_with_namespace="swapowner/"+NAME, visibility="public",
                   default_branch="main", jobs_enabled=False, builds_access_level="disabled",
                   wiki_enabled=True, wiki_access_level="enabled", empty_repo=False)
    pages = [dict(title=name.split("/")[-1], slug=slug, content=text, format="markdown", wiki_page_meta_id=i,
                  front_matter={}, encoding="UTF-8") for i, (name, slug, text) in enumerate(PAGES, 1)]
    return dict(
        actor=reply(dict(username="swapowner", id=9, is_admin=False)),
        created=reply(project, 201), project=reply(project), empty=reply([]),
        first=reply(pages[0], 201), nested=reply(pages[1], 201), distant=reply(pages[2], 201),
        search=reply(matches()), alias=reply(matches()), second=reply(matches()[2:]), absent=reply([]),
        anonymous=reply({"message": "Credentials required"}, 401),
        disabled=reply(dict(project, wiki_enabled=False, wiki_access_level="disabled")),
        hidden=reply([]), enabled=reply(project), pages=reply(pages[::-1]), restored=reply(matches()),
    )


class WikiDriver(unittest.TestCase):
    def setUp(self):
        self.proc = Mock()
        self.proc.poll.return_value = None
        self.enterContext(patch.object(timed_wiki, "uuid4", return_value=SimpleNamespace(hex="0123456789abcdef")))
        self.connect = self.enterContext(patch.object(rest_client.http.client, "HTTPConnection"))
        self.conn = self.connect.return_value

    def prepare(self, **changes):
        rows = setup_replies()
        rows.update(changes)
        self.conn.getresponse.side_effect = rows.values()
        return timed_wiki.setup(self.proc, PORT, "synthetic-owner")

    def test_isolated_public_fixture_disables_ci_and_checks_access_before_timing(self):
        self.prepare()
        requests = [item.args for item in self.conn.request.call_args_list]
        self.assertEqual([(method, path) for method, path, *_ in requests], [
            ("GET", "/api/v4/user"), ("POST", "/api/v4/projects"), ("GET", PROJECT),
            ("GET", PROJECT+"/wikis"), *[("POST", PROJECT+"/wikis")]*3,
            ("GET", SEARCH), ("GET", SEARCH.replace("/search?", "/-/search?")),
            ("GET", SEARCH+"&page=2&per_page=2"), ("GET", SEARCH+"&ref=absent"),
            ("GET", SEARCH), ("PUT", PROJECT), ("GET", SEARCH), ("PUT", PROJECT),
            ("GET", PROJECT+"/wikis?with_content=true"), ("GET", SEARCH),
        ])
        self.assertEqual(ledger.decode(requests[1][2]),
                         dict(name=NAME, path=NAME, initialize_with_readme=True, visibility="public",
                              default_branch="main", builds_access_level="disabled", auto_devops_enabled=False))
        self.assertEqual([ledger.decode(req[2]) for req in requests[4:7]],
                         [dict(title=name, content=text) for name, _, text in PAGES])
        self.assertEqual([ledger.decode(req[2]) for req in requests if req[0] == "PUT"],
                         [dict(wiki_access_level="disabled"), dict(wiki_access_level="enabled")])
        self.assertEqual([i for i, req in enumerate(requests) if "PRIVATE-TOKEN" not in req[3]], [11])
        self.assertEqual(self.conn.close.call_count, len(requests))
        for call in self.connect.call_args_list:
            self.assertEqual(call.args, ("127.0.0.1", PORT))

    def test_profile_warmups_and_samples_use_one_fresh_get_each(self):
        read = self.prepare()
        self.connect.reset_mock()
        profile = workload_profiles.load("wiki-search-v1")
        self.assertEqual(profile["request"].format(project=1), "GET "+SEARCH)
        self.assertEqual((profile["clients"], profile["warmup"], profile["timed"]), (1, 8, 80))
        hits = matches()
        self.assertEqual([row["startline"] for row in hits], profile["fixture"]["startlines"])
        digest = ledger.digest(ledger.encode([dict(row, project_id="{project}") for row in hits]))
        self.assertEqual(timed_wiki.expected(), digest)
        count = profile["warmup"] + profile["timed"]
        self.conn.getresponse.side_effect = [reply(hits) for _ in range(count)]
        for _ in range(count):
            self.assertEqual(read(), dict(status=200, json=True, projection=digest))
        self.assertEqual(self.connect.call_count, count)
        self.assertEqual(self.conn.close.call_count, count)
        self.assertEqual(self.conn.request.call_count, count)
        for call in self.conn.request.call_args_list:
            self.assertEqual(call.args, ("GET", SEARCH, None, {"PRIVATE-TOKEN": "synthetic-owner",
                                                                "Accept": "application/json"}))

    def test_every_field_is_bound_before_project_normalization(self):
        read = self.prepare()
        for index, row in enumerate(matches()):
            for key in row:
                with self.subTest(index=index, key=key):
                    changed = matches()
                    del changed[index][key]
                    self.conn.getresponse.side_effect = [reply(changed)]
                    self.assertEqual(read(), dict(status=200, json=True, projection=None))
        for change in (dict(project_id=True), dict(project_id=2), dict(startline=1.0), dict(startline=True),
                       dict(group_id=1), dict(ref="HEAD"), dict(data="unexpected"), dict(path="other.md"),
                       dict(filename="elsewhere.md"), dict(id=None), dict(canary="hidden")):
            hits = matches()
            hits[0].update(change)
            self.conn.getresponse.side_effect = [reply(hits)]
            with self.subTest(change=change):
                self.assertEqual(read(), dict(status=200, json=True, projection=None))

    def test_duplicate_reordered_truncated_or_merged_context_has_no_projection(self):
        read = self.prepare()
        hits = matches()
        merged = deepcopy(hits)
        merged[1]["data"] += merged[2]["data"]
        changed = deepcopy(hits)
        changed[-1]["data"] = "three\nFOCUS\nfive\n"
        for wrong in ([], hits[:-1], hits + hits[:1], hits[::-1], [hits[0], hits[2], hits[1], hits[3]],
                      [hits[0], hits[1], hits[1], hits[3]], merged, changed):
            self.conn.getresponse.side_effect = [reply(wrong)]
            self.assertEqual(read(), dict(status=200, json=True, projection=None))

    def test_refusals_redirects_invalid_json_and_wrong_media_are_not_retried(self):
        read = self.prepare()
        self.connect.reset_mock()
        inputs = [(reply(matches(), status), status, True) for status in (201, 302, 401, 403, 404, 500)]
        inputs += [(reply(b"<error>"), 200, False), (reply(matches(), 200, "text/html"), 200, False),
                   (reply(b'{"a":1,"a":2}'), 200, False)]
        self.conn.getresponse.side_effect = [item[0] for item in inputs]
        for _, status, valid in inputs:
            self.assertEqual(read(), dict(status=status, json=valid, projection=None))
        self.assertEqual(self.connect.call_count, len(inputs))

    def test_control_responses_must_match_their_own_request(self):
        for name, result in (("alias", reply(matches()[1:])), ("second", reply(matches()[:2])),
                             ("absent", reply(matches())), ("absent", reply([], 404)),
                             ("anonymous", reply([], 403)), ("anonymous", reply(matches(), 401)),
                             ("anonymous", reply({"message": matches()}, 401)),
                             ("anonymous", reply(b"invalid", 401, "text/plain")),
                             ("hidden", reply(matches())), ("restored", reply([])), ("pages", reply([]))):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.prepare(**{name: result})

    def test_project_identity_ci_and_page_contents_cannot_drift(self):
        for name, delta in (
            ("actor", dict(is_admin=True)), ("actor", dict(username="someone")),
            ("created", dict(id=True)), ("created", dict(path_with_namespace="other/"+NAME)),
            ("project", dict(id=2)), ("project", dict(visibility="private")),
            ("project", dict(jobs_enabled=True)), ("project", dict(builds_access_level="enabled")),
            ("disabled", dict(wiki_access_level="enabled")), ("enabled", dict(id=5)),
            ("nested", dict(slug="Notes")), ("nested", dict(wiki_page_meta_id=1)),
            ("first", dict(content="unrelated")),
        ):
            original = setup_replies()[name]
            altered = reply(ledger.decode(original.read()) | delta, original.status)
            with self.subTest(name=name, delta=delta), self.assertRaises(ValueError):
                self.prepare(**{name: altered})

    def test_another_allocated_id_is_bound_to_the_new_request_before_projection(self):
        replies = setup_replies()
        for key in ("created", "project", "disabled", "enabled"):
            change = replies[key]
            replies[key] = reply(ledger.decode(change.read()) | {"id": 79}, change.status)
        valid = [dict(hit, project_id=79) for hit in matches()]
        replies.update(search=reply(valid), alias=reply(valid), second=reply(valid[2:]), restored=reply(valid))
        read = self.prepare(**replies)
        self.conn.getresponse.side_effect = [reply(valid), reply(matches())]
        self.assertEqual(read()["projection"], timed_wiki.expected())
        self.assertEqual(self.conn.request.call_args.args[1], SEARCH.replace("/1/", "/79/"))
        self.assertIsNone(read()["projection"])

    def test_lost_connection_cannot_be_replaced_by_an_extra_sample(self):
        read = self.prepare()
        self.connect.reset_mock()
        duplicate = reply(matches())
        duplicate.headers.add_header("Content-Type", "application/json")
        self.conn.getresponse.side_effect = [OSError("lost response"), duplicate]
        with self.assertRaises(OSError):
            read()
        self.assertEqual(self.conn.close.call_count, 1)
        self.assertEqual(read(), dict(status=200, json=False, projection=None))
        self.assertEqual(self.connect.call_count, 2)

    def test_only_live_owned_loopback_and_an_explicit_token(self):
        for port, token in ((22, "owner"), (70000, "owner"), ("1234", "owner"), (PORT, ""),
                            (PORT, "owner\r\nX: data"), (PORT, None)):
            with self.subTest(port=port), self.assertRaises(ValueError):
                timed_wiki.setup(self.proc, port, token)
        self.connect.assert_not_called()
        read = self.prepare()
        self.connect.reset_mock()
        self.proc.poll.return_value = 1
        with self.assertRaises(ValueError):
            read()
        self.connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
