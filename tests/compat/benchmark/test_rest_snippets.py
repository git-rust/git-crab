"""Private snippet file operations and role-specific T02 evidence."""

from unittest import TestCase
from unittest.mock import patch

import ledger
import rest_snippets as sn
import rest_tag_bindings as binding

ORIGIN = "http://127.0.0.1:2345"
IDS = dict(project=45, owner=6, reporter=19, outsider=20)
HANDLES = dict(personal=7, project=8, public=11)
STAMP = "2026-01-02T03:04:05.001Z"


def record(ref="project", edited=True):
    ident = HANDLES[ref]
    project = ref == "project"
    prefix = "t02-snippets/sample/" if project else ""
    web = f"{ORIGIN}/{prefix}-/snippets/{ident}"
    git = f"{prefix}snippets/{ident}.git"
    files = [
        dict(path=name, raw_url=f"{web}/raw/main/{name}")
        for name in ("a.txt", "z/new.txt" if edited else "z/old.txt")
    ]
    author = dict(
        id=6,
        username="swap-lab",
        name="Swap Lab",
        state="active",
        web_url=ORIGIN + "/swap-lab",
        avatar_url=None,
    )
    return dict(
        id=ident,
        project_id=45 if project else None,
        title="Same title",
        description="edited" if edited else "source",
        visibility="public" if ref == "public" else "private",
        created_at=STAMP,
        updated_at=STAMP,
        file_name="a.txt",
        files=files,
        author=author,
        imported=False,
        imported_from="none",
        web_url=web,
        raw_url=web + "/raw",
        http_url_to_repo=ORIGIN + "/" + git,
        ssh_url_to_repo="ssh://git@127.0.0.1:2222/" + git,
    )


def capture():
    data = dict(
        format_version=1,
        ce_sha=ledger.CE,
        driver_dirty=False,
        driver_sha="2" * 40,
        source_sha_declared="3" * 40,
        binary_sha256="4" * 64,
        postgres="17.12",
        commit="5" * 40,
        stage="finished",
        outcome="local_match",
        paired=False,
        blocked_legs=list(ledger.LEGS),
        behavioral_passes=0,
        unchanged=True,
        request_plan_sha256=sn.digest(),
        routes=list(sn.ROUTES),
        mode=sn.MODE,
    )
    for phase in ("initial", "reloaded"):
        rows = data[phase] = []
        for req in sn.requests(phase == "reloaded"):
            check = req["expected"] in (200, 201) and req["action"] not in ("raw", "file")
            rows.append(sn.project(req, req["expected"], True, [], True, True if check else None))
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, snippet_scope=True, **options)


