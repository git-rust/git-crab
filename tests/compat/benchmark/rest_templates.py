"""CE built-in project and global template catalogs."""
from datetime import datetime, timezone
from pathlib import PurePosixPath
import subprocess
from urllib.parse import quote, urlencode

import ce_sources
import ledger
import rest
from rest_branches import resource_pagination
from rest_client import resource_exchange as exchange, resource_projection

GROUP = "t02-templates"
PATH = GROUP + "/sample"
MODE = "single_engine_template_catalog"
FIXTURE = "private-template-catalog"
STATE = "global-project-filtered"
GUEST = "template-guest"
ROLES = ("owner", "reporter", "guest", "outsider", "anonymous")
CI = "gitlab_ci_ymls"
LICENSES = "licenses"
SIZES = dict(dockerfiles=18, gitignores=191, gitlab_ci_ymls=71, licenses=46)
# CE filters full paths when listing but bare names when finding a template.
LOOKUP_ONLY = {"Android.latest": "", "OpenTofu.latest": "", "Browser-Performance": "Verify",
               "Browser-Performance.latest": "Verify", "SAST": "Security"}
SOURCES = {
    "dockerfiles": ("vendor/Dockerfile", ".Dockerfile", ("",)),
    "gitignores": ("vendor/gitignore", ".gitignore", ("", "Global")),
    CI: ("lib/gitlab/ci/templates", ".gitlab-ci.yml", ("", "Pages", "Verify", "autodeploy")),
}
INTRO = "# This file is a template, and might need editing before it works on your project.\n"
LICENSE_DIGEST = "cca81494183b00473129e2a81a6bb648075a49d979b1d16d6ac111a14ea25dc5"
ALIASES = {"Clojure": "Leiningen", "Fortran": "C++", "Kotlin": "Java"}
DIGESTS = {
    "dockerfiles": "1d51f4b0107a5c2bbff4f9cae3d7ad43583e417208299e5913305abe06115ca5",
    "gitignores": "1913e025e2251a1f279f6f703ae7edcefc64eae762e044c0b1c5a30bbb0823f6",
    CI: "e3a54b81d1d90f3626d711024afc72552da9b6ed48f572379ab905573b92e1a0",
    LICENSES: "7deea8f9a303ea047b05a54aec57d849c583bfb93e3862dd2bae633196689b63",
}
PINS = {
    "lib/api/api.rb": "1b13fea584069b68fda5768900243ae24387f7678fdc96883d971316fcb703b3",
    "lib/api/helpers.rb": "90ae0bccdbe1117b0d2c15965786c6406f21e5b1b892c3a40931e47575f1a69e",
    "lib/api/project_templates.rb": "58b065dfb4aeca7e9559a43ad7d804f4e84f1357720fbee6327e85a74a86525b",
    "lib/api/templates.rb": "a8b5a31a6908895466cf60c62aaea32603dedad86844877e8b9b1cd01dde7aea",
    "lib/api/entities/template.rb": "7b47945436814f86a3db452b337ff6662fb99c5ae9bb682fb1f0a7370b5e8fab",
    "lib/api/entities/templates_list.rb": "895bc32cb4834afceca4bbb36279600c3601e93088c562e143b808f44d09b226",
    "lib/api/entities/license.rb": "cc133f3d0e089eee4a9173a64b6dff38425d8adbaab4f18c6173b53f2948cea6",
    "lib/api/entities/license_basic.rb": "b3803d9beeb2824334dfdcac272cfec0ac06ce9412590dcfad4557b2bbd94529",
    "lib/gitlab/template/base_template.rb": "1f6153b038e050a9b7b2afd54f85b08849243746a322b93351b796272d57f0c7",
    "lib/gitlab/template/dockerfile_template.rb": "8ff936265e1e156e1afef109116942b2ceb19fdedfa2fb0cc3efa6f97855bc85",
    "lib/gitlab/template/gitignore_template.rb": "7095f1c0561a279ce5263155ca61218fb016b8f383b2aeaa7afa5ef075a4c684",
    "lib/gitlab/template/gitlab_ci_yml_template.rb": "720eef7e343edc83dcb6efdd4f83e5ed6e0bea0d3c7a2342d6bff5f9bd0d963b",
    "lib/gitlab/template/finders/base_template_finder.rb": "aa3203a10b530aca102bc0b019a0184186af65f03d4ec828e1388b47fe8942d3",
    "lib/gitlab/template/finders/global_template_finder.rb": "249030328c739255549d8376910ab7cf32ece977ff4fe68b97222d138b4c5e44",
    "app/finders/template_finder.rb": "f8e7a31c011810d5d0a9b4552def09f144facc9f37331c506ee6012811543c70",
    "app/finders/license_template_finder.rb": "2b7f7735c03c414c7bb7e6f3978a0f2afacbb928fd93fe47c96e0146bbc81eca",
    "app/models/license_template.rb": "e937ccdd9489ba06971d0d806be11ba2358435c24db3008cc418c724ce399336",
    "spec/requests/api/project_templates_spec.rb": "f726419bf17beaddac4988f2ee700d5ee3bfe445486b499c44c4dee982c28620",
    "spec/lib/gitlab/template/gitlab_ci_yml_template_spec.rb": "38d427e91b634aa761bc10d859587aeaf80e57606740dd2862fbd65e5967d813",
    "spec/requests/api/templates_spec.rb": "b2775f89c805cc079ebf69f9afbe8fd7dc20477106894a000e2feb1f4007f7a0",
    "spec/fixtures/api/schemas/public_api/v4/license.json": "56dda65e80f8c9e21802ec14bdd7f5d8a4eae759a7833d53561d9f126e9ebba9",
    "spec/fixtures/api/schemas/public_api/v4/template.json": "a6af04bb2620690e43235fba4410e1d0b471209073896f581a06a17545d167d4",
    "spec/fixtures/api/schemas/public_api/v4/template_list.json": "60995a8cf397ceec41b4a5e45f7451a120489e5515cb8f3d565fbd506d0fa7cc",
}


