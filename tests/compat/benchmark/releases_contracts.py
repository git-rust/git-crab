"""W09 REST contracts for a disposable tagged project with no deployment targets."""

import subprocess

import ce_sources
import git_content
import ledger
import oracle

ROOT = "/projects/:id"
RELEASES = ROOT + "/releases"
TAG = RELEASES + "/:tag_name"
LINKS = TAG + "/assets/links"
LINK = LINKS + "/:link_id"
DOWNLOAD = TAG + "/downloads/*direct_asset_path"
LATEST = RELEASES + "/permalink/latest(/)(*suffix_path)"
ENVIRONMENTS = ROOT + "/environments"
ENV = ENVIRONMENTS + "/:environment_id"
V1, V2 = "v1.0", "v2.0"
STAGES = ("initial", "restarted", "updated", "deleted")
ROUTES = {
    # method, route, expected status and RSpec example
    "list": ("GET", RELEASES, 200, 61),
    "paths": ("GET", RELEASES, 200, 124),
    "rendered": ("GET", RELEASES, 200, 134),
    "detail": ("GET", TAG, 200, 405),
    "html": ("GET", TAG, 200, 495),
    "removed": ("GET", TAG, 404, 529),
    "download": ("GET", DOWNLOAD, 302, 670),
    "missing": ("GET", DOWNLOAD, 404, 714),
    "empty": ("GET", LATEST, 404, 760),
    "latest": ("GET", LATEST, 302, 814),
    "suffix": ("GET", LATEST, 302, 867),
    "latest_links": ("GET", LATEST, 302, 867),
    "latest_link": ("GET", LATEST, 302, 867),
    "create": ("POST", RELEASES, 201, 984),
    "deny_create": ("POST", RELEASES, 403, 1143),
    "duplicate": ("POST", RELEASES, 409, 1377),
    "update": ("PUT", TAG, 200, 1592),
    "deny_update": ("PUT", TAG, 403, 1673),
    "delete": ("DELETE", TAG, 200, 1848),
    "deny_delete": ("DELETE", TAG, 403, 1899),
    "links": ("GET", LINKS, 200, 52),
    "link": ("GET", LINK, 200, 144),
    "add": ("POST", LINKS, 201, 254),
    "deny_add": ("POST", LINKS, 403, 346),
    "edit": ("PUT", LINK, 200, 449),
    "deny_edit": ("PUT", LINK, 403, 517),
    "remove": ("DELETE", LINK, 200, 573),
    "deny_remove": ("DELETE", LINK, 403, 648),
    "environments": ("GET", ENVIRONMENTS, 200, 20),
    "new": ("POST", ENVIRONMENTS, 201, 171),
    "rename_description": ("PUT", ENV, 200, 389),
    "active": ("DELETE", ENV, 403, 576),
    "destroy": ("DELETE", ENV, 204, 582),
    "gone": ("DELETE", ENV, 404, 601),
    "stop": ("POST", ENV + "/stop", 200, 742),
    "repeat_stop": ("POST", ENV + "/stop", 200, 780),
    "environment": ("GET", ENV, 200, 873),
}


def catalog(checkout):
    specs, result = {}, {}
    for case, (method, route, status, line) in ROUTES.items():
        family = ("release/links" if route.startswith(LINKS) else
                  "environments" if route.startswith(ENVIRONMENTS) else "releases")
        path = f"spec/requests/api/{family}_spec.rb"
        if path not in specs:
            specs[path] = subprocess.check_output([*ce_sources.git(checkout), "show", ledger.CE + ":" + path])
        content = specs[path]
        if not content.splitlines()[line - 1].strip().startswith((b"it '", b'it "', b"it_behaves_like '403 response'")):
            raise ValueError("unavailable CE selector")
        result[case] = dict(route=method + " " + route, selector=f"{path}#L{line}", expected_status=status,
                            source_sha256=ledger.digest(content))
    return result


