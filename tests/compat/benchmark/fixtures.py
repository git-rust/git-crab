#!/usr/bin/env python3
"""Generate a synthetic tenant plan or provision it via two supervisor-owned REST clients."""
import argparse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import http.client
import json
from pathlib import Path
import re
import secrets
import sys
from typing import Callable

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tests/compat/db_swap"))
import client  # noqa: E402

PROFILES = {"small": 1, "populated": 21, "capacity": 101}
PAGE = 20
LEVELS = {"guest": 10, "reporter": 20, "developer": 30, "maintainer": 40, "owner": 50}
USERS = ("owner", "outsider", "guest", "reporter", "developer", "maintainer")
ROLES = ("anonymous", "admin", *USERS)
SIDES = ("reference", "candidate")


class FixtureError(Exception):
    """Only fixed diagnostic labels cross the fixture boundary."""


def require(condition, label):
    if not condition:
        raise FixtureError(label)


def checksum(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def plan(seed, profile="small", shard=0):
    require(all(type(i) is int and 0 <= i < 2**32 for i in (seed, shard)), "invalid seed or shard")
    require(profile in PROFILES, "unknown profile")
    key = dict(version=1, ce_version="19.6.2", ce_sha=client.upstream.PIN, seed=seed, profile=profile, shard=shard)
    prefix = "lab" + checksum(key)[:12]
    users = {alias: prefix + alias for alias in USERS}
    groups = {"root": dict(path=prefix, parent=None, visibility="public"),
              "empty": dict(path="empty", parent="root", visibility="private"),
              "division": dict(path="division", parent="root", visibility="private"),
              "team": dict(path="team", parent="division", visibility="private")}
    projects = {"private": dict(namespace="team", visibility="private"),
                "company": dict(namespace="root", visibility="internal"),
                "open": dict(namespace="root", visibility="public"),
                "personal": dict(namespace="owner", visibility="private")}
    access = {}
    for role in ROLES:
        access[role] = dict(open=200, company=404 if role == "anonymous" else 200,
                            private=404 if role in ("anonymous", "outsider") else 200,
                            personal=200 if role in ("admin", "owner") else 404)
    titles = [f"{prefix} · Проверка {i:03d} 🦀" for i in range(1, PROFILES[profile]+1)]
    capacity = json.loads((ROOT / "tools/e8/capacity-v1.json").read_text())
    git = capacity["environment"]["git"] if profile == "capacity" else dict(
        commits=2 if profile == "small" else 21, branches=2, file_bytes=1024)
    require(capacity["environment"]["projects"] == len(projects), "capacity baseline changed")
    return dict(**key, users=users, groups=groups, projects=projects, roles=access, issues=titles,
                grants={role: dict(level=level, scope="team" if role in ("developer", "owner") else "private")
                        for role, level in LEVELS.items()},
                counts=dict(users=len(users), groups=len(groups), projects=len(projects), issues=len(titles)),
                page_size=PAGE, state_checks=["direct", "inherited", "revoked"],
                planned_only=dict(git=git, capacity_source_sha256=checksum(capacity),
                                  relationships=["fork", "shared", "expired", "blocked", "bot", "service"],
                                  content=["large", "binary", "stale_ref", "recreated_path"]))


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


def parse_time(raw):
    require(isinstance(raw, str), "missing creation time")
    try:
        value = datetime.fromisoformat(raw)
    except ValueError:
        raise FixtureError("invalid creation time") from None
    require(value.utcoffset() is not None, "missing time zone")
    return value


class Tenant:
    def __init__(self, origin, side, graph, start):
        self.origin = origin
        self.side = side
        self.graph = graph
        self.start = start
        self.expiry = str(start.date() + timedelta(days=2))
        self.marker = checksum([side, graph["groups"]["root"]["path"]])
        self.tokens = dict(admin=origin.admin, anonymous="")
        self.ids = {family: {} for family in graph["counts"]}
        self.paths = {"owner": graph["users"]["owner"]}
        self.latest_created = start

    def request(self, role, method, path, body=None, *, status=200, shape=dict):
        try:
            current = self.origin.verify()
            require(isinstance(current, Lease) and positive(current.admin_id)
                    and current == self.origin.lease, "lease changed")
            code, _, data = client.request(self.origin.lease.base, self.tokens[role], method, path, body)
        except (OSError, ValueError, http.client.HTTPException):
            raise FixtureError("local REST unavailable") from None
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

    def users(self):
        names = self.graph["users"]
        for role in USERS if self.side == "reference" else reversed(USERS):
            username = names[role]
            user = self.request("admin", "POST", "/users", dict(
                username=username, name=username, email=username+"@example.org",
                password=secrets.token_urlsafe(34), skip_confirmation=True,
                can_create_group=True, projects_limit=20), status=201)
            uid = self.assign("users", role, user)
            require(uid != self.origin.lease.admin_id and user.get("username") == username
                    and user.get("is_admin") is False, "unexpected user")
            created = parse_time(user.get("created_at"))
            require(self.start-timedelta(seconds=5) <= created <= self.start+timedelta(seconds=605),
                    "clock outside fixture window")
            self.latest_created = max(self.latest_created, created)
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
        projects = list(self.graph["projects"].items())
        for alias, item in projects if self.side == "reference" else reversed(projects):
            parent = item["namespace"]
            body = dict(name=alias, path=alias, visibility=item["visibility"], auto_devops_enabled=False,
                        builds_access_level="disabled", initialize_with_readme=False)
            if parent != "owner":
                body["namespace_id"] = groups[parent]
            self.paths[alias] = self.paths[parent] + "/" + alias
            data = self.request("owner", "POST", "/projects", body, status=201)
            self.assign("projects", alias, data)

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

    def issues(self):
        for index, title in enumerate(self.graph["issues"]):
            data = self.request("owner", "POST", self.project+"/issues", {"title": title}, status=201)
            self.assign("issues", index, data)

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
        for role, access in self.graph["roles"].items():
            for alias, expected in access.items():
                pid = self.ids["projects"][alias]
                row = self.request(role, "GET", f"/projects/{pid}", status=expected)
                if expected == 200:
                    require(positive(row.get("id")) and row["id"] == pid
                            and row.get("path_with_namespace") == self.paths[alias]
                            and row.get("visibility") == self.graph["projects"][alias]["visibility"],
                            "wrong project")
        for suffix, scope in (("/members", "private"), ("/members/all", None)):
            rows = self.request("owner", "GET", self.project+suffix, shape=list)
            expected = {self.ids["users"][role]: grant["level"] for role, grant in self.graph["grants"].items()
                        if scope is None or grant["scope"] == scope}
            require(len(rows) == len(expected) and all(isinstance(row, dict) and positive(row.get("id"))
                    and positive(row.get("access_level")) for row in rows)
                    and {row["id"]: row["access_level"] for row in rows} == expected, "membership mismatch")
        remaining = dict(self.ids["issues"])
        order = []
        for page in range(1, (len(remaining)+PAGE-1)//PAGE + 2):
            rows = self.request("owner", "GET", f"{self.project}/issues?per_page={PAGE}&page={page}", shape=list)
            require(len(rows) == min(PAGE, len(remaining)), "pagination boundary")
            for row in rows:
                require(isinstance(row, dict) and positive(row.get("id")), "invalid issue")
                index = next((k for k, ident in remaining.items() if ident == row["id"]), None)
                require(index is not None and row.get("title") == self.graph["issues"][index]
                        and positive(row.get("project_id")) and row["project_id"] == self.ids["projects"]["private"]
                        and isinstance(row.get("author"), dict) and positive(row["author"].get("id"))
                        and row["author"]["id"] == self.ids["users"]["owner"], "wrong issue")
                del remaining[index]
                order.append(index)
        require(not remaining, "incomplete pagination")
        return dict(paths=self.paths, grants=self.graph["grants"], issue_order=order)


def provision(reference, candidate, *, seed, profile="small", shard=0, clock=lambda: datetime.now(timezone.utc)):
    """Provision only freshly leased installations. The supervisor owns all teardown."""
    graph = plan(seed, profile, shard)
    origins = (reference, candidate)
    validate_pair(origins)
    start = clock()
    require(isinstance(start, datetime) and start.utcoffset() is not None, "invalid clock")
    start = start.astimezone(timezone.utc)
    pair = [Tenant(origin, side, graph, start) for origin, side in zip(origins, SIDES, strict=True)]
    for tenant in pair:
        tenant.empty()
    for tenant in pair:
        if tenant.side == "candidate":
            # A second URL can front the first seeded database.
            tenant.empty()
        tenant.users()
        tenant.topology()
        tenant.grants()
        tenant.issues()
    left, right = pair
    require(set(left.tokens.values()).intersection(right.tokens.values()) == {""}, "cross-origin credential")
    observed = [tenant.readback() for tenant in pair]
    require(observed[0] == observed[1], "different logical graphs")
    different = {family: sum(i != right.ids[family][key] for key, i in ids.items())
                 for family, ids in left.ids.items()}
    require(different["users"] and different["projects"], "no physical id variation")
    end = clock()
    require(isinstance(end, datetime) and end.utcoffset() is not None
            and timedelta(0) <= end.astimezone(timezone.utc)-start <= timedelta(minutes=10), "fixture deadline")
    require(max(t.latest_created for t in pair) <= end+timedelta(seconds=5), "clock ahead of completion")
    return dict(graph=graph, plan_sha256=checksum(graph), observed_sha256=checksum(observed[0]),
                different_ids=different, markers={t.side: t.marker for t in pair}, expires_at=left.expiry)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--seed", type=int, required=True)
    cli.add_argument("--shard", type=int, default=0)
    cli.add_argument("--profile", choices=tuple(PROFILES), default="small")
    args = cli.parse_args()
    print(json.dumps(plan(args.seed, args.profile, args.shard), indent=2, sort_keys=True, ensure_ascii=False))