def files(repo, kind):
    root, suffix, categories = SOURCES[kind]
    tree = subprocess.check_output([*ce_sources.git(repo), "ls-tree", "-r", ledger.CE, "--", root], text=True)
    by_name, aliases = {}, {}
    for line in tree.splitlines():
        details, path = line.split("\t", 1)
        mode, entry, oid = details.split()
        name = PurePosixPath(path)
        if name.name.startswith(".") or not name.name.endswith(suffix):
            continue
        category = str(name.parent.relative_to(root))
        category = "" if category == "." else category
        key = name.name.removesuffix(suffix)
        lookup = kind == CI and LOOKUP_ONLY.get(key) == category
        if not lookup and category not in categories:
            continue
        if kind == CI and (".latest." in path or "Verify/Browser-Performance" in path):
            ledger.require(lookup, "unreviewed CI lookup")
        if mode == "120000":
            # Stay in the pinned Git object database, even for CE's three aliases.
            ledger.require(kind == "gitignores" and not category and key in ALIASES
                           and rest.git_blob(repo, ledger.CE, path) == (ALIASES[key]+suffix).encode(),
                           "unknown template alias")
            aliases[(0, key)] = (0, ALIASES[key])
            continue
        ledger.require(mode in ("100644", "100755") and entry == "blob", "indirect template")
        order = len(categories) + tuple(LOOKUP_ONLY).index(key) if lookup else categories.index(category)
        by_name[(order, key)] = oid
    ledger.require(all(target in by_name for target in aliases.values()), "missing template alias target")
    by_name.update({key: by_name[target] for key, target in aliases.items()})
    entries = {name: by_name[(order, name)] for order, name in sorted(by_name)}
    ledger.require(len(entries) == len(by_name) == SIZES[kind] + (len(LOOKUP_ONLY) if kind == CI else 0), "changed CE template set")
    prefix = "" if kind == "gitignores" else INTRO
    return [dict(name=name, content=prefix + raw.decode()) for name, raw in ce_sources.blobs(repo, entries)]


def check_ce(repo):
    for path, digest in PINS.items():
        ledger.require(ledger.digest(rest.git_blob(repo, ledger.CE, path)) == digest, "changed template contract")
    catalog = {kind: files(repo, kind) for kind in SOURCES}
    ledger.require([r["name"] for r in catalog[CI][SIZES[CI]:]] == list(LOOKUP_ONLY), "missing CI lookup")
    # The Licensee dataset is external to the CE tree. Pin the historical
    # anonymous response separately, without reading the server under test.
    raw = ledger.read_file(ledger.ROOT, "src/v4/templates/licenses.json")
    ledger.require(ledger.digest(raw) == LICENSE_DIGEST, "changed license snapshot")
    catalog[LICENSES] = ledger.decode(raw)
    ledger.require({kind: ledger.digest(ledger.encode(rows)) for kind, rows in catalog.items()} == DIGESTS,
                   "changed CE template catalog")
    return catalog