def plan():
    rows = []

    def step(case, tag=V2, link=None, updated=False):
        role = "reporter" if case.startswith("deny_") else "owner"
        rows.append(dict(case_id=f"w09.{stage}.{len(rows)}.{case}", stage=stage, role=role,
                         operation=case, tag=tag, link=link, updated=updated))

    def verify(link, updated=False):
        for case in ("paths", "rendered", "detail", "html", "latest", "suffix", "latest_links",
                     "latest_link", "links", "link", "download"):
            step(case, link=link, updated=updated)
        step("detail", V1)

    stage = "initial"
    step("list", None)
    step("empty")
    step("deny_create")
    step("list", None)
    # Reverse chronological insertion differentiates creation order from release order.
    step("create")
    step("create", V1)
    step("duplicate")
    step("deny_update")
    step("deny_delete")
    step("deny_add", link="one")
    step("links")
    step("add", link="one")
    step("deny_edit", link="two")
    step("deny_remove")
    verify("one")
    step("environments", None)
    step("new")
    step("active")
    step("environment")
    step("rename_description", updated=True)
    stage = "restarted"
    verify("one")
    step("environment", updated=True)
    step("environments", updated=True)
    step("update", link="one", updated=True)
    step("edit", link="two")
    step("missing", link="one")
    verify("two", True)
    step("stop", updated=True)
    stage = "updated"
    verify("two", True)
    step("missing", link="one")
    step("environment", "stopped", updated=True)
    step("remove", link="two")
    step("links")
    step("missing", link="two")
    step("add", link="three")
    step("detail", link="three", updated=True)
    step("delete", updated=True)
    step("removed")
    step("latest", V1)
    step("list", V1)
    step("delete", V1)
    step("repeat_stop", updated=True)
    step("environment", "stopped", updated=True)
    step("destroy")
    stage = "deleted"
    step("list", None)
    step("empty")
    step("removed")
    step("removed", V1)
    step("missing", link="three")
    step("environments", None)
    step("gone")
    return rows


def profile():
    for row in plan():
        method = ROUTES[row["operation"]][0]
        kind = "write" if method != "GET" else "read" if row["stage"] == "initial" else "readback"
        yield dict(case_id=row["case_id"], role=row["role"], data_state="private-tags",
                   config="no-deployments", domain="W09", client="rest-v4", driver="contract",
                   legs=list(ledger.LEGS), steps=[dict(id=row["stage"], kind=kind)])


def mappings(catalogue):
    for route in sorted({v["route"] for v in catalogue.values()}):
        rows = [r for r in plan() if catalogue[r["operation"]]["route"] == route]
        yield dict(kind="rest", id=route, domain="W09", fixture="private-tags", clients=["rest-v4"],
                   roles=sorted({r["role"] for r in rows}), data_states=["private-tags"],
                   scenario_ids=[r["case_id"] for r in rows])


def number(value):
    return type(value) is int and value > 0


def release(tag, updated=False):
    revision = " revised" if updated else ""
    return dict(name=tag + revision, description="Notes for " + tag + revision)


def released(tag):
    return "2024-0" + ("1" if tag == V1 else "2") + "-01T00:00:00Z"


