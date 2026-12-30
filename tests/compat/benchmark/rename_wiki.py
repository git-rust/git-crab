"""R00. Reconcile Wiki uploads, Git bytes and access across a private namespace handoff."""

import ledger
import rename_clients as transport
import rename_data as data

STAGES = {"before": data.OLD, "moved": data.MOVED, "initial.verify": data.FINAL, "restart.verify": data.FINAL}
ROLES = ("reporter", "maintainer", "outsider")
CONTROL = "restart.verify.fork_wiki.fork.owner"
SEARCH_CONTROL = "restart.verify.fork_wiki.search"


def seed(journey):
    ledger.require(journey.prefix == "seed" and "fork_wiki" not in journey.tracked
                   and data.positive(journey.copy) and data.positive(journey.pid) and journey.pid != journey.copy
                   and journey.source_png == data.SOURCE_PNG and data.upload_path(journey.image),
                   "invalid or repeated Wiki setup")
    journey.tracked["fork_wiki"] = None
    page = journey.api("fork_wiki.create", "W06", "wiki", journey.copy, expected=201,
                       data=dict(title="Home", content="R00needle"))
    ledger.require(journey.rows[-1]["status"] == 201 and data.matches(page, dict(slug="Home", content="R00needle"))
                   and data.positive(page.get("wiki_page_meta_id")), "missing fork page")
    upload = journey.api("fork_wiki.attach", "W06", "attach", journey.copy, expected=201,
                         data=transport.attachment(data.FORK_PNG), media="multipart/form-data; boundary=R00BOUND")
    path = upload.get("file_path") if isinstance(upload, dict) else None
    ledger.require(journey.rows[-1]["status"] == 201 and data.upload_path(path) and path != journey.image
                   and data.matches(upload, dict(file_name="image.png", branch="main",
                                    link=dict(url=path, markdown=f"![image]({path})"))), "wrong fork upload")
    expected = dict(slug="Home", wiki_page_meta_id=page["wiki_page_meta_id"], content=f"R00needle\n![image]({path})")
    saved = journey.api("fork_wiki.edit", "W06", "edit", journey.copy, "Home", data=dict(content=expected["content"]))
    ledger.require(journey.rows[-1]["status"] == 200 and data.matches(saved, expected), "wrong fork page")
    journey.tracked["fork_wiki"] = (path, expected)


def schedule(stage):
    index = data.PATHS.index(STAGES[stage])
    for i, path in enumerate(data.PATHS[:index+1]):
        for role in ROLES:
            allowed = role == ("maintainer" if index else "reporter")
            status = 404 if not allowed else (301 if i < index else 200)
            yield f"source.{i}.{role}", path, role, status
    for role in ("owner", *ROLES):
        yield "fork." + role, data.FORK, role, 200 if role == "owner" else 404


def search(journey, label, project, markdown, *, substitute=False):
    target = journey.pid if substitute else project
    hit = journey.one(journey.search_results(label, target, "wiki_blobs", "R00needle"))
    location = data.matches(hit, dict(basename="Home", filename="Home.md", ref="main", startline=1))
    if substitute:
        ledger.require(journey.rows[-1]["status"] == 200 and location and target != project
                       and markdown != journey.markdown
                       and data.matches(hit, dict(project_id=target, path="Home.md", data=journey.markdown+"\n")),
                       "control did not read the source Wiki excerpt")
    journey.check(home=data.matches(hit, dict(project_id=project, path="Home.md")),
                  location=location, excerpt=data.matches(hit, dict(data=markdown+"\n")))


