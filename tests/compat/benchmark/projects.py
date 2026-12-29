"""W02 private hierarchy. Each mutation is followed by a fresh HTTP read."""

from urllib.parse import quote, urlencode

import ledger

SWITCH = "shared_runners_enabled"
POLICY = "shared_runners_setting"
STRICT = "disabled_and_unoverridable"
SOFT = "disabled_and_overridable"
CI = {"builds_access_level": "disabled", "jobs_enabled": False}
GROUP = "GET /groups/:id"
PROJECT = "GET /projects/:id"
DIRECT = "GET /projects/:id/members/:user_id"
ALL = "GET /projects/:id/members/all/:user_id"
FILTERS = {
    "GET /groups/:id/members",
    "GET /groups/:id/members/all",
    "GET /projects/:id/members",
    "GET /projects/:id/members/all",
}
MEMBER_ROUTES = {
    "GET /groups/:id/members/:user_id",
    "GET /groups/:id/members/all/:user_id",
    "PUT /groups/:id/members/:user_id",
    "PUT /projects/:id/members/:user_id",
    "DELETE /groups/:id/members/:user_id",
    "DELETE /projects/:id/members/:user_id",
}
ACCESS_ROUTES = {
    f"{method} /{kind}/:id/access_requests{suffix}"
    for kind in ("groups", "projects")
    for method, suffix in (("GET", ""), ("POST", ""), ("PUT", "/:user_id/approve"), ("DELETE", "/:user_id"))
}
SHARE_RECIPIENT = "w02-share-recipient"
SHARE_LISTS = {
    "GET /groups/:id/invited_groups",
    "GET /groups/:id/groups/shared",
    "GET /groups/:id/projects/shared",
    "GET /projects/:id/invited_groups",
    "GET /projects/:id/groups",
    "GET /projects/:id/share_locations",
}
SHARE_ROUTES = {
    *SHARE_LISTS,
    "POST /groups/:id/share",
    "DELETE /groups/:id/share/:group_id",
    "POST /projects/:id/share",
    "DELETE /projects/:id/share/:group_id",
    "DELETE /groups/:id/shared_projects/:project_id",
}
ROUTES = {
    *SHARE_ROUTES,
    *ACCESS_ROUTES,
    *MEMBER_ROUTES,
    GROUP,
    PROJECT,
    DIRECT,
    ALL,
    *FILTERS,
    "POST /groups",
    "POST /projects",
    "POST /groups/:id/members",
    "POST /projects/:id/members",
    "PUT /groups/:id",
    "PUT /projects/:id",
}
RUNNERS = "GET /projects/:id/runners"
RUNNER_ROUTES = {RUNNERS, "POST /user/runners", "POST /runners/verify"}
ROOT = "w02-root"
CHILD = ROOT + "/child"
NESTED = CHILD + "/sample"
PERSONAL = "swap-lab/personal"
MEMBERS_SPEC = "spec/requests/api/members_spec.rb"
MEMBER_RULES = {
    "member_identity": (MEMBERS_SPEC, 448, "eq(developer.id)"),
    "member_level": (MEMBERS_SPEC, 456, "eq(Member::DEVELOPER)"),
    "child_effective": (MEMBERS_SPEC, 578, "/members/all/"),
    "child_identity": (MEMBERS_SPEC, 581, "eq(maintainer.id)"),
    "delete_status": (MEMBERS_SPEC, 677, "have_gitlab_http_status(:no_content)"),
    "delete_effect": (MEMBERS_SPEC, 678, "source.members.count }.by(-1)"),
    "grant_floor": (MEMBERS_SPEC, 962, "greater than or equal to Developer inherited membership"),
    "update_status": (MEMBERS_SPEC, 1222, "have_gitlab_http_status(:ok)"),
    "update_level": (MEMBERS_SPEC, 1224, "eq(Member::MAINTAINER)"),
    "invalid_level": (MEMBERS_SPEC, 1291, "access_level: 13"),
    "invalid_status": (MEMBERS_SPEC, 1293, "have_gitlab_http_status(:bad_request)"),
    "direct_scope": ("lib/api/members.rb", 89, "Returns only direct members"),
    "inherited_scope": ("lib/api/members.rb", 112, "Returns direct members and members inherited"),
}
RULES = {
    "group": ("spec/requests/api/groups_spec.rb", 1052, "['shared_runners_setting']"),
    "path": ("spec/requests/api/projects_spec.rb", 3486, "CGI.escape(project.full_path)"),
    "project": ("spec/requests/api/projects_spec.rb", 3422, "['shared_runners_enabled']"),
    "filter": (
        "spec/requests/api/members_spec.rb",
        154,
        "user_ids: [maintainer.id, developer.id, stranger.id]",
    ),
    "inherit": ("spec/requests/api/members_spec.rb", 212, "/members/all"),
    "direct": ("spec/requests/api/members_spec.rb", 469, "Member::MAINTAINER"),
    "default": (
        "spec/services/projects/create_service_spec.rb",
        1374,
        "expected_result_for_project",
    ),
    "explicit": (
        "spec/services/projects/create_service_spec.rb",
        1383,
        "true  | false | false | false",
    ),
    "cascade": (
        "spec/services/groups/update_shared_runners_service_spec.rb",
        69,
        "project.shared_runners_enabled",
    ),
    "deny": (
        "spec/services/projects/update_service_spec.rb",
        495,
        "project.reload.shared_runners_enabled",
    ),
}