class Fixture:
    """Bind generated identities only at creation. Never learn readback from a candidate."""

    def __init__(self, pid, port, first, second):
        self.api = f"/api/v4/projects/{pid}"
        self.origin = f"http://127.0.0.1:{port}"
        self.path = "/benchowner/probe-http/-/"
        self.commits = {V1: first, V2: second}
        self.environment = self.link = None

    def asset(self, variant):
        return dict(name=variant, url=self.origin + "/w09/" + variant + ".bin", link_type="package")

    def suffix(self, op, variant):
        if op == "suffix":
            return "/downloads/files/" + variant + ".bin"
        if op == "latest_links":
            return "/assets/links"
        if op == "latest_link":
            return "/assets/links/" + str(self.link)
        return ""

    def request(self, row):
        op, tag, variant = row["operation"], row["tag"], row["link"]
        method, route, _, _ = ROUTES[op]
        if ((":link_id" in route or op == "latest_link") and not self.link
                or ":environment_id" in route and not self.environment):
            return None
        suffix = route.removeprefix(ROOT).replace(":tag_name", tag or "")
        suffix = suffix.replace(":link_id", str(self.link)).replace(":environment_id", str(self.environment))
        suffix = suffix.replace("(/)(*suffix_path)", self.suffix(op, variant))
        suffix = suffix.replace("*direct_asset_path", "files/" + str(variant) + ".bin")
        if op in ("html", "rendered"):
            suffix += "?include_html_description=true"
        body = None
        if op in ("create", "duplicate", "deny_create"):
            body = dict(tag_name=tag, released_at=released(tag), **release(tag, op != "create"))
        elif op in ("update", "deny_update"):
            body = release(tag, True)
        elif op in ("add", "edit", "deny_add", "deny_edit"):
            body = dict(direct_asset_path="/files/" + variant + ".bin", **self.asset(variant))
        elif op == "new":
            body = dict(name="w09dev", tier="development", description="original")
        elif op == "rename_description":
            body = dict(description="revised")
        return row["role"], method, self.api + suffix, body

    def expected_link(self, variant):
        direct = self.origin + self.path + "releases/" + V2 + "/downloads/files/" + variant + ".bin"
        return dict(id=self.link, direct_asset_url=direct, **self.asset(variant))

    def check_release(self, data, tag, variant, updated, op):
        oid = self.commits[tag]
        expected = dict(tag_name=tag, commit=dict(id=oid), author=dict(username="benchowner"),
                        upcoming_release=False, **release(tag, updated))
        if op in ("paths", "detail", "list", "html", "rendered"):
            expected.update(commit_path=self.path + "commit/" + oid, tag_path=self.path + "tags/" + tag)
        expected["assets"] = dict(count=5 if variant else 4, links=[self.expected_link(variant)] if variant else [])
        diff = git_content.errors(data, expected)
        if not isinstance(data, dict):
            return diff
        try:
            if oracle.timestamp(data.get("released_at"), "")[0] != oracle.timestamp(released(tag), "")[0]:
                diff.append("released_at:value")
        except oracle.Failure:
            diff.append("released_at:timestamp")
        if op in ("html", "rendered"):
            if "description_html" not in data:
                diff.append("description_html:missing")
            elif not isinstance(data["description_html"], str) or expected["description"] not in data["description_html"]:
                diff.append("description_html:content")
        elif data.get("description_html") is not None:
            diff.append("unexpected_html")
        assets = data.get("assets")
        sources = assets.get("sources") if isinstance(assets, dict) else None
        prefix = self.origin + self.path + f"archive/{tag}/probe-http-{tag}."
        if (not isinstance(sources, list) or len(sources) != 4
                or not all(isinstance(s, dict) and isinstance(s.get("format"), str)
                           and s.get("url") == prefix + s["format"] for s in sources)
                or {s["format"] for s in sources} != {"zip", "tar.gz", "tar.bz2", "tar"}):
            diff.append("sources")
        return diff

    def assess(self, row, status, location, data):
        op, tag, variant, updated = (row[k] for k in ("operation", "tag", "link", "updated"))
        if status != ROUTES[op][2]:
            return ["status"]
        if status >= 400:
            return []
        if status == 302:
            target = self.api + "/releases/" + tag + self.suffix(op, variant)
            if op == "download":
                valid = location == self.asset(variant)["url"]
            else:
                valid = location in (target, self.origin + target)
            return [] if valid else ["location"]
        if op in ("add", "new"):
            identity = data.get("id") if isinstance(data, dict) else None
            if not number(identity):
                return ["id"]
            if op == "new":
                self.environment = identity
            elif self.link == identity:
                return ["reused_link"]
            else:
                self.link = identity
        if ROUTES[op][1].startswith(ENVIRONMENTS):
            if op == "destroy":
                return [] if data == b"" else ["body"]
            env = dict(id=self.environment, name="w09dev", tier="development", slug="w09dev",
                       description="revised" if updated else "original", auto_stop_setting="always",
                       state="stopped" if tag == "stopped" or op in ("stop", "repeat_stop") else "available")
            return git_content.errors(data, ([env] if tag else []) if op == "environments" else env)
        if op == "links":
            return git_content.errors(data, [self.expected_link(variant)] if variant else [])
        if op in ("add", "edit", "link", "remove"):
            expected = self.expected_link(variant)
            diff = git_content.errors(data, expected)
            if isinstance(data, dict) and set(data).difference(expected, {"external"}):
                diff.append("unexpected_link_field")
            if isinstance(data, dict) and "external" in data and type(data["external"]) is not bool:
                diff.append("external:type")
            return diff
        if op in ("list", "paths", "rendered"):
            tags = [] if not tag else [V1] if tag == V1 else [V2, V1]
            if not isinstance(data, list) or len(data) != len(tags):
                return ["count"]
            return [str(i) + ":" + err for i, t in enumerate(tags)
                    for err in self.check_release(data[i], t, variant if t == V2 else None,
                                                  updated and t == V2, op)]
        return self.check_release(data, tag, variant, updated, op)


def execute(stage, fixture, request, records):
    for row in plan():
        if row["stage"] != stage:
            continue
        args = fixture.request(row)
        if args is None:
            status, diff, outcome = None, ["missing_identity"], "blocked"
        else:
            status, location, data = request(*args)
            diff = fixture.assess(row, status, location, data)
            outcome = "difference" if diff else "local_match"
        records.append(dict(case_id=row["case_id"], status=status, differences=diff, outcome=outcome))


def complete(records, refs):
    if [r["case_id"] for r in records] != [p["case_id"] for p in plan()] or set(refs) != set(STAGES):
        raise ValueError("incomplete W09 timeline")
    if any(v is not True for v in refs.values()):
        return "difference"
    for r, p in zip(records, plan(), strict=True):
        if r["outcome"] == "blocked" or not number(r["status"]):
            return "blocked"
        if r["outcome"] != "local_match" or r["differences"] or r["status"] != ROUTES[p["operation"]][2]:
            return "difference"
    return "local_match"