def observe(journey, fault, *, wrong_search=False):
    image, expected = journey.tracked["fork_wiki"]
    switched = wrong_search and f"{journey.prefix}.fork_wiki.search" == SEARCH_CONTROL
    search(journey, "fork_wiki.search", journey.copy, expected["content"], substitute=switched)
    journey.rows[-1]["repository"] = data.FINAL if switched else data.FORK
    page = journey.api("fork_wiki.page", "W06", "home", journey.copy, "Home")
    journey.check(page=data.matches(page, expected))
    clone = journey.client.clone(data.FORK, image)
    journey.record("fork_wiki.git", "W06", "observed")
    journey.check(bytes=data.matches(clone, dict(path=image, sha256=ledger.digest(data.FORK_PNG))))
    current = STAGES[journey.prefix]
    for label, path, actor, status in schedule(journey.prefix):
        substitute = fault and f"{journey.prefix}.fork_wiki.{label}" == CONTROL
        project = current if substitute else path
        attachment = image if project == data.FORK else journey.image
        result = journey.client.request("GET", f"/{project}/-/wikis/{attachment}", actor)
        journey.record("fork_wiki." + label, "W06", result["status"], expected=status, actor=actor)
        journey.rows[-1]["repository"] = project
        location, body = result["location"], result["raw"]
        if status == 200:
            if substitute:
                ledger.require(result["status"] == 200 and body == data.SOURCE_PNG, "wrong control source")
            journey.check(direct=location is None, png=result["type"] == "image/png",
                          bytes=body == (data.FORK_PNG if path == data.FORK else data.SOURCE_PNG))
        else:
            target = f"/{current}/-/wikis/{journey.image}"
            journey.check(location=location in (target, journey.client.base + target) if status == 301 else location is None,
                          hidden=data.FORK_PNG not in body and data.SOURCE_PNG not in body)


def check(rows, fault, *, wrong_search=False):
    ledger.require(not (fault and wrong_search), "multiple Wiki controls")
    expected = [(f"seed.{name}", key, "owner", code, None) for name, key, code in (
        ("wiki", "wiki", 201), ("attach", "attach", 201), ("edit", "edit", 200),
        ("fork_wiki.create", "wiki", 201), ("fork_wiki.attach", "attach", 201), ("fork_wiki.edit", "edit", 200))]
    for stage in STAGES:
        expected.append((stage+".search.wiki_blobs", None, "owner", 200, None))
        expected.extend((f"{stage}.{name}", key, "owner", status, None) for name, key, status in (
            ("wiki", "home", 200), ("image.http", None, 200), ("image.git", None, "observed")))
        expected.append((stage+".fork_wiki.search", None, "owner", 200, data.FORK))
        expected.extend((f"{stage}.{name}", key, "owner", status, None) for name, key, status in (
            ("fork_wiki.page", "home", 200), ("fork_wiki.git", None, "observed")))
        expected.extend((f"{stage}.fork_wiki.{name}", None, actor, status, path)
                        for name, path, actor, status in schedule(stage))
    routes = {data.ROUTES[key] for key in ("wiki", "attach", "edit", "home")}
    probes = [r for r in rows if r["route"] in routes or ".fork_wiki." in r["selector"]
              or r["selector"].endswith((".image.http", ".image.git", ".search.wiki_blobs"))]
    ledger.require(len(probes) == len(expected), "incomplete Wiki schedule")
    for row, (selector, key, actor, status, path) in zip(probes, expected, strict=True):
        differences = []
        if fault and selector == CONTROL:
            differences = ["bytes"]
        if wrong_search and selector == SEARCH_CONTROL:
            differences = ["home", "excerpt"]
        fields = dict(selector=selector, role=actor, domain="W06", route=data.ROUTES[key] if key else None)
        if selector.endswith((".search.wiki_blobs", ".fork_wiki.search")):
            fields["extension"] = "GET /projects/:id/search"
        ledger.require(data.matches(row, fields) and row.get("repository") == (data.FINAL if differences else path)
                       and row.get("expected_status") == (None if status == "observed" else status), "wrong Wiki read")
        if fault or wrong_search:
            ledger.require(row["status"] == status and row["differences"] == differences,
                           "unconfirmed Wiki control")