def route(kind, project, single):
    base = "/projects/:id/templates/:type" if project else "/templates/" + kind
    return "GET " + base + ("/:name" if single else "")


ROUTES = {route(kind, project, single): "templates." + ("project" if project else kind) + (".show" if single else ".list")
          for kind in SIZES for project in (False, True) for single in (False, True)}
DOMAINS = {key: ("W07" if "/templates/gitlab_ci_ymls" in key else "W06") for key in ROUTES}
LICENSE_FILTERS = {"true": 3, "false": 43, "1": 3}
SAMPLES = {"dockerfiles": ("Binary", "Swift"), "gitignores": ("Actionscript", "Clojure", "Fortran", "Kotlin", "macOS"),
           CI: ("Android", *LOOKUP_ONLY), LICENSES: ("mit", "agpl-3.0")}


def per_page(kind):
    return 4 if kind == LICENSES else 17


def status(role, project):
    if not project or role in ("owner", "reporter"):
        return 200
    return 403 if role == "guest" else 404


def listing(kind, role, project, page, popular=None):
    query = {} if popular is None else dict(popular=popular)
    return dict(id=route(kind, project, False), role=role, kind=kind, project=project,
                page=page, step=f"{kind}.{popular or 'all'}.{page}", filters=query, expected=status(role, project))


def detail(kind, name, role, project, *, literal=False):
    code = status(role, project)
    if code == 200 and (name == "Does-Not-Exist" or name == "C++" and not project):
        code = 404
    filters = dict(fullname="Test Group + One", project="A & B") if name in ("mit", "agpl-3.0") else {}
    step = name.replace("++", "PlusPlus") + (".literal" if literal else "")
    return dict(id=route(kind, project, True), role=role, kind=kind, project=project,
                step=kind + "." + step, name=name, filters=filters, expected=code, literal=literal)