def identifier(v):
    return type(v) is int and v > 0


def value(body, key):
    if not isinstance(body, dict) or key not in body:
        return "missing"
    v = body[key]
    if v is None:
        return "null"
    if key == SWITCH and type(v) is bool or key == POLICY and v in ("enabled", STRICT, SOFT):
        return v
    return "invalid"


def target(route, key=None, uid=None, *, runner_type=None):
    ledger.require(route in ROUTES | RUNNER_ROUTES, "unexpected W02 route")
    ledger.require(
        runner_type in ("project_type", "instance_type") if route == RUNNERS else runner_type is None,
        "unexpected W02 runner filter",
    )
    url = route.split()[1]
    if ":id" in url:
        ledger.require(
            identifier(key) or isinstance(key, str) and key and ".." not in key, "bad object"
        )
        url = url.replace(":id", quote(str(key), safe=""))
    if ":user_id" in url:
        ledger.require(identifier(uid), "bad user")
        url = url.replace(":user_id", str(uid))
    if route in SHARE_ROUTES and route.startswith("DELETE "):
        ledger.require(identifier(key) and identifier(uid), "missing share endpoint")
        url = url.replace(":group_id", str(uid)).replace(":project_id", str(uid))
    if route == RUNNERS:
        url += "?" + urlencode(dict(type=runner_type, page=1, per_page=1))
    elif route in SHARE_LISTS:
        params = dict(page=1, per_page=1)
        if route in ("GET /projects/:id/share_locations", "GET /projects/:id/groups"):
            params["search"] = SHARE_RECIPIENT
        if route == "GET /projects/:id/groups":
            params["with_shared"] = "true"
        url += "?" + urlencode(params)
    elif route in FILTERS:
        ledger.require(identifier(uid), "bad user filter")
        url += "?" + urlencode({"user_ids[]": uid, "page": 1, "per_page": 1})
    elif route in ACCESS_ROUTES and route.startswith("GET "):
        url += "?page=1&per_page=1"
    return "/api/v4" + url


def compare(response, status, fields):
    issues = []
    body = response["body"]
    ctype = response["headers"].get("content-type")
    if response["status"] != status:
        issues.append("status")
    if response["transport"] is not True:
        issues.append("transport")
    if status == 204:
        if response.get("empty") is not True or body is not None:
            issues.append("nonempty")
        return issues
    if not isinstance(ctype, str) or ctype.split(";")[0] != "application/json":
        return issues + ["json"]
    if issues:
        return issues
    if isinstance(fields, list):
        if not isinstance(body, list) or len(body) != len(fields):
            issues.append("length")
        elif fields:
            item = body[0]
            if not isinstance(item, dict) or any(
                k not in item or ledger.encode(item[k]) != ledger.encode(v)
                for k, v in fields[0].items()
            ):
                issues.append("member")
        for key, want in {"x-page": "1", "x-per-page": "1", "x-total": str(len(fields))}.items():
            if response["headers"].get(key) != want:
                issues.append(key)
        return issues
    if type(body) is not dict:
        return issues + ["json"]
    if status >= 400:
        error = body.get("message", body.get("error"))
        if not (
            isinstance(error, str)
            and error.strip()
            or isinstance(error, dict)
            and error
            and all(
                isinstance(messages, list)
                and messages
                and all(isinstance(s, str) and s.strip() for s in messages)
                for messages in error.values()
            )
        ):
            issues.append("error")
    issues.extend(
        k for k, v in fields.items() if k not in body or ledger.encode(body[k]) != ledger.encode(v)
    )
    return issues


