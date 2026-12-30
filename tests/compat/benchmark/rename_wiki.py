"""R00. Reconcile Wiki uploads, Git bytes and access across a private namespace handoff."""

import ledger
import rename_clients as transport
import rename_data as data
from rename_reclaim import POST

STAGES = {"before": data.OLD, "moved": data.MOVED, "initial.verify": data.FINAL, "restart.verify": data.FINAL}
ROLES = ("reporter", "maintainer", "outsider")
CONTROL = "restart.verify.fork_wiki.fork.owner"
SEARCH_CONTROL = "restart.verify.fork_wiki.search"
CLAIM_CONTROL = "reclaimed.restart.claim_wiki.replacement.owner"
PROJECTS = {"source": data.FINAL, "fork": data.FORK, "replacement": data.OLD}
IMAGES = {"source": data.SOURCE_PNG, "fork": data.FORK_PNG, "replacement": data.REPLACEMENT_PNG}


def seed(journey):
    ledger.require(journey.prefix == "seed" and "fork_wiki" not in journey.tracked
                   and data.positive(journey.copy) and data.positive(journey.pid) and journey.pid != journey.copy
                   and journey.source_png == data.SOURCE_PNG and data.upload_path(journey.image),
                   "invalid or repeated Wiki setup")
    write(journey, "fork_wiki", journey.copy, data.FORK_PNG, {journey.image})


def claim(journey):
    replacement = journey.tracked.get("replacement")
    ids = (journey.pid, journey.copy, replacement)
    ledger.require(journey.prefix == "handoff" and "claim_wiki" not in journey.tracked
                   and all(data.positive(i) for i in ids) and len(set(ids)) == 3 and journey.tracked.get("fork_wiki"),
                   "invalid or repeated Wiki claim")
    write(journey, "claim_wiki", replacement, data.REPLACEMENT_PNG, {journey.image, journey.tracked["fork_wiki"][0]})


def write(journey, label, project, png, previous):
    journey.tracked[label] = None
    page = journey.api(label+".create", "W06", "wiki", project, expected=201,
                       data=dict(title="Home", content="R00needle"))
    ledger.require(journey.rows[-1]["status"] == 201 and data.matches(page, dict(slug="Home", content="R00needle"))
                   and data.positive(page.get("wiki_page_meta_id")), "missing Wiki page")
    upload = journey.api(label+".attach", "W06", "attach", project, expected=201,
                         data=transport.attachment(png), media="multipart/form-data; boundary=R00BOUND")
    path = upload.get("file_path") if isinstance(upload, dict) else None
    ledger.require(journey.rows[-1]["status"] == 201 and data.upload_path(path) and path not in previous
                   and data.matches(upload, dict(file_name="image.png", branch="main",
                                    link=dict(url=path, markdown=f"![image]({path})"))), "wrong Wiki upload")
    expected = dict(slug="Home", wiki_page_meta_id=page["wiki_page_meta_id"], content=f"R00needle\n![image]({path})")
    saved = journey.api(label+".edit", "W06", "edit", project, "Home", data=dict(content=expected["content"]))
    ledger.require(journey.rows[-1]["status"] == 200 and data.matches(saved, expected), "wrong Wiki page")
    journey.tracked[label] = (path, expected)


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


def claim_images():
    for name, path in PROJECTS.items():
        for role in ("owner", *ROLES):
            allowed = role == "owner" or (name, role) in (("source", "maintainer"), ("replacement", "reporter"))
            yield name, path, role, 200 if allowed else 404
    for role in ("owner", *ROLES):
        yield "moved", data.MOVED, role, 301 if role in ("owner", "maintainer") else 404
        yield "stale", data.OLD, role, 404