def requests(reloaded):
    for role in ROLES:
        for project in (False, True):
            for kind, size in SIZES.items():
                if status(role, project) != 200:
                    yield listing(kind, role, project, 1)
                    yield detail(kind, SAMPLES[kind][0], role, project)
                    continue
                totals = {None: size}
                if kind == LICENSES and not project:
                    totals.update(LICENSE_FILTERS)
                for popular, count in totals.items():
                    for page in range(1, (count-1)//per_page(kind)+3):
                        yield listing(kind, role, project, page, popular)
                for name in (*SAMPLES[kind], "Does-Not-Exist"):
                    yield detail(kind, name, role, project)
                if kind in (CI, "gitignores"):
                    yield detail(kind, "C++", role, project)
                    yield detail(kind, "C++", role, project, literal=True)


def digest():
    return ledger.digest(ledger.encode([PINS, DIGESTS, LOOKUP_ONLY, SOURCES, ALIASES, INTRO, LICENSE_DIGEST, PATH, GUEST,
                                        DOMAINS, SIZES, [per_page(k) for k in SIZES], list(requests(False))]))


def project_key(req, ids):
    return PATH if req["role"] == "reporter" else str(ids["project"])


def target(req, ids):
    path = "/api/v4"
    if req["project"]:
        path += "/projects/" + quote(project_key(req, ids), safe="")
    path += "/templates/" + req["kind"]
    args = req["filters"].copy()
    if "page" in req:
        args.update(page=req["page"], per_page=per_page(req["kind"]))
    else:
        path += "/" + (req["name"] if req["literal"] else quote(req["name"], safe=""))
    return path + ("?" + urlencode(args) if args else "")


def visible(req, catalog):
    kind = req["kind"]
    rows = catalog[kind]
    if kind == LICENSES:
        if req["project"]:
            # TemplateFinder groups licenses by category in first-seen order.
            groups = {}
            for row in rows:
                groups.setdefault(row["popular"], []).append(dict(key=row["key"], name=row["name"]))
            return [item for group in groups.values() for item in group]
        popular = req["filters"].get("popular")
        return [r for r in rows if popular is None or r["popular"] is (popular != "false")]
    return [dict(name=r["name"], key=r["name"]) for r in rows if kind != CI or r["name"] not in LOOKUP_ONLY]


def license_shape(row):
    strings = {"key", "name", "content"}
    optional = {"nickname", "source_url", "html_url", "description"}
    arrays = {"conditions", "permissions", "limitations"}
    return (isinstance(row, dict) and row.keys() == strings | optional | arrays | {"popular"}
            and all(isinstance(row[k], str) for k in strings)
            and all(row[k] is None or isinstance(row[k], str) for k in optional)
            and type(row["popular"]) is bool
            and all(isinstance(row[k], list) and all(isinstance(v, str) for v in row[k]) for k in arrays))


def shape(item, fields):
    return isinstance(item, dict) and item.keys() == fields and all(isinstance(v, str) for v in item.values())


def valid(req, raw, catalog):
    kind = req["kind"]
    try:
        data = ledger.decode(raw)
    except (ValueError, RecursionError):
        return False, False if req["expected"] == 200 else None
    if req["expected"] == 403:
        message = (f"403 Forbidden - Your current role does not have the required permissions to access the "
                   f"{kind} template. Contact your project administrator for assistance.")
        return data == dict(message=message), None
    if req["expected"] == 404:
        if req["project"]:
            what = "Project" if req["role"] in ("outsider", "anonymous") else "Template"
        elif req["name"] == "C++":
            # The global name constraint falls through to the catch-all.
            return data == dict(message="404 Not Found"), None
        else:
            what = "License" if kind == LICENSES else kind.removesuffix("s")
        return data == dict(message=f"404 {what} Not Found"), None
    if "page" in req:
        count = per_page(kind)
        end = req["page"] * count
        expected = visible(req, catalog)[end-count:end]
        licenses = kind == LICENSES and not req["project"]
        schema = isinstance(data, list) and all(license_shape(r) if licenses else shape(r, {"key", "name"}) for r in data)
    elif kind == LICENSES:
        entry = next(r for r in catalog[kind] if r["key"] == req["name"])
        year = str(datetime.now(timezone.utc).year)
        text = entry["content"].replace("[year]", year).replace("<year>", year)
        if "fullname" in req["filters"]:
            name = req["filters"]["fullname"]
            text = text.replace("[fullname]", name).replace("<name of author>", name)
            text = text.replace("<one line to give the program's name and a brief idea of what it does.>",
                                req["filters"]["project"])
        expected, schema = dict(entry, content=text), license_shape(data)
    else:
        expected = next(r for r in catalog[kind] if r["name"] == req["name"])
        schema = shape(data, {"name", "content"})
    return ledger.encode(data) == ledger.encode(expected), schema


def project(req, status, media, headers, body, schema_ok):
    row = resource_projection(req, status, media, headers, body)
    ledger.require(type(schema_ok) is bool if status == req["expected"] == 200 else schema_ok is None,
                   "invalid template schema projection")
    if schema_ok is False:
        row["differences"].append("schema")
    return dict(row, schema_ok=schema_ok)


def pagination(req, headers, base, path, ids, catalog):
    if "page" not in req or req["expected"] != 200:
        return resource_pagination({}, headers, base, path, ids)
    query = req["filters"].copy()
    if "popular" in query:
        query["popular"] = "false" if query["popular"] == "false" else "true"
    if req["project"]:
        query["type"] = req["kind"]
    info = dict(kind="project" if req["project"] else "instance", page=req["page"],
                per_page=per_page(req["kind"]), visible=visible(req, catalog), query=query)
    return resource_pagination(info, headers, base, path, dict(project=project_key(req, ids)))


def read(origin, credentials, _commit, _pid, *, ids, handles):
    catalog = handles["catalog"]
    rows, snapshots = [], []
    for req in requests(False):
        path = target(req, ids)
        code, headers, raw = exchange(origin, credentials[req["role"]], "GET", path, None)
        body, schema = valid(req, raw, catalog)
        media = headers.get("content-type", "").split(";")[0] == "application/json"
        fields = pagination(req, headers, origin.base, path, ids, catalog)
        rows.append(project(req, code, media, fields, body, schema if code == req["expected"] else None))
        snapshots.append([code, headers, ledger.digest(raw)])
    return rows, snapshots
