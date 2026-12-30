"""Private project Wiki attachments with equal names and different pixels."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock, patch
import zlib

import ledger
import pipelines_local
import rename
import rename_clients
import rename_data as data
import rename_local
import rename_wiki as wiki
import test_rename


SOURCE = "uploads/" + "a"*32 + "/image.png"
FORK = "uploads/" + "b"*32 + "/image.png"
REPLACEMENT = "uploads/" + "c"*32 + "/image.png"


def journey():
    j = rename.Journey(Mock(base="http://fixture"), {}, with_fork_wiki=True)
    j.pid, j.copy, j.image = 8, 9, SOURCE
    j.markdown = f"R00needle\n![image]({SOURCE})"
    for label, status in (("wiki", 201), ("attach", 201), ("edit", 200)):
        j.record(label, "W06", status, data.ROUTES[label], status)
    return j


def run(fault=False, change=None, clone=None, *, wrong_search=False):
    j = journey()
    base = "/api/v4/projects/9/wikis"
    markdown = f"R00needle\n![image]({FORK})"
    page = dict(slug="Home", title="Home", content=markdown, wiki_page_meta_id=30)

    def reply(verb, path, actor="owner", body=None, media=None):
        if path.endswith("/search?scope=wiki_blobs&search=R00needle"):
            if verb != "GET" or actor != "owner" or body or media:
                raise AssertionError("unexpected Wiki search")
            pid = int(path.split("/")[4])
            content = {8: j.markdown, 9: markdown}[pid]
            result = dict(status=200, body=[dict(project_id=pid, path="Home.md", filename="Home.md",
                                                basename="Home", ref="main", startline=1, data=content+"\n")])
        elif path.startswith(base):
            if actor != "owner":
                raise AssertionError("unexpected Wiki actor")
            if verb == "POST" and path == base and body == dict(title="Home", content="R00needle"):
                result = dict(status=201, body=dict(page, content="R00needle"))
            elif verb == "POST" and path == base + "/attachments":
                if media != "multipart/form-data; boundary=R00BOUND" or body != rename_clients.attachment(data.FORK_PNG):
                    raise AssertionError("unexpected upload")
                result = dict(status=201, body=dict(file_name="image.png", file_path=FORK, branch="main",
                              link=dict(url=FORK, markdown=f"![image]({FORK})")))
            elif path == base + "/Home" and ((verb == "PUT" and body == dict(content=markdown))
                                            or (verb == "GET" and body is None)):
                result = dict(status=200, body=dict(page))
            else:
                raise AssertionError("unexpected Wiki request")
        else:
            project, image = path[1:].split("/-/wikis/")
            fork = project == data.FORK
            if verb != "GET" or body or media or image != (FORK if fork else SOURCE):
                raise AssertionError("incorrect attachment path")
            allowed = actor == "owner" or (not fork and actor == ("reporter" if j.prefix == "before" else "maintainer"))
            canonical = wiki.STAGES[j.prefix]
            if not allowed:
                result = dict(status=404, raw=b"missing", type="text/plain", location=None)
            elif not fork and project != canonical:
                result = dict(status=301, raw=b"", type=None, location=f"/{canonical}/-/wikis/{SOURCE}")
            else:
                result = dict(status=200, raw=data.FORK_PNG if fork else data.SOURCE_PNG, type="image/png", location=None)
        if change:
            change(j.prefix, path, actor, result)
        return result

    j.client.request.side_effect = reply
    j.client.clone.return_value = clone or dict(path=FORK, sha256=ledger.digest(data.FORK_PNG))
    wiki.seed(j)
    for j.prefix in wiki.STAGES:
        wiki.search(j, "search.wiki_blobs", j.pid, j.markdown)
        j.record("wiki", "W06", 200, data.ROUTES["home"], 200)
        j.record("image.http", "W06", 200, expected=200)
        j.record("image.git", "W06", "observed")
        wiki.observe(j, fault, wrong_search=wrong_search)
    wiki.check(j.rows, fault, wrong_search=wrong_search)
    return j


def reclaimed(fault=False, change=None):
    j = run()
    j.prefix = "handoff"
    j.tracked["replacement"] = 10
    images = {data.OLD: (REPLACEMENT, data.REPLACEMENT_PNG), data.FORK: (FORK, data.FORK_PNG),
              data.FINAL: (SOURCE, data.SOURCE_PNG)}
    projects = {8: data.FINAL, 9: data.FORK, 10: data.OLD}

    def reply(verb, path, actor="owner", body=None, media=None):
        if path.startswith("/api/v4/projects/"):
            if actor != "owner":
                raise AssertionError("unexpected Wiki writer")
            pid = int(path.split("/")[4])
            image, png = images[projects[pid]]
            markdown = f"R00needle\n![image]({image})"
            page = dict(slug="Home", content=markdown, wiki_page_meta_id=pid+21)
            if verb == "POST" and pid == 10 and path.endswith("/wikis") and body == dict(title="Home", content="R00needle"):
                result = dict(status=201, body=dict(page, content="R00needle"))
            elif verb == "POST" and pid == 10 and path.endswith("/wikis/attachments"):
                if body != rename_clients.attachment(png) or media != "multipart/form-data; boundary=R00BOUND":
                    raise AssertionError("wrong replacement image")
                result = dict(status=201, body=dict(file_name="image.png", branch="main", file_path=image,
                                                   link=dict(url=image, markdown=f"![image]({image})")))
            elif path.endswith("/wikis/Home") and ((verb == "GET" and body is None) or
                                                   (verb == "PUT" and pid == 10 and body == dict(content=markdown))):
                result = dict(status=200, body=page)
            elif verb == "GET" and path.endswith("/search?scope=wiki_blobs&search=R00needle"):
                result = dict(status=200, body=[dict(project_id=pid, basename="Home", ref="main", startline=1,
                                                     path="Home.md", filename="Home.md", data=markdown+"\n")])
            else:
                raise AssertionError("unexpected replacement Wiki request")
        else:
            project, requested = path[1:].split("/-/wikis/")
            if verb != "GET" or body or media:
                raise AssertionError("expected an image read")
            target = data.FINAL if project == data.MOVED else project
            image, png = images[target]
            if requested != image and (project, requested) != (data.OLD, SOURCE):
                raise AssertionError("unbound image path")
            allowed = actor == "owner" or (target, actor) in ((data.FINAL, "maintainer"), (data.OLD, "reporter"))
            if requested != image or not allowed:
                result = dict(status=404, raw=b"missing", type="text/plain", location=None)
            elif project == data.MOVED:
                result = dict(status=301, raw=b"", type=None, location=f"/{data.FINAL}/-/wikis/{SOURCE}")
            else:
                result = dict(status=200, raw=png, type="image/png", location=None)
        if change:
            change(j.prefix, path, actor, result)
        return result

    def clone(path, upload):
        image, png = images[path]
        if upload != image:
            raise AssertionError("wrong clone path")
        result = dict(path=image, sha256=ledger.digest(png))
        if change:
            change(j.prefix, path+".wiki.git", "owner", result)
        return result

    j.client.request.side_effect = reply
    j.client.clone.side_effect = clone
    wiki.claim(j)
    for j.prefix in ("reclaimed.initial", "reclaimed.restart"):
        wiki.observe_claim(j, fault)
    return j.rows


class WikiHandoff(TestCase):
    def test_exact_png_chunks_and_different_pixels_only_when_enabled(self):
        default = rename.Journey(Mock(), {})
        self.assertEqual(default.source_png, data.IMAGE)
        self.assertEqual(journey().source_png, data.SOURCE_PNG)
        self.assertEqual(len(data.SOURCE_PNG), len(data.FORK_PNG))
        self.assertEqual(len(data.SOURCE_PNG), len(data.REPLACEMENT_PNG))
        for image, pixel in ((data.SOURCE_PNG, b"\xff"), (data.FORK_PNG, b"\x00"), (data.REPLACEMENT_PNG, b"\x80")):
            self.assertIn(image, rename_clients.attachment(image))
            self.assertEqual(image[:8], b"\x89PNG\r\n\x1a\n")
            body = image[8:]
            for name in (b"IHDR", b"IDAT", b"IEND"):
                size = int.from_bytes(body[:4], "big")
                self.assertEqual(body[4:8], name)
                chunk = body[8:8+size]
                self.assertEqual(zlib.crc32(name + chunk), int.from_bytes(body[8+size:12+size], "big"))
                if name == b"IDAT":
                    self.assertEqual(zlib.decompress(chunk), b"\x01" + pixel + b"\xff")
                body = body[size+12:]
            self.assertEqual(body, b"")

    def test_graph_uses_only_the_selected_source_fixture(self):
        graph = test_rename.graph()
        for fixture in (data.IMAGE, data.SOURCE_PNG, data.FORK_PNG):
            graph["image"]["sha256"] = ledger.digest(fixture)
            self.assertEqual("W06.wiki" in data.edges(graph), fixture != data.IMAGE)
            self.assertEqual("W06.wiki" in data.edges(graph, fork_wiki=True), fixture != data.SOURCE_PNG)

    def test_incorrect_git_path_or_digest_fails_even_with_correct_http(self):
        for path, body in ((SOURCE, data.FORK_PNG), (FORK, data.SOURCE_PNG)):
            clone = dict(path=path, sha256=ledger.digest(body))
            changed = [r for r in run(clone=clone).rows if r["differences"]]
            self.assertEqual([r["selector"] for r in changed], [stage+".fork_wiki.git" for stage in wiki.STAGES])
            with self.assertRaises(ValueError):
                run(True, clone=clone)

    def test_four_checkpoints_without_disclosing_upload_paths(self):
        j = run()
        rows = [r for r in j.rows if ".fork_wiki." in r["selector"]]
        self.assertEqual(len(rows), 58)
        self.assertEqual([r["status"] for r in rows if r["role"] == "reporter"], [200]+[404]*12)
        self.assertEqual(sum(r["status"] == 301 for r in rows), 5)
        self.assertEqual(sum(r["status"] == 404 for r in rows), 30)
        self.assertFalse(any(row["differences"] for row in rows))
        self.assertEqual(pipelines_local.drift(j.rows), [])
        self.assertEqual(j.client.clone.call_count, 4)
        j.client.clone.assert_called_with(data.FORK, FORK)
        self.assertNotIn(b"uploads/", ledger.encode(j.rows))

    def test_same_home_path_but_other_project_excerpt_fails_after_restart(self):
        for project, wrong, selector in ((8, FORK, "search.wiki_blobs"), (9, SOURCE, "fork_wiki.search")):
            def swap(stage, path, actor, reply):
                if stage == "restart.verify" and f"/{project}/search?" in path:
                    reply["body"][0]["data"] = f"R00needle\n![image]({wrong})\n"
            with self.subTest(project=project):
                rows = run(change=swap).rows
                changed, = [row for row in rows if row["differences"]]
                self.assertEqual((changed["status"], changed["differences"]), (200, ["excerpt"]))
                self.assertEqual(pipelines_local.drift(rows), [selector])
                with self.assertRaises(ValueError):
                    run(True, swap)

    def test_fork_search_checks_single_hit_location_and_exact_context(self):
        for update in (dict(project_id=8), dict(path="home.md"), dict(filename="Page.md"),
                       dict(basename="Page"), dict(startline=True), dict(ref="old"),
                       dict(data="R00needle\n"), dict(data=None)):
            def change(stage, path, actor, reply):
                if stage == "restart.verify" and "/9/search?" in path:
                    reply["body"][0].update(update)
            with self.subTest(fields=list(update)):
                self.assertEqual(pipelines_local.drift(run(change=change).rows), ["fork_wiki.search"])
        for count in (0, 2):
            def resize(stage, path, actor, reply):
                if stage == "restart.verify" and "/9/search?" in path:
                    reply["body"] *= count
            changed, = [row for row in run(change=resize).rows if row["differences"]]
            self.assertIn("singleton", changed["differences"])

    def test_search_control_requires_successful_source_read_and_only_two_differences(self):
        rows = run(wrong_search=True).rows
        changed, = [row for row in rows if row["differences"]]
        self.assertEqual((changed["selector"], changed["status"], changed["repository"]),
                         ("restart.verify.fork_wiki.search", 200, data.FINAL))
        self.assertEqual(changed["differences"], ["home", "excerpt"])
        self.assertEqual(pipelines_local.drift(rows), ["fork_wiki.search"])
        with self.assertRaises(ValueError):
            wiki.check(rows, False)
        with self.assertRaises(ValueError):
            wiki.check(rows, True, wrong_search=True)
        for update in (dict(status=404), dict(body=[])):
            def corrupt(stage, path, actor, reply):
                if stage == "restart.verify" and "/8/search?" in path:
                    reply.update(update)
            with self.assertRaises(ValueError):
                run(change=corrupt, wrong_search=True)

    def test_search_control_cannot_credit_an_unrelated_200_with_the_same_differences(self):
        for update in (dict(project_id=10), dict(data="R00needle\n![image](uploads/other/image.png)\n")):
            reads = 0

            def change(stage, path, actor, reply):
                nonlocal reads
                if stage == "restart.verify" and "/8/search?" in path:
                    reads += 1
                    if reads == 2:
                        reply["body"][0].update(update)

            with self.assertRaisesRegex(ValueError, "source Wiki excerpt"):
                run(change=change, wrong_search=True)
            self.assertEqual(reads, 2)

    def test_search_schedule_rejects_missing_or_misattributed_observations(self):
        rows = run().rows
        for selector in ("before.search.wiki_blobs", "restart.verify.fork_wiki.search"):
            with self.assertRaises(ValueError):
                wiki.check([row for row in rows if row["selector"] != selector], False)
            for field, value in (("role", "reporter"), ("domain", "W03"), ("route", data.ROUTES["home"]),
                                 ("extension", "GET /search"), ("expected_status", 404)):
                changed = deepcopy(rows)
                next(row for row in changed if row["selector"] == selector)[field] = value
                with self.assertRaises(ValueError):
                    wiki.check(changed, False)

    def test_wrong_project_returns_200_at_restart_and_only_image_bytes_differ(self):
        j = run(True)
        changed, = [r for r in j.rows if r["differences"]]
        self.assertEqual((changed["selector"], changed["status"], changed["differences"]),
                         (wiki.CONTROL, 200, ["bytes"]))
        self.assertEqual(changed["repository"], data.FINAL)
        self.assertEqual(pipelines_local.drift(j.rows), ["fork_wiki.fork.owner"])
        with self.assertRaises(ValueError):
            wiki.check(j.rows, False)

    def test_control_requires_actual_source_content(self):
        for update in (dict(status=404), dict(raw=data.FORK_PNG), dict(type="text/html"), dict(raw=b"unrelated")):
            def substitute(stage, path, actor, result):
                if stage == "restart.verify" and actor == "owner" and path.endswith(SOURCE):
                    result.update(update)
            with self.assertRaises(ValueError):
                run(True, substitute)

    def test_no_retry_after_disconnect(self):
        j = journey()
        j.client.request.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            wiki.seed(j)
        with self.assertRaises(ValueError):
            wiki.seed(j)
        self.assertEqual(j.client.request.call_count, 1)

    def test_not_a_distinct_upload(self):
        for value in (SOURCE, "../image.png", "uploads/other/name.png"):
            def alter(stage, path, actor, reply):
                if path.endswith("/attachments"):
                    reply["body"].update(file_path=value, link=dict(url=value, markdown=f"![image]({value})"))
            with self.assertRaises(ValueError):
                run(change=alter)

    def test_restart_rejects_replaced_page_or_changed_current_image(self):
        def alter(stage, path, actor, reply):
            if stage == "restart.verify":
                if path.endswith("/Home"):
                    reply["body"]["content"] = f"R00needle\n![image]({SOURCE})"
                if actor == "maintainer" and path.startswith("/" + data.FINAL + "/"):
                    reply["raw"] = data.FORK_PNG
        self.assertEqual(pipelines_local.drift(run(change=alter).rows),
                         ["fork_wiki.page", "fork_wiki.source.2.maintainer"])
        with self.assertRaises(ValueError):
            run(True, alter)

    def test_stale_url_requires_one_same_origin_hop_to_current_attachment(self):
        for target in (f"/{data.MOVED}/-/wikis/{SOURCE}", f"/{data.FINAL}/-/wikis/{FORK}",
                       f"https://elsewhere.invalid/{data.FINAL}/-/wikis/{SOURCE}", None):
            def redirect(stage, path, actor, reply):
                if stage == "restart.verify" and path.startswith("/" + data.OLD + "/") and actor == "maintainer":
                    reply["location"] = target
            self.assertEqual(pipelines_local.drift(run(change=redirect).rows), ["fork_wiki.source.0.maintainer"])

    def test_denial_cannot_leak_an_image_or_target(self):
        for leaked in (dict(raw=data.FORK_PNG), dict(raw=data.SOURCE_PNG), dict(location="/signed")):
            def leak(stage, path, actor, reply):
                if stage == "restart.verify" and actor == "reporter" and path.endswith(FORK):
                    reply.update(leaked)
            self.assertEqual(pipelines_local.drift(run(change=leak).rows), ["fork_wiki.fork.reporter"])
            with self.assertRaises(ValueError):
                run(True, leak)

    def test_schedule_requires_all_source_and_fork_checks(self):
        rows = run().rows
        for edits in (rows[::-1], rows + rows[-1:], [r for r in rows if not r["selector"].endswith(".image.git")],
                      [r for r in rows if not r["selector"].endswith(".fork_wiki.fork.owner")]):
            with self.assertRaises(ValueError):
                wiki.check(edits, False)
        for key, value in (("role", "owner"), ("route", data.ROUTES["home"]), ("domain", "W03"),
                           ("expected_status", 200), ("repository", data.FINAL)):
            edited = deepcopy(rows)
            edited[-1][key] = value
            with self.assertRaises(ValueError):
                wiki.check(edited, False)

    def test_driver_dispatches_optional_reads_after_base_source(self):
        j = Mock()
        with patch.object(wiki, "observe") as probe:
            rename_local.verify_stage(j, dict(control="wrong-fork-image", fork_wiki=True, git_access=False),
                                      "restart.verify", 2)
            j.verify.assert_called_once_with("restart.verify", 2)
            probe.assert_called_once_with(j, True, wrong_search=False)
        with patch.object(wiki, "observe") as probe:
            rename_local.verify_stage(j, dict(control="wrong-wiki-search", fork_wiki=True, git_access=False),
                                      "restart.verify", 2)
            probe.assert_called_once_with(j, False, wrong_search=True)


class ReclaimedWiki(TestCase):
    def test_three_private_wikis_and_two_old_urls_across_the_second_restart(self):
        rows = reclaimed()
        self.assertEqual(wiki.check(rows, False, reclaimed=True), [])
        claimed = [r for r in rows if ".claim_wiki." in r["selector"]]
        self.assertEqual(len(claimed), 61)
        self.assertNotIn(b"uploads/", ledger.encode(rows))
        self.assertFalse(any(r["differences"] for r in rows))
        for stage in ("reclaimed.initial", "reclaimed.restart"):
            statuses = [r["status"] for r in claimed if r["selector"].startswith(stage+".")]
            self.assertCountEqual(statuses, [200]*11 + [301]*2 + [404]*13 + ["observed"]*3)

    def test_control_observes_the_real_source_image_under_http_200(self):
        rows = reclaimed(True)
        self.assertEqual(wiki.check(rows, False, reclaimed=True, wrong_image=True), ["claim_wiki.replacement.owner"])
        changed, = [r for r in rows if r["differences"]]
        self.assertEqual((changed["selector"], changed["repository"], changed["status"], changed["differences"]),
                         ("reclaimed.restart.claim_wiki.replacement.owner", data.FINAL, 200, ["bytes"]))
        for fields in (dict(status=404), dict(raw=data.FORK_PNG), dict(raw=b""), dict(location="/stale"),
                       dict(type="text/plain")):
            def change(stage, path, actor, reply):
                if stage == "reclaimed.restart" and path.endswith(SOURCE) and actor == "owner":
                    reply.update(fields)
            with self.subTest(keys=list(fields)), self.assertRaises(ValueError):
                reclaimed(True, change)

    def test_stale_source_url_must_neither_serve_a_pixel_nor_redirect(self):
        for altered in (dict(status=200), dict(raw=data.SOURCE_PNG), dict(raw=data.REPLACEMENT_PNG),
                        dict(type="image/png"), dict(location=f"/{data.FINAL}/-/wikis/{SOURCE}")):
            def leak(stage, path, actor, reply):
                if stage == "reclaimed.restart" and actor == "reporter" and path == f"/{data.OLD}/-/wikis/{SOURCE}":
                    reply.update(altered)
            with self.subTest(keys=list(altered)):
                self.assertEqual(wiki.check(reclaimed(change=leak), False, reclaimed=True), ["claim_wiki.stale.reporter"])
                with self.assertRaises(ValueError):
                    wiki.check(reclaimed(True, leak), False, reclaimed=True, wrong_image=True)

    def test_correct_http_bytes_do_not_replace_git_page_and_search_readbacks(self):
        def drift(stage, path, actor, reply):
            if stage == "reclaimed.restart":
                if path == data.OLD+".wiki.git":
                    reply["sha256"] = ledger.digest(data.SOURCE_PNG)
                if path.endswith("/9/wikis/Home"):
                    reply["body"]["content"] = "R00needle"
                if "/8/search?" in path:
                    reply["body"][0]["project_id"] = 10
        self.assertCountEqual(wiki.check(reclaimed(change=drift), False, reclaimed=True),
                              ["claim_wiki.replacement.git", "claim_wiki.fork.page", "claim_wiki.source.search"])

    def test_incomplete_or_misbound_replay_is_rejected(self):
        rows = reclaimed()
        for altered in (rows[:-1], rows[:-61] + rows[-60:], rows + rows[-1:], rows[:-2] + rows[-2:][::-1]):
            with self.assertRaises(ValueError):
                wiki.check(altered, False, reclaimed=True)
        for change in (dict(role="owner"), dict(status=True), dict(domain="W03"), dict(repository=data.FORK)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                wiki.check(rows[:-1]+[rows[-1] | change], False, reclaimed=True)
        with self.assertRaises(ValueError):
            wiki.check(rows, False)
        with self.assertRaises(ValueError):
            wiki.check(rows, False, reclaimed=True, wrong_image=True)

    def test_reused_upload_and_second_write_after_timeout_are_rejected(self):
        for previous in (SOURCE, FORK):
            def reuse(stage, path, actor, reply):
                if path.endswith("/attachments"):
                    reply["body"].update(file_path=previous, link=dict(url=previous, markdown=f"![image]({previous})"))
            with self.subTest(previous=previous), self.assertRaises(ValueError):
                reclaimed(change=reuse)
        j = run()
        j.prefix = "handoff"
        j.tracked["replacement"] = 10
        j.client.request.reset_mock()
        j.client.request.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            wiki.claim(j)
        with self.assertRaises(ValueError):
            wiki.claim(j)
        j.client.request.assert_called_once()