def observe_claim(journey, fault):
    ledger.require(journey.prefix in POST and journey.tracked.get("claim_wiki"), "unconfirmed Wiki claim")
    ids = dict(source=journey.pid, fork=journey.copy, replacement=journey.tracked["replacement"])
    pages = dict(source=(journey.image, dict(slug="Home", content=journey.markdown)),
                 fork=journey.tracked["fork_wiki"], replacement=journey.tracked["claim_wiki"])
    for name, path in PROJECTS.items():
        label = "claim_wiki." + name
        image, expected = pages[name]
        page = journey.api(label+".page", "W06", "home", ids[name], "Home")
        journey.check(page=data.matches(page, expected))
        search(journey, label+".search", ids[name], expected["content"])
        clone = journey.client.clone(path, image)
        journey.record(label+".git", "W06", "observed")
        journey.rows[-1]["repository"] = path
        journey.check(bytes=data.matches(clone, dict(path=image, sha256=ledger.digest(IMAGES[name]))))
    for name, path, actor, status in claim_images():
        label = f"claim_wiki.{name}.{actor}"
        switched = fault and f"{journey.prefix}.{label}" == CLAIM_CONTROL
        project = data.FINAL if switched else path
        # Both historical links keep the source upload suffix. Only the
        # intermediate alias should still redirect after path reuse.
        attachment = journey.image if switched or name in ("stale", "moved") else pages[name][0]
        result = journey.client.request("GET", f"/{project}/-/wikis/{attachment}", actor)
        journey.record(label, "W06", result["status"], expected=status, actor=actor)
        journey.rows[-1]["repository"] = project
        location, raw = result["location"], result["raw"]
        if status == 200:
            png = result["type"] == "image/png"
            if switched:
                ledger.require(result["status"] == 200 and location is None and png and raw == data.SOURCE_PNG,
                               "wrong replacement control source")
            journey.check(direct=location is None, png=png, bytes=raw == IMAGES[name])
        else:
            target = f"/{data.FINAL}/-/wikis/{journey.image}"
            journey.check(location=location in (target, journey.client.base+target) if status == 301 else location is None,
                          hidden=result["type"] != "image/png" and b"\x89PNG\r\n\x1a\n" not in raw)


def claim_schedule():
    for verb, key, status in (("create", "wiki", 201), ("attach", "attach", 201), ("edit", "edit", 200)):
        yield "handoff.claim_wiki."+verb, key, "owner", status, None
    for stage in POST:
        for name, path in PROJECTS.items():
            label = f"{stage}.claim_wiki.{name}"
            yield label+".page", "home", "owner", 200, None
            yield label+".search", None, "owner", 200, None
            yield label+".git", None, "owner", "observed", path
        for name, path, actor, status in claim_images():
            yield f"{stage}.claim_wiki.{name}.{actor}", None, actor, status, path


def check(rows, fault, *, wrong_search=False, reclaimed=False, wrong_image=False):
    ledger.require(sum((fault, wrong_search, wrong_image)) <= 1 and (reclaimed or not wrong_image),
                   "invalid Wiki control")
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
    if reclaimed:
        expected.extend(claim_schedule())
    routes = {data.ROUTES[key] for key in ("wiki", "attach", "edit", "home")}
    probes = [r for r in rows if r["route"] in routes or ".fork_wiki." in r["selector"] or ".claim_wiki." in r["selector"]
              or r["selector"].endswith((".image.http", ".image.git", ".search.wiki_blobs"))]
    ledger.require(len(probes) == len(expected), "incomplete Wiki schedule")
    history = {}
    drift = []
    for row, (selector, key, actor, status, path) in zip(probes, expected, strict=True):
        differences = []
        if (fault and selector == CONTROL) or (wrong_image and selector == CLAIM_CONTROL):
            differences = ["bytes"]
        if wrong_search and selector == SEARCH_CONTROL:
            differences = ["home", "excerpt"]
        fields = dict(selector=selector, role=actor, domain="W06", route=data.ROUTES[key] if key else None)
        if selector.endswith((".search.wiki_blobs", ".search")):
            fields["extension"] = "GET /projects/:id/search"
        ledger.require(data.matches(row, fields) and row.get("repository") == (data.FINAL if differences else path)
                       and row.get("expected_status") == (None if status == "observed" else status)
                       and isinstance(row["differences"], list)
                       and (row["status"] == "observed" if status == "observed" else
                            type(row["status"]) is int and 100 <= row["status"] <= 599)
                       and ("status" in row["differences"]) == (row["status"] != status), "wrong Wiki read")
        if fault or wrong_search or wrong_image:
            ledger.require(row["status"] == status and row["differences"] == differences,
                           "unconfirmed Wiki control")
        if selector.startswith("reclaimed."):
            _, stage, label = selector.split(".", 2)
            observed = ledger.encode({k: v for k, v in row.items() if k != "selector"})
            if stage == "initial":
                history[label] = observed
            elif history[label] != observed:
                drift.append(label)
    return drift