class Journey:
    def __init__(self, http, ids):
        self.http = http
        self.ids = ids
        self.rows = []
        self.names = set()
        self.objects = {}
        self.member = None

    def send(
        self,
        label,
        route,
        key=None,
        *,
        role="owner",
        uid=None,
        data=None,
        status=200,
        fields=None,
        blocked=False,
        runner_type=None,
    ):
        ledger.require(label not in self.names and route in ROUTES | RUNNER_ROUTES, "unexpected or repeated step")
        self.names.add(label)
        setting = POLICY if "/groups" in route else SWITCH
        row = dict(
            selector=label,
            route=route,
            role=role,
            expected_status=status,
            checked_fields=sorted(fields) if isinstance(fields, dict) else [],
            expected_setting=value(fields, setting),
            addressing="path" if isinstance(key, str) else "id" if key else "collection",
            sent=value(data, setting),
            status="blocked",
            differences=[],
        )
        if route == RUNNERS:
            row["runner_type"] = runner_type
        self.rows.append(row)
        if blocked or ":id" in route and key is None:
            return {}
        answer = self.http(role, route.split()[0], target(route, key, uid, runner_type=runner_type), data)
        body = answer["body"]
        issues = (
            compare(answer, status, fields if fields is not None else {})
            if status is not None
            else []
        )
        row.update(status=answer["status"], differences=issues, observed=value(body, setting))
        if ("/members" in route or route in ACCESS_ROUTES) and isinstance(fields, dict) and "access_level" in fields:
            actual = body.get("access_level") if isinstance(body, dict) else None
            row.update(expected_level=fields["access_level"],
                       actual_level=actual if type(actual) is int and 0 <= actual <= 50 else None)
        if route == RUNNERS and isinstance(body, list):
            row["length"] = len(body)
            if any(isinstance(item, dict) and "token" in item for item in body):
                issues.append("unexpected_token")
            if len(body) == 1 and isinstance(body[0], dict):
                actual = body[0].get("runner_type")
                row["listed_type"] = actual if actual in ("instance_type", "group_type", "project_type") else "unknown"
        if (route in ACCESS_ROUTES or route in SHARE_LISTS) and isinstance(fields, list):
            row.update(length=len(body) if isinstance(body, list) else None, expected_length=len(fields))
        if route in FILTERS:
            total = answer["headers"].get("x-total")
            count = (
                total
                if isinstance(total, str)
                and total.isascii()
                and total.isdigit()
                and len(total) <= 10
                else None
            )
            row.update(
                length=len(body) if isinstance(body, list) else None,
                expected_length=len(fields),
                total=count,
                filter_target="outsider" if uid == self.ids["outsider"] else "reporter",
            )
            if issues:
                row["related_issue"] = 748 if "/groups" in route else 747
        elif setting in issues or issues and row["sent"] != "missing" and status is not None:
            row["related_issue"] = 840 if setting == POLICY else 850
        if label == "strict.deny" and not issues:
            message = body.get("message")
            if not isinstance(message, dict) or set(message) != {SWITCH}:
                issues.append("error-field")
        if status is None or label == "null.readback":
            row.update(review="unconfirmed-null-semantics")
            return {}
        if issues or not isinstance(body, dict):
            return {}
        return body

    def create(self, name, parent=None, switch=None, blocked=False):
        group = name in (ROOT, CHILD)
        kind = "groups" if group else "projects"
        slug = name.rsplit("/", 1)[-1]
        data = dict(name=slug, path=slug, visibility="private")
        fields = dict(visibility="private", path=slug)
        if parent:
            data["parent_id" if group else "namespace_id"] = self.objects.get(parent)
            blocked |= parent not in self.objects
        if group:
            fields.update(full_path=name, parent_id=data.get("parent_id"))
        else:
            fields.update(CI, path_with_namespace=name)
            data.update(
                description="Original",
                builds_access_level="disabled",
                auto_devops_enabled=False,
                default_branch="main",
                initialize_with_readme=False,
            )
            if switch is not None:
                data[SWITCH] = switch
        body = self.send(
            "create." + slug, "POST /" + kind, data=data, status=201, fields=fields, blocked=blocked
        )
        self.binding(name, body, group, switch if switch is not None else True)

    def binding(self, name, body, group, expected):
        row = self.rows[-1]
        if not body:
            if row["status"] == 201 and not row["differences"]:
                row["differences"].append("id")
            return
        key = body.get("id")
        related = [v for n, v in self.objects.items() if (n in (ROOT, CHILD)) == group]
        if not identifier(key) or key in related:
            row["differences"].append("id")
            return
        self.objects[name] = key
        field, want = (POLICY, "enabled") if group else (SWITCH, expected)
        row["expected_setting"] = want
        row["checked_fields"] += ["id", field]
        if value(body, field) != want:
            row["differences"].append(field)
            row["related_issue"] = 840 if group else 850

    def read(
        self, prefix, name, expected, *, role="owner", path=False, description=None, blocked=False
    ):
        group = name in (ROOT, CHILD)
        fields = dict(visibility="private", id=self.objects.get(name))
        if group:
            fields.update(
                full_path=name, parent_id=self.objects.get(ROOT) if name == CHILD else None
            )
        else:
            fields.update(CI, path_with_namespace=name)
        if description is not None:
            fields.update(description=description)
        if expected is not None:
            fields[POLICY if group else SWITCH] = expected
        return self.send(
            prefix,
            GROUP if group else PROJECT,
            name if path else self.objects.get(name),
            role=role,
            fields=fields,
            blocked=blocked or name not in self.objects,
        )

    def members(self, stage, direct):
        uid = self.ids["reporter"]
        project = self.objects.get(NESTED)
        who = dict(id=uid, username="reporter", access_level=40 if direct else 20)
        self.send(
            stage + ".direct",
            DIRECT,
            project,
            uid=uid,
            status=200 if direct else 404,
            fields=who if direct else {},
            blocked=not self.member,
        )
        self.send(stage + ".all", ALL, project, uid=uid, fields=who, blocked=not self.member)

        outsider = self.ids["outsider"]
        parent = dict(id=uid, access_level=20, username="reporter")
        for case, route, key, member, want in (
            ("group.direct", "GET /groups/:id/members", ROOT, uid, [parent]),
            ("group.all", "GET /groups/:id/members/all", CHILD, uid, [parent]),
            ("project.direct", "GET /projects/:id/members", NESTED, outsider, []),
            ("project.all", "GET /projects/:id/members/all", NESTED, uid, [who]),
        ):
            self.send(
                stage + ".filter." + case,
                route,
                self.objects.get(key),
                uid=member,
                fields=want,
                blocked=not self.member,
            )

    def seed(self):
        self.create(ROOT)
        self.create(CHILD, ROOT)
        self.create(NESTED, CHILD)
        self.create(PERSONAL)
        self.read("initial.root", ROOT, "enabled")
        self.read("initial.child", CHILD, "enabled", path=True)
        self.read("initial.nested", NESTED, True, path=True)
        self.read("initial.personal", PERSONAL, True)
        gid = self.objects.get(ROOT)
        pid = self.objects.get(NESTED)
        self.send("denied.group", GROUP, gid, role="outsider", status=404)
        self.send("denied.project", PROJECT, pid, role="outsider", status=404)
        self.send(
            "denied.anonymous", PROJECT, NESTED, role="anonymous", status=404, blocked=pid is None
        )
        uid = self.ids["reporter"]
        self.member = self.send(
            "grant.group",
            "POST /groups/:id/members",
            gid,
            data=dict(user_id=uid, access_level=20),
            status=201,
            fields=dict(id=uid, username="reporter", access_level=20),
        )
        self.members("inherited", False)
        self.read(
            "reporter.read", NESTED, True, role="reporter", path=True, blocked=not self.member
        )
        self.send(
            "reporter.denied",
            "PUT /projects/:id",
            pid,
            data=dict(description="forbidden"),
            role="reporter",
            status=403,
            blocked=not self.member,
        )
        self.read("denied.readback", NESTED, True, description="Original")
        self.member = self.send(
            "grant.project",
            "POST /projects/:id/members",
            pid,
            data=dict(user_id=uid, access_level=40),
            status=201,
            fields=dict(id=uid, username="reporter", access_level=40),
            blocked=not self.member,
        )
        self.members("promoted", True)
        self.send(
            "edit.project",
            "PUT /projects/:id",
            pid,
            data=dict(description="Retained"),
            fields=dict(id=pid, description="Retained"),
        )
        self.read("edit.readback", NESTED, True, description="Retained", path=True)
        self.create(CHILD + "/explicit", CHILD, False)
        self.read("explicit.readback", CHILD + "/explicit", False)
        self.policy()

    def policy(self):
        gid = self.objects.get(ROOT)
        pid = self.objects.get(NESTED)
        strict = self.send(
            "strict.put",
            "PUT /groups/:id",
            gid,
            data={POLICY: STRICT},
            fields={"id": gid, POLICY: STRICT},
        )
        self.read("strict.root", ROOT, STRICT if strict else "enabled")
        self.read("strict.child", CHILD, STRICT if strict else "enabled")
        self.read("strict.nested", NESTED, False if strict else True)
        self.send(
            "strict.deny",
            "PUT /projects/:id",
            pid,
            data={SWITCH: True},
            status=400,
            blocked=not strict,
        )
        self.read("strict.readback", NESTED, False if strict else True, path=True)
        self.send(
            "restore.put",
            "PUT /groups/:id",
            gid,
            data={POLICY: "enabled"},
            fields={"id": gid, POLICY: "enabled"},
            blocked=not strict,
        )
        self.read("restore.readback", NESTED, True, blocked=not strict)
        personal = self.objects.get(PERSONAL)
        self.send(
            "on.put",
            "PUT /projects/:id",
            personal,
            data={SWITCH: True},
            fields={"id": personal, SWITCH: True},
        )
        self.read("on.readback", PERSONAL, True)
        self.send("null.put", "PUT /projects/:id", personal, data={SWITCH: None}, status=None)
        self.read("null.readback", PERSONAL, None)
        self.send(
            "off.put",
            "PUT /projects/:id",
            personal,
            data={SWITCH: False},
            fields={"id": personal, SWITCH: False},
        )
        self.read("off.readback", PERSONAL, False, path=True)

    def verify(self, stage):
        for key, name, expected in (
            ("root", ROOT, "enabled"),
            ("child", CHILD, "enabled"),
            ("nested", NESTED, True),
            ("personal", PERSONAL, False),
        ):
            for mode in ("id", "path"):
                self.read(
                    f"{stage}.{key}.{mode}",
                    name,
                    expected,
                    path=mode == "path",
                    description="Retained" if name == NESTED else None,
                )
        self.members(stage, True)
        self.send(
            stage + ".outsider", PROJECT, self.objects.get(NESTED), role="outsider", status=404
        )


