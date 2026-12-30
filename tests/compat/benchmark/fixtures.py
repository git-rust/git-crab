#!/usr/bin/env python3
"""Generate a synthetic tenant plan or provision it via two supervisor-owned REST clients."""
import argparse
import base64
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import http.client
import json
from pathlib import Path
import re
import secrets
import sys
import time
from typing import Callable
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tests/compat/db_swap"))
import client  # noqa: E402

PROFILES = {"small": 1, "populated": 21, "capacity": 101}
PAGE = 20
LEVELS = {"guest": 10, "reporter": 20, "developer": 30, "maintainer": 40, "owner": 50}
USERS = ("owner", "outsider", "guest", "reporter", "developer", "maintainer")
ROLES = ("anonymous", "admin", *USERS)
SIDES = ("reference", "candidate")
RECREATED = "проверка.bin"
RETIRED = "retired"


class FixtureError(Exception):
    """Only fixed diagnostic labels cross the fixture boundary."""


class AccessMismatch(FixtureError):
    """Both installations completed the role probes, but at least one status differed."""

    def __init__(self, graph, access, differences):
        self.graph = graph
        self.access = access
        details = ", ".join("{side} {role} {project} HTTP {status}, expected {expected}".format(**d)
                            for d in differences)
        super().__init__(f"project visibility mismatch ({details})")


def require(condition, label):
    if not condition:
        raise FixtureError(label)


def checksum(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def binary(prefix, path, commit, size):
    seed = f"{prefix}/{path}/{commit}".encode()
    return b"\x00\xff" + hashlib.shake_256(seed).digest(size-2)


def repository_plan(prefix, profile, capacity):
    sizes = capacity["environment"]["git"] if profile == "capacity" else dict(
        commits=3 if profile == "small" else 21, branches=2, file_bytes=1024)
    count = sizes["commits"]
    require(all(type(sizes[k]) is int for k in ("commits", "branches", "file_bytes"))
            and 3 <= count < 100 and 2 <= sizes["branches"] <= count
            and 2 <= sizes["file_bytes"] <= 1024**2, "unsupported repository shape")
    if profile == "capacity":
        require(count == capacity["fixture"]["git_files"]
                and count*sizes["file_bytes"] == capacity["fixture"]["git_initial_bytes"],
                "capacity file baseline changed")

    def version(path, commit, size):
        digest = hashlib.sha256(binary(prefix, path, commit, size)).hexdigest()
        return dict(commit=commit, size=size, sha256=digest)

    original = version(RECREATED, 0, 1024 if profile == "small" else 1024**2)
    files = {RECREATED: version(RECREATED, 2, sizes["file_bytes"])}
    for i in range(1, count):
        path = f"part-{i:03d}.bin"
        files[path] = version(path, i, sizes["file_bytes"])
    tips = {f"point-{i:03d}": i for i in range(sizes["branches"]-1)}
    tips["main"] = count-1
    return dict(**sizes, project="private", tips=tips, stale_ref=RETIRED, files=files,
                recreated_path=RECREATED, original=original,
                titles=[f"{prefix} · История {i:03d}" for i in range(count)])


def plan(seed, profile="small", shard=0):
    require(all(type(i) is int and 0 <= i < 2**32 for i in (seed, shard)), "invalid seed or shard")
    require(profile in PROFILES, "unknown profile")
    key = dict(version=2, ce_version="19.6.2", ce_sha=client.upstream.PIN, seed=seed, profile=profile, shard=shard)
    prefix = "lab" + checksum(key)[:12]
    users = {alias: prefix + alias for alias in USERS}
    groups = {"root": dict(path=prefix, parent=None, visibility="public"),
              "empty": dict(path="empty", parent="root", visibility="private"),
              "division": dict(path="division", parent="root", visibility="private"),
              "team": dict(path="team", parent="division", visibility="private")}
    projects = {"private": dict(namespace="team", visibility="private"),
                "company": dict(namespace="root", visibility="internal"),
                "open": dict(namespace="root", visibility="public"),
                "personal": dict(namespace="owner", visibility="private", fork_of="private")}
    access = {}
    for role in ROLES:
        access[role] = dict(open=200, company=404 if role == "anonymous" else 200,
                            private=404 if role in ("anonymous", "outsider") else 200,
                            personal=200 if role in ("admin", "owner") else 404)
    titles = [f"{prefix} · Проверка {i:03d} 🦀" for i in range(1, PROFILES[profile]+1)]
    capacity = json.loads((ROOT / "tools/e8/capacity-v1.json").read_text())
    require(capacity["environment"]["projects"] == len(projects), "capacity baseline changed")
    return dict(**key, users=users, groups=groups, projects=projects, roles=access, issues=titles,
                grants={role: dict(level=level, scope="team" if role in ("developer", "owner") else "private")
                        for role, level in LEVELS.items()},
                counts=dict(users=len(users), groups=len(groups), projects=len(projects), issues=len(titles)),
                page_size=PAGE, state_checks=["direct", "inherited", "revoked"],
                git=repository_plan(prefix, profile, capacity), capacity_source_sha256=checksum(capacity),
                planned_only=dict(relationships=["fork", "shared", "expired", "blocked", "bot", "service"],
                                  content=["history", "large", "binary", "stale_ref", "recreated_path"]))


@dataclass(frozen=True)
class Lease:
    base: str
    admin_id: int
    owner: str
    database: str
    repositories: str


@dataclass(frozen=True)
class Origin:
    lease: Lease
    verify: Callable[[], Lease] = field(repr=False)
    admin: str = field(repr=False)


def positive(value):
    return type(value) is int and value > 0


def git_oid(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{40}", value) and value != "0"*40


def validate_pair(origins):
    seen = set()
    for origin in origins:
        lease = origin.lease
        match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})", lease.base)
        require(match and 1024 <= int(match[1]) <= 65535, "invalid loopback endpoint")
        require(positive(lease.admin_id) and isinstance(origin.admin, str) and origin.admin, "invalid admin")
        for value in (lease.base, lease.owner, lease.database, lease.repositories):
            require(isinstance(value, str) and value.strip() and value not in seen, "overlapping leases")
            seen.add(value)
    require(origins[0].admin != origins[1].admin, "shared credential")


