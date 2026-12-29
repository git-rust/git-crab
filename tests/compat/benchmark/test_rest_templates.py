"""Role and source controls for CE template catalogs."""
from unittest import TestCase

import ledger
import rest_templates as tpl
import rest_tag_bindings as binding

IDS = dict(project=42)
ITEM = dict(name="Ruby", content="one\ntwo\n")
CAT = {"gitignores": [ITEM]}
KEY = dict(name="Ruby", key="Ruby")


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
        request_plan_sha256=tpl.digest(),
        routes=list(tpl.ROUTES),
        mode=tpl.MODE,
    )
    for phase in ("initial", "reloaded"):
        rows = data[phase] = []
        for req in tpl.requests(phase == "reloaded"):
            check = req["expected"] == 200
            rows.append(tpl.project(req, req["expected"], True, [], True, True if check else None))
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, template_scope=True, **options)


class TemplateTests(TestCase):
    def test_schedule(self):
        plan = list(tpl.requests(False))
        self.assertEqual(list(tpl.requests(True)), plan)
        self.assertEqual(len(tpl.ROUTES), 10)
        self.assertEqual(set(tpl.ROUTES), {r["id"] for r in plan})
        self.assertEqual(len(plan), len({(r["role"], r["id"], r["step"]) for r in plan}))
        for route in tpl.ROUTES:
            self.assertEqual({r["role"] for r in plan if r["id"] == route}, set(tpl.ROLES))
        self.assertEqual(tpl.digest(), binding.TEMPLATES)

    def test_project_vs_global(self):
        req = tpl.detail("gitignores", "C++", "reporter", True)
        self.assertIn("/t02-templates%2Fsample/templates/gitignores/C%2B%2B", tpl.target(req, IDS))
        self.assertEqual(req["expected"], 200)
        for role, status in (("owner", 200), ("guest", 403), ("outsider", 404), ("anonymous", 404)):
            self.assertEqual(tpl.detail("gitignores", "Ruby", role, True)["expected"], status)
            self.assertEqual(tpl.detail("gitignores", "Ruby", role, False)["expected"], 200)

    def test_detail_identity_and_bytes(self):
        req = tpl.detail("gitignores", "Ruby", "owner", True)
        def compare(value):
            return tpl.valid(req, ledger.encode(value), CAT)
        self.assertEqual(compare(ITEM), (True, True))
        self.assertEqual(compare(dict(ITEM, content="one\ntwo")), (False, True))
        self.assertEqual(compare(dict(ITEM, name="Rust")), (False, True))
        self.assertEqual(compare(dict(ITEM, raw_url="bad")), (False, False))
        self.assertEqual(compare(dict(ITEM, content=True)), (False, False))

    def test_template_order(self):
        req = tpl.listing("gitignores", "anonymous", False, 1)
        self.assertEqual(tpl.valid(req, ledger.encode([KEY]), CAT), (True, True))
        self.assertEqual(tpl.valid(req, ledger.encode([KEY, KEY]), CAT), (False, True))
        self.assertEqual(tpl.valid(req, ledger.encode([ITEM]), CAT), (False, False))

    def test_pagination_boundaries(self):
        for kind, size in tpl.SIZES.items():
            items = [r for r in tpl.requests(False) if r["role"] == "anonymous" and not r["project"]
                     and r["kind"] == kind and "page" in r and not r["filters"]]
            self.assertEqual([x["page"] for x in items], list(range(1, (size-1)//tpl.per_page(kind)+3)))

    def test_denial_identity(self):
        for req, what in (
            (tpl.listing(tpl.CI, "outsider", True, 1), "404 Project Not Found"),
            (tpl.detail("gitignores", "C++", "owner", False), "404 Not Found"),
            (tpl.detail(tpl.CI, "Does-Not-Exist", "owner", False), "404 gitlab_ci_yml Not Found"),
            (tpl.detail(tpl.CI, "Does-Not-Exist", "reporter", True), "404 Template Not Found"),
            (tpl.detail("licenses", "Does-Not-Exist", "guest", False), "404 License Not Found"),
        ):
            self.assertEqual(tpl.valid(req, ledger.encode(dict(message=what)), {}), (True, None))
            self.assertEqual(tpl.valid(req, b'{"message":"reflected 404 text"}', {}), (False, None))
            self.assertEqual(tpl.valid(req, ledger.encode(dict(message=what, extra="x")), {}), (False, None))

    def test_guest_requires_specific_resource(self):
        req = tpl.detail("dockerfiles", "Swift", "guest", True)
        msg = ("403 Forbidden - Your current role does not have the required permissions to access the "
               "dockerfiles template. Contact your project administrator for assistance.")
        self.assertEqual(tpl.valid(req, ledger.encode(dict(message=msg)), {}), (True, None))
        self.assertEqual(tpl.valid(req, ledger.encode(dict(message=msg.replace("dockerfiles", "licenses"))), {}),
                         (False, None))

    def test_alias_bytes_do_not_replace_name(self):
        req = tpl.detail("gitignores", "Clojure", "owner", True)
        a, b = [dict(ITEM, name=name) for name in ("Leiningen", "Clojure")]
        catalog = dict(gitignores=[a, b])
        self.assertEqual(tpl.valid(req, ledger.encode(a), catalog), (False, True))
        self.assertEqual(tpl.valid(req, ledger.encode(b), catalog), (True, True))

    def test_ci_lookup_only(self):
        names = ("Android.latest", "OpenTofu.latest", "Browser-Performance", "Browser-Performance.latest", "SAST")
        catalog = {tpl.CI: [ITEM] + [dict(ITEM, name=name) for name in names]}
        for name in names:
            req = tpl.detail(tpl.CI, name, "owner", False)
            self.assertEqual(req["expected"], 200)
            self.assertEqual(tpl.valid(req, ledger.encode(dict(ITEM, name=name)), catalog), (True, True))
            self.assertEqual(tpl.visible(req, catalog), [KEY])

    def test_license_filters_and_group_order(self):
        rows = [dict(name=name, key=name, popular=pop) for name, pop in (("x", False), ("y", True), ("z", False))]
        catalog = dict(licenses=rows)
        for value, expected in (("1", "y"), ("false", "xz"), ("true", "y"), (None, "xyz")):
            req = tpl.listing("licenses", "anonymous", False, 1, value)
            self.assertEqual("".join(item["key"] for item in tpl.visible(req, catalog)), expected)
        req = tpl.listing("licenses", "reporter", True, 1)
        self.assertEqual(tpl.visible(req, catalog), [dict(name=x, key=x) for x in "xzy"])

    def test_license_placeholders_and_types(self):
        req = tpl.detail("licenses", "agpl-3.0", "owner", True)
        self.assertIn("fullname=Test+Group+%2B+One&project=A+%26+B", tpl.target(req, IDS))
        item = dict(name="license", key="agpl-3.0", popular=True, html_url=None, source_url=None,
                    nickname=None, description=None, conditions=[], permissions=["x"], limitations=[],
                    content="<one line to give the program's name and a brief idea of what it does.> <name of author>")
        catalog = dict(licenses=[item])
        resolved = dict(item, content="A & B Test Group + One")
        self.assertEqual(tpl.valid(req, ledger.encode(resolved), catalog), (True, True))
        self.assertEqual(tpl.valid(req, ledger.encode(item), catalog), (False, True))
        for changed in (dict(popular=1), dict(nickname=[]), dict(permissions=[1]), dict(conditions=None)):
            self.assertEqual(tpl.valid(req, ledger.encode(resolved | changed), catalog), (False, False))

    def test_pagination_needs_size_total_and_previous(self):
        req = tpl.listing("gitignores", "anonymous", False, 2)
        headers = {"x-page": "2", "x-per-page": "17", "x-total": "1", "x-total-pages": "1", "x-next-page": "",
                   "x-prev-page": "1"}
        def gaps(value):
            return tpl.pagination(req, value, "http://localhost", tpl.target(req, IDS), IDS, CAT)
        self.assertEqual(gaps(headers), ["link"])
        self.assertEqual(gaps(headers | {"x-per-page": "1", "x-prev-page": ""}), ["link", "x-per-page", "x-prev-page"])

    def test_case_bindings(self):
        cases, links = replay(capture())
        self.assertEqual(len(cases), 50)
        self.assertEqual(len(links), 1020)
        self.assertEqual(len(list(ledger.plan_steps(cases))), 6120)
        for route, slug in tpl.ROUTES.items():
            group = [c for c in cases if c["case_id"].startswith(f"t02.{slug}.")]
            self.assertEqual({c["role"] for c in group}, set(tpl.ROLES))
            self.assertEqual({c["domain"] for c in group}, {tpl.DOMAINS[route]})

    def test_changed_alias_survives_rollup(self):
        data = capture()
        value = next(r for r in data["reloaded"] if r["id"] == "GET /projects/:id/templates/:type/:name"
                     and r["step"] == "gitignores.Clojure" and r["role"] == "owner")
        value.update(body_ok=False, differences=["body"])
        with self.assertRaises(ValueError):
            replay(data)
        data.update(outcome="difference", unchanged=False)
        _, links = replay(data)
        self.assertEqual(binding.route_gaps(links), {value["id"]: {"reloaded": {
            "t02.templates.project.show.owner": ["reloaded.gitignores.Clojure"]}}})

    def test_strict_scope_and_order(self):
        data = capture()
        for changed in (dict(driver_dirty=True), dict(paired=True), dict(behavioral_passes=1),
                        dict(request_plan_sha256="b"*64), dict(initial=data["initial"][1:]),
                        dict(reloaded=data["reloaded"][::-1]), dict(routes=data["routes"][:-1])):
            with self.assertRaises(ValueError):
                replay(data | changed)
        with self.assertRaises(ValueError):
            replay(data, note_scope=True)

    def test_no_fake_schema_on_failed_status(self):
        req = tpl.detail("gitignores", "Ruby", "owner", True)
        with self.assertRaises(ValueError):
            tpl.project(req, 404, True, [], False, True)
        self.assertEqual(tpl.project(req, 404, True, [], False, None)["differences"], ["status", "body"])