class Snippets(TestCase):
    def setUp(self):
        self.req = sn.item("personal", "show", "final.project", "project", edited=True)

    def valid(self, req, row):
        return sn.valid(req, ledger.encode(row), ORIGIN, IDS, HANDLES)

    def test_project_and_personal_collision(self):
        self.assertEqual(self.valid(self.req, record()), (True, True))
        self.assertEqual(self.valid(self.req, record("personal")), (False, True))
        self.assertEqual(self.valid(self.req, record() | {"project_id": None}), (False, True))

    def test_identity_state_and_visibility(self):
        for changed in (
            dict(id=11),
            dict(visibility="public"),
            dict(imported=True),
            dict(title="Other"),
            dict(description="source"),
            dict(author=record()["author"] | {"id": 19}),
        ):
            self.assertEqual(self.valid(self.req, record() | changed), (False, True))

    def test_author_shape_and_timestamp_order(self):
        for change in (
            dict(project_id=True),
            dict(id=None),
            dict(imported=1),
            dict(created_at="now"),
            dict(author=dict(id=6)),
            dict(updated_at="2025-01-02T03:04:05Z"),
            dict(extra=1),
        ):
            self.assertEqual(self.valid(self.req, record() | change), (False, False))

    def test_origin_and_repository_urls(self):
        for key in ("raw_url", "web_url", "http_url_to_repo", "ssh_url_to_repo"):
            row = record()
            row[key] = row[key].replace("127.0.0.1", "example.invalid")
            self.assertEqual(self.valid(self.req, row), (False, True))

    def test_paths_and_raw_file_urls_cannot_be_substituted(self):
        for key in ("path", "raw_url"):
            row = record()
            row["files"][1][key] = row["files"][0][key]
            self.assertFalse(self.valid(self.req, row)[0])
        self.assertFalse(self.valid(self.req, record() | {"files": record(edited=False)["files"]})[0])

    def test_path_encoding_and_nested_file_read(self):
        req = sn.item("project", "file", "final", "project", encoded=True, file="z/new.txt")
        self.assertEqual(
            sn.target(req, IDS, HANDLES),
            ("GET", "/api/v4/projects/t02-snippets%2Fsample/snippets/8/files/HEAD/z%2Fnew.txt/raw"),
        )
        self.assertEqual(sn.target(self.req, IDS, HANDLES), ("GET", "/api/v4/snippets/8"))

    def test_exact_utf8_bytes_and_newline(self):
        for action, want in (("file", "project · вложение\n"), ("raw", "project · after\n")):
            req = sn.item("project", action, "final", "project", edited=True)
            self.assertEqual(sn.valid(req, want.encode(), ORIGIN, IDS, HANDLES), (True, None))
            for bad in (want.strip().encode(), b"\xff", want.replace("project", "personal").encode()):
                self.assertEqual(sn.valid(req, bad, ORIGIN, IDS, HANDLES), (False, None))

    def test_lists_have_ordered_single_row_pages_and_terminal_empty(self):
        for page, ref in enumerate(("project", "personal", "public", None), 1):
            req = next(r for r in sn.listings("owner") if r["action"] == "all" and r["page"] == page)
            rows = [] if not ref else [record(ref, edited=ref != "public")]
            self.assertEqual(self.valid(req, rows), (True, True))
            self.assertFalse(self.valid(req, [record(), record()])[0])
            self.assertFalse(self.valid(req, [record("personal" if ref == "project" else "project")])[0])

    def test_public_and_private_actor_visibility(self):
        for role, visible in (("reporter", ["project", "public"]), ("outsider", ["public"])):
            rows = list(sn.listings(role))
            first = next(r for r in rows if r["action"] == "all")
            self.assertEqual(first["visible"], visible)
        access = [
            (r["ref"], r["expected"])
            for r in sn.requests(True)
            if r["role"] == "anonymous" and r["action"] == "raw"
        ]
        self.assertEqual(access, [("public", 200), ("personal", 404), ("project", 404), ("project", 404)])

    def test_duplicate_or_invalid_id_stops_binding(self):
        req = sn.create("project", "project")
        for value in (True, 0, 7):
            with self.assertRaises(ValueError):
                sn.valid(
                    req,
                    ledger.encode(record(edited=False) | {"id": value}),
                    ORIGIN,
                    IDS,
                    dict(personal=7),
                    save=True,
                )

    def test_creation_registers_only_successful_ids(self):
        handles = {}
        req = sn.create("project", "project")
        self.assertEqual(
            sn.valid(req, ledger.encode(record(edited=False)), ORIGIN, IDS, handles, save=True), (True, True)
        )
        self.assertEqual(handles, {"project": 8})
        self.assertEqual(sn.valid(req, b"{", ORIGIN, IDS, {}, save=True), (False, False))

    def test_error_fields_and_empty_delete_response(self):
        req = sn.item("personal", "create", "missing.files", expected=400)
        self.assertTrue(self.valid(req, dict(error="files or content required"))[0])
        self.assertFalse(self.valid(req, dict(message="files or content required"))[0])
        denied = sn.item("project", "edit", "denied", "project", expected=403)
        self.assertFalse(self.valid(denied, dict(message="denied", content="leak"))[0])
        req = sn.item("project", "delete", "remove", "project", expected=204)
        self.assertEqual(sn.valid(req, b"", ORIGIN, IDS, HANDLES), (True, None))
        self.assertFalse(self.valid(req, None)[0])

    def test_full_schedule_has_one_case_per_role_per_route(self):
        cases, links = replay(capture())
        self.assertEqual((len(sn.ROUTES), len(cases), len(links)), (16, 64, 213))
        self.assertEqual(len(list(ledger.plan_steps(cases))), 1278)
        self.assertEqual({r["domain"] for r in cases}, {"W06"})
        for slug in sn.ROUTES.values():
            self.assertEqual(
                {c["role"] for c in cases if c["case_id"].startswith(f"t02.{slug}.")}, set(sn.ROLES)
            )
        self.assertTrue(all(r["id"].startswith("GET ") for r in sn.requests(True)))

    def test_reloaded_private_file_failure_survives_rollup(self):
        data = capture()
        row = next(
            r
            for r in data["reloaded"]
            if r["role"] == "reporter"
            and r["id"] == sn.route("project", "file")
            and r["step"] == "final.project"
        )
        row.update(body_ok=False, differences=["body"])
        with self.assertRaises(ValueError):
            replay(data)
        data.update(outcome="difference", unchanged=False)
        _, links = replay(data)
        self.assertEqual(
            binding.route_gaps(links),
            {row["id"]: {"reloaded": {"t02.snippets.project.file.reporter": ["reloaded.final.project"]}}},
        )

    def test_modes_and_provenance(self):
        with self.assertRaises(ValueError):
            replay(capture(), variable_scope=True)
        for override in (dict(paired=True), dict(request_plan_sha256="f" * 64), dict(behavioral_passes=1)):
            with self.assertRaises(ValueError):
                replay(capture() | override)

    def test_lost_reordered_or_disclosing_requests(self):
        for phase in ("initial", "reloaded"):
            data = capture()
            data[phase].pop()
            with self.assertRaises(ValueError):
                replay(data)
            data = capture()
            data[phase].reverse()
            with self.assertRaises(ValueError):
                replay(data)
            data = capture()
            data[phase][0]["content"] = "leak"
            with self.assertRaises(ValueError):
                replay(data)

    def test_changed_ce_contract_is_rejected(self):
        with patch.object(sn.rest, "git_blob", return_value=b"changed"), self.assertRaises(ValueError):
            sn.check_ce(None)