def parse_time(raw, field="creation"):
    require(isinstance(raw, str), f"missing {field} time")
    try:
        value = datetime.fromisoformat(raw)
    except ValueError:
        raise FixtureError(f"invalid {field} time") from None
    require(value.utcoffset() is not None, "missing time zone")
    return value


class ProvisionWindow:
    """One UTC timeline and one elapsed-time budget shared by both origins."""

    def __init__(self, clock):
        self.clock = clock
        self.started_ns = time.monotonic_ns()
        self.start = self.last = self.utc()
        self.same_day = False

    def utc(self):
        value = self.clock()
        require(isinstance(value, datetime) and value.utcoffset() is not None, "invalid clock")
        return value.astimezone(timezone.utc)

    def sample(self):
        now = self.utc()
        elapsed = time.monotonic_ns() - self.started_ns
        require(now >= self.last, "fixture clock moved backwards")
        require(0 <= elapsed <= 600_000_000_000 and now-self.start <= timedelta(minutes=10), "fixture deadline")
        require(not self.same_day or now.date() == self.start.date(), "UTC date changed")
        self.last = now
        return now


class Tenant:
    def __init__(self, origin, side, graph, window):
        self.origin = origin
        self.side = side
        self.graph = graph
        self.window = window
        self.start = window.start
        self.expiry = str(self.start.date() + timedelta(days=2))
        self.marker = checksum([side, graph["groups"]["root"]["path"]])
        self.tokens = dict(admin=origin.admin, anonymous="")
        self.ids = {family: {} for family in graph["counts"]}
        self.issue_records = {}
        self.commits = []
        self.paths = {"owner": graph["users"]["owner"]}

    def _exchange(self, role, method, path, body=None):
        try:
            current = self.origin.verify()
            require(isinstance(current, Lease) and positive(current.admin_id)
                    and current == self.origin.lease, "lease changed")
            window = self.window
            sent = window.sample() if window is not None else None
            code, _, data = client.request(self.origin.lease.base, self.tokens[role], method, path, body)
            if window is not None:
                self.request_window = sent, window.sample()
        except (OSError, ValueError, http.client.HTTPException):
            raise FixtureError("local REST unavailable") from None
        return code, data

    def request(self, role, method, path, body=None, *, status=200, shape=dict):
        code, data = self._exchange(role, method, path, body)
        resource = path.split("/")[1].split("?")[0]
        require(code == status, f"{self.side} {role} {method} {resource} HTTP {code}, expected {status}")
        require(shape is None or isinstance(data, shape), self.side + " response shape")
        return data

    def assign(self, family, alias, data):
        ident = data.get("id")
        ids = self.ids[family]
        require(positive(ident) and ident not in ids.values(), "invalid or repeated physical id")
        ids[alias] = ident
        return ident

    def empty(self):
        admin = self.request("admin", "GET", "/user")
        require(positive(admin.get("id")) and admin["id"] == self.origin.lease.admin_id
                and admin.get("is_admin") is True, "unexpected admin")
        self.request("admin", "GET", "/groups/" + self.graph["groups"]["root"]["path"], status=404)
        require(not self.request("admin", "GET", "/projects?per_page=1", shape=list), "nonempty lab")

    def creation_window(self):
        sent, received = self.request_window
        return sent-timedelta(seconds=5), received+timedelta(seconds=5)

    def users(self):
        names = self.graph["users"]
        for role in USERS if self.side == "reference" else reversed(USERS):
            username = names[role]
            user = self.request("admin", "POST", "/users", dict(
                username=username, name=username, email=username+"@example.org",
                password=secrets.token_urlsafe(34), skip_confirmation=True,
                can_create_group=True, projects_limit=20), status=201)
            earliest, latest = self.creation_window()
            reported = parse_time(user["created_at"]) if "created_at" in user else None
            if reported is not None:
                require(earliest <= reported <= latest, "clock outside user creation window")
            uid = self.assign("users", role, user)
            require(uid != self.origin.lease.admin_id and user.get("username") == username
                    and user.get("is_admin") is False, "unexpected user")
            token = self.request("admin", "POST", f"/users/{uid}/personal_access_tokens",
                                 dict(name="lab-"+role, expires_at=self.expiry, scopes=["api"]), status=201)
            value = token.get("token")
            require(isinstance(value, str) and value and value not in self.tokens.values(),
                    "missing or repeated token")
            require(token.get("expires_at") == self.expiry, "unexpected expiry")
            self.tokens[role] = value
            actor = self.request(role, "GET", "/user")
            require(positive(actor.get("id")) and actor["id"] == uid
                    and actor.get("username") == username and actor.get("is_admin", False) is False,
                    "swapped credential")
            created = parse_time(actor.get("created_at"))
            require(earliest <= created <= latest, "clock outside user creation window")
            if reported is not None:
                require(reported == created, "creation time mismatch")

    def topology(self):
        groups = self.ids["groups"]
        for alias, item in self.graph["groups"].items():
            parent = item["parent"]
            body = dict(name=item["path"], path=item["path"], visibility=item["visibility"])
            if parent:
                body["parent_id"] = groups[parent]
            else:
                body["description"] = self.marker
            self.paths[alias] = (self.paths[parent]+"/" if parent else "") + item["path"]
            data = self.request("owner", "POST", "/groups", body, status=201)
            self.assign("groups", alias, data)
        projects = self.graph["projects"]
        # Vary every project ID while keeping the parent ahead of its fork.
        for alias in projects if self.side == "reference" else ("open", "private", "personal", "company"):
            item = projects[alias]
            parent = item["namespace"]
            self.paths[alias] = self.paths[parent] + "/" + alias
            if "fork_of" in item:
                self.fork(alias, item)
                continue
            body = dict(name=alias, path=alias, visibility=item["visibility"], auto_devops_enabled=False,
                        builds_access_level="disabled", initialize_with_readme=False, namespace_id=groups[parent])
            data = self.request("owner", "POST", "/projects", body, status=201)
            self.assign("projects", alias, data)
            if alias == self.graph["git"]["project"]:
                self.grants()
                self.seed_repository()

    @property
    def project(self):
        return f"/projects/{self.ids['projects']['private']}"

    def grants(self):
        for role, grant in self.graph["grants"].items():
            if role == "owner":
                continue
            root = self.project if grant["scope"] == "private" else f"/groups/{self.ids['groups']['team']}"
            self.request("owner", "POST", root+"/members",
                         dict(user_id=self.ids["users"][role], access_level=grant["level"]), status=201)
        outsider = self.ids["users"]["outsider"]
        self.request("outsider", "GET", self.project, status=404)
        self.request("owner", "POST", self.project+"/members", dict(user_id=outsider, access_level=10), status=201)
        visible = self.request("outsider", "GET", self.project)
        require(positive(visible.get("id")) and visible["id"] == self.ids["projects"]["private"],
                "grant ineffective")
        self.request("owner", "DELETE", self.project+f"/members/{outsider}", status=204, shape=None)
        self.request("outsider", "GET", self.project, status=404)

    def issue_record(self, index, row):
        require(positive(row.get("id")) and row["id"] == self.ids["issues"][index]
                and positive(row.get("iid")) and row.get("title") == self.graph["issues"][index]
                and row.get("state") == "opened"
                and positive(row.get("project_id")) and row["project_id"] == self.ids["projects"]["private"]
                and isinstance(row.get("author"), dict) and positive(row["author"].get("id"))
                and row["author"]["id"] == self.ids["users"]["owner"], "wrong issue")
        return row["iid"], parse_time(row.get("created_at")), parse_time(row.get("updated_at"), "update")

    def create_issue(self, index, seen):
        title = self.graph["issues"][index]
        data = self.request("owner", "POST", self.project+"/issues", {"title": title}, status=201)
        self.assign("issues", index, data)
        iid, created, updated = self.issue_record(index, data)
        require(iid not in seen, "repeated issue IID")
        earliest, latest = self.creation_window()
        require(earliest <= created <= latest, "clock outside issue creation window")
        require(created <= updated <= latest, "issue update time outside creation window")
        seen.add(iid)
        self.issue_records[index] = iid, created, updated

    def issues(self):
        seen = set()
        for index in range(len(self.graph["issues"])):
            self.create_issue(index, seen)

    def issue_readback(self):
        remaining = {ident: index for index, ident in self.ids["issues"].items()}
        order = []
        previous = None
        for page in range(1, (len(remaining)+PAGE-1)//PAGE + 2):
            rows = self.request("owner", "GET", f"{self.project}/issues?per_page={PAGE}&page={page}", shape=list)
            require(len(rows) == min(PAGE, len(remaining)), "pagination boundary")
            for row in rows:
                require(isinstance(row, dict) and positive(row.get("id")), "invalid issue")
                index = remaining.pop(row["id"], None)
                require(index is not None, "wrong issue")
                expected = self.issue_records[index]
                require(self.issue_record(index, row) == expected, "changed issue in list")
                iid, created, _ = expected
                require(previous is None or created <= previous, "wrong issue order")
                previous = created
                detail = self.request("owner", "GET", f"{self.project}/issues/{iid}")
                require(self.issue_record(index, detail) == expected, "changed issue in detail")
                order.append(index)
        require(not remaining, "incomplete pagination")
        return order

    def seed_repository(self):
        git = self.graph["git"]
        repository = self.project+"/repository"
        prefix = self.graph["groups"]["root"]["path"]
        actions = [[] for _ in git["titles"]]
        for path, version in [(RECREATED, git["original"]), *git["files"].items()]:
            i = version["commit"]
            data = binary(prefix, path, i, version["size"])
            actions[i].append(dict(action="create", file_path=path, encoding="base64",
                                   content=base64.b64encode(data).decode("ascii")))
        actions[1].append(dict(action="delete", file_path=RECREATED))
        for title, batch in zip(git["titles"], actions, strict=True):
            body = dict(branch="main", commit_message=title, actions=batch)
            row = self.request("owner", "POST", repository+"/commits", body, status=201)
            oid = row.get("id")
            require(git_oid(oid) and oid not in self.commits, "invalid or repeated commit id")
            self.commits.append(oid)

        for name, index in git["tips"].items():
            if name != "main":
                body = dict(branch=name, ref=self.commits[index])
                self.request("owner", "POST", repository+"/branches", body, status=201)

    def fork(self, alias, item):
        source = item["fork_of"]
        parent = self.ids["projects"][source]
        body = dict(name=alias, path=alias, visibility=item["visibility"])
        row = self.request("owner", "POST", f"/projects/{parent}/fork", body, status=201)
        pid = self.assign("projects", alias, row)
        for attempt in range(60):
            if attempt:
                time.sleep(1)
            fork = self.request("owner", "GET", f"/projects/{pid}")
            require(positive(fork.get("id")) and fork["id"] == pid
                    and fork.get("path_with_namespace") == self.paths[alias], "wrong fork")
            state = fork.get("import_status")
            if state == "finished":
                break
            require(state in ("scheduled", "started"), "fork import failed")
        else:
            raise FixtureError("fork import timeout")
        upstream = fork.get("forked_from_project")
        require(isinstance(upstream, dict) and positive(upstream.get("id")) and upstream["id"] == parent
                and upstream.get("path_with_namespace") == self.paths[source], "wrong fork parent")

        branches = self.project+"/repository/branches"
        self.request("owner", "POST", branches, dict(branch=RETIRED, ref=self.commits[0]), status=201)
        path = branches+"/"+RETIRED
        branch = self.request("reporter", "GET", path)
        require(branch.get("name") == RETIRED and isinstance(branch.get("commit"), dict)
                and branch["commit"].get("id") == self.commits[0], "temporary branch mismatch")
        self.request("owner", "GET", f"/projects/{pid}/repository/branches/{RETIRED}", status=404)
        self.request("owner", "DELETE", path, status=204, shape=None)

    def verify_file(self, get, path, ref, tip, version):
        row = get(f"/files/{quote(path)}?ref={ref}")
        require(row.get("file_path") == path and row.get("ref") == ref
                and row.get("commit_id") == tip and git_oid(row.get("blob_id"))
                and row.get("last_commit_id") == self.commits[version["commit"]], "wrong repository file")
        require(row.get("encoding") == "base64" and isinstance(row.get("content"), str),
                "missing file content")
        try:
            data = base64.b64decode(row["content"], validate=True)
        except ValueError:
            raise FixtureError("invalid file content") from None
        digest = hashlib.sha256(data).hexdigest()
        require(positive(row.get("size")) and row["size"] == len(data) == version["size"]
                and row.get("content_sha256") == digest == version["sha256"], "wrong file content")
        return row["blob_id"], digest

    def repository_readback(self, alias, reader, denied):
        git = self.graph["git"]
        repository = f"/projects/{self.ids['projects'][alias]}/repository"

        def get(suffix, **options):
            return self.request(reader, "GET", repository+suffix, **options)

        self.request(denied, "GET", f"{repository}/files/{quote(RECREATED)}?ref=main", status=404)
        history = get("/commits?ref_name=main&per_page=100", shape=list)
        require(len(history) == len(self.commits), "wrong history length")
        for i, row in enumerate(reversed(history)):
            parents = [self.commits[i-1]] if i else []
            require(isinstance(row, dict) and row.get("id") == self.commits[i]
                    and row.get("title") == git["titles"][i]
                    and row.get("parent_ids") == parents, "wrong history")

        get("/branches/"+RETIRED, status=404)
        get(f"/files/{quote(RECREATED)}?ref={RETIRED}", status=404)
        rows = get("/branches?per_page=100", shape=list)
        tips = {}
        for row in rows:
            require(isinstance(row, dict) and isinstance(row.get("name"), str)
                    and row["name"] not in tips and isinstance(row.get("commit"), dict)
                    and row["commit"].get("id") in self.commits, "invalid branch")
            tips[row["name"]] = self.commits.index(row["commit"]["id"])
        require(tips == git["tips"], "wrong branch tips")

        old_blob, original = self.verify_file(get, RECREATED, self.commits[0], self.commits[0], git["original"])
        get(f"/files/{quote(RECREATED)}?ref={self.commits[1]}", status=404)
        tree = get("/tree?ref=main&per_page=100", shape=list)
        require(len(tree) == len(git["files"]), "wrong tree size")
        files = {}
        blobs = {old_blob}
        for row in tree:
            require(isinstance(row, dict) and row.get("type") == "blob" and isinstance(row.get("path"), str)
                    and row["path"] in git["files"] and row["path"] not in files, "invalid tree entry")
            path = row["path"]
            blob, files[path] = self.verify_file(get, path, "main", self.commits[-1], git["files"][path])
            require(row.get("id") == blob and blob not in blobs, "wrong blob identity")
            blobs.add(blob)
        return dict(titles=[row["title"] for row in reversed(history)], tips=tips, original=original, files=files)

    def project_access(self, roles=None):
        observed = {}
        for role, access in (self.graph["roles"] if roles is None else roles).items():
            observed[role] = {}
            for alias, expected in access.items():
                pid = self.ids["projects"][alias]
                code, row = self._exchange(role, "GET", f"/projects/{pid}")
                observed[role][alias] = code
                if code != expected:
                    continue
                require(isinstance(row, dict), self.side + " response shape")
                if expected == 200:
                    require(positive(row.get("id")) and row["id"] == pid
                            and row.get("path_with_namespace") == self.paths[alias]
                            and row.get("visibility") == self.graph["projects"][alias]["visibility"],
                            "wrong project")
        return observed

    def check_members(self, alias, *, inherited):
        path = f"/projects/{self.ids['projects'][alias]}/members"
        rows = self.request("owner", "GET", path + ("/all" if inherited else ""), shape=list)
        grants = self.graph["grants"]
        if alias == "personal":
            expected = {self.ids["users"]["owner"]: grants["owner"]["level"]}
        else:
            expected = {self.ids["users"][role]: grant["level"] for role, grant in grants.items()
                        if inherited or grant["scope"] == alias}
        require(len(rows) == len(expected) and all(isinstance(row, dict) and positive(row.get("id"))
                and positive(row.get("access_level")) for row in rows)
                and {row["id"]: row["access_level"] for row in rows} == expected, "membership mismatch")

    def readback(self):
        groups = self.ids["groups"]
        for alias, gid in groups.items():
            group = self.request("owner", "GET", f"/groups/{gid}")
            require(positive(group.get("id")) and group["id"] == gid and group.get("full_path") == self.paths[alias]
                    and group.get("visibility") == self.graph["groups"][alias]["visibility"], "wrong namespace")
            if alias == "root":
                require(group.get("description") == self.marker, "origin marker mismatch")
        require(self.request("owner", "GET", f"/groups/{groups['empty']}/projects", shape=list) == [],
                "nonempty namespace")
        self.check_members("private", inherited=False)
        self.check_members("private", inherited=True)
        order = self.issue_readback()
        git = self.repository_readback("private", "reporter", "outsider")
        require(git == self.repository_readback("personal", "owner", "reporter"), "fork contents differ")
        return dict(paths=self.paths, grants=self.graph["grants"], issue_order=order, git=git)


def access_differences(graph, access):
    """Compare every status to the plan, even when both origins return the same denial."""
    require(isinstance(access, dict) and access.keys() == set(SIDES), "wrong access origins")
    differences = []
    for side in SIDES:
        roles = access[side]
        require(isinstance(roles, dict) and roles.keys() == graph["roles"].keys(), "wrong access roles")
        for role, projects in graph["roles"].items():
            statuses = roles[role]
            require(isinstance(statuses, dict) and statuses.keys() == projects.keys(), "wrong access projects")
            for alias, expected in projects.items():
                status = statuses[alias]
                require(type(status) is int and 200 <= status <= 599, "invalid project status")
                if status != expected:
                    differences.append(dict(side=side, role=role, project=alias, status=status, expected=expected))
    return differences


def provision(reference, candidate, *, seed, profile="small", shard=0, clock=lambda: datetime.now(timezone.utc),
              after_access=None):
    """Provision only freshly leased installations. The supervisor owns all teardown."""
    graph = plan(seed, profile, shard)
    origins = (reference, candidate)
    validate_pair(origins)
    window = ProvisionWindow(clock)
    pair = [Tenant(origin, side, graph, window) for origin, side in zip(origins, SIDES, strict=True)]
    for tenant in pair:
        tenant.empty()
    for tenant in pair:
        if tenant.side == "candidate":
            # A second URL can front the first seeded database.
            tenant.empty()
        tenant.users()
        tenant.topology()
        tenant.issues()
    left, right = pair
    require(set(left.tokens.values()).intersection(right.tokens.values()) == {""}, "cross-origin credential")
    observed = [tenant.readback() for tenant in pair]
    require(observed[0] == observed[1], "different logical graphs")
    different = {family: sum(i != right.ids[family][key] for key, i in ids.items())
                 for family, ids in left.ids.items()}
    require(different["users"] and different["projects"], "no physical id variation")
    access = {tenant.side: tenant.project_access() for tenant in pair}
    if after_access is not None:
        after_access(pair)
    window.sample()
    # Checkpoint verification can reuse these tenants after provisioning has finished.
    for tenant in pair:
        tenant.window = None
    differences = access_differences(graph, access)
    if differences:
        raise AccessMismatch(graph, access, differences)
    return dict(graph=graph, access=access, plan_sha256=checksum(graph), observed_sha256=checksum(observed[0]),
                repository_sha256=checksum(observed[0]["git"]),
                different_ids=different, markers={t.side: t.marker for t in pair}, expires_at=left.expiry)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--seed", type=int, required=True)
    cli.add_argument("--shard", type=int, default=0)
    cli.add_argument("--profile", choices=tuple(PROFILES), default="small")
    args = cli.parse_args()
    print(json.dumps(plan(args.seed, args.profile, args.shard), indent=2, sort_keys=True, ensure_ascii=False))