class Membership:
    """A second synthetic actor on the existing W02 hierarchy."""

    def __init__(self, journey, username):
        self.journey = journey
        self.uid = journey.ids["maintainer"]
        self.username = username
        ledger.require(identifier(self.uid) and list(journey.ids.values()).count(self.uid) == 1,
                       "ambiguous membership actor")

    def member(self, level):
        return dict(id=self.uid, username=self.username, access_level=level)

    def verify(self, stage, inherited=None, direct=None):
        j = self.journey
        # The child has no direct grant. An equal project role must stay
        # addressable directly until DELETE, even while the parent supplies it.
        for suffix, name, route, level, path in (
            ("parent", ROOT, "GET /groups/:id/members/:user_id", inherited, False),
            ("child.direct", CHILD, "GET /groups/:id/members/:user_id", None, False),
            ("child.all", CHILD, "GET /groups/:id/members/all/:user_id", inherited, True),
            ("project.direct", NESTED, DIRECT, direct, False),
            ("project.all", NESTED, ALL, direct or inherited, True),
        ):
            j.send(f"{stage}.membership.{suffix}", route,
                   name if path else j.objects.get(name), uid=self.uid,
                   status=404 if level is None else 200,
                   fields={} if level is None else self.member(level),
                   blocked=name not in j.objects)
        for key, mode in ((j.objects.get(NESTED), "id"), (NESTED, "path")):
            visible = inherited is not None or direct is not None
            expected = dict(id=j.objects.get(NESTED), path_with_namespace=NESTED, visibility="private")
            j.send(f"{stage}.membership.access.{mode}", PROJECT, key, role="maintainer",
                   status=200 if visible else 404, fields=expected if visible else {},
                   blocked=NESTED not in j.objects)

    def seed(self):
        j = self.journey
        gid, pid = j.objects.get(ROOT), j.objects.get(NESTED)
        self.verify("before")
        for stage, key, route, group, project in (
            ("reporter", gid, "POST /groups/:id/members", 20, None),
            ("developer", gid, "PUT /groups/:id/members/:user_id", 30, None),
            ("maintainer", pid, "POST /projects/:id/members", 30, 40),
            ("invalid", pid, "PUT /projects/:id/members/:user_id", 30, 40),
            ("lower", pid, "PUT /projects/:id/members/:user_id", 30, 30),
            ("fallback", pid, "DELETE /projects/:id/members/:user_id", 30, None),
            ("revoked", gid, "DELETE /groups/:id/members/:user_id", None, None),
        ):
            method = route.split()[0]
            status = {"POST": 201, "PUT": 200, "DELETE": 204}[method]
            level = group if "/groups" in route else project
            data = None if method == "DELETE" else dict(access_level=level)
            fields = {} if method == "DELETE" else self.member(level)
            if method == "POST":
                data["user_id"] = self.uid
            if stage == "invalid":
                status, fields, data = 400, {}, dict(access_level=13)
            j.send("membership."+stage, route, key, uid=self.uid, data=data,
                   status=status, fields=fields, blocked=not {ROOT, CHILD, NESTED} <= j.objects.keys())
            self.verify(stage, group, project)
