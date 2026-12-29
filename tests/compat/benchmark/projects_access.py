"""Optional W02 queues on two disposable public objects, accessed on loopback only."""

import ledger
import projects as p

SPEC = "spec/requests/api/access_requests_spec.rb"
RULES = {
    "project_queue_contract": (SPEC, 282, "access_requests', 'project'"),
    "group_queue_contract": (SPEC, 286, "access_requests', 'group'"),
    "public_project": (SPEC, 12, "create(:project, :public"),
    "public_group": (SPEC, 20, "create(:group, :public)"),
    "private_queue": (SPEC, 29, "a 404 response when source is private"),
    "nonmember_queue": (SPEC, 40, "have_gitlab_http_status(:forbidden)"),
    "authorized_queue": (SPEC, 50, "have_gitlab_http_status(:ok)"),
    "queue_headers": (SPEC, 51, "include_pagination_headers"),
    "queue_length": (SPEC, 53, "json_response.size).to eq(1)"),
    "member_request": (SPEC, 79, "have_gitlab_http_status(:forbidden)"),
    "duplicate_request": (SPEC, 91, "have_gitlab_http_status(:bad_request)"),
    "request_created": (SPEC, 115, "have_gitlab_http_status(:created)"),
    "request_identity": (SPEC, 119, "eq(stranger.id)"),
    "request_username": (SPEC, 121, "eq(stranger.username)"),
    "request_state": (SPEC, 122, "eq(stranger.state)"),
    "request_timestamp": (SPEC, 127, "['requested_at']).to be_present"),
    "grant_input": (SPEC, 162, "access_level: Member::MAINTAINER"),
    "grant_created": (SPEC, 164, "have_gitlab_http_status(:created)"),
    "grant_identity": (SPEC, 167, "eq(access_requester.id)"),
    "grant_level": (SPEC, 175, "eq(Member::MAINTAINER)"),
    "missing_grant": (SPEC, 189, "have_gitlab_http_status(:not_found)"),
    "request_removed": (SPEC, 238, "have_gitlab_http_status(:no_content)"),
    "missing_removal": (SPEC, 274, "have_gitlab_http_status(:not_found)"),
}
PRIVATE = {"groups": p.ROOT, "projects": p.NESTED}
REJECT = "outsider"
APPROVE = "maintainer"


def queue(kind):
    return f"/{kind}/:id/access_requests"


class Requests:
    """Fixture account names are stable. Both applicants start outside these objects."""

    def __init__(self, journey, names):
        self.j = journey
        self.names = names
        self.keys = {}
        self.granted = {}
        for role in (REJECT, APPROVE):
            uid = self.j.ids[role]
            ledger.require(
                p.identifier(uid) and list(self.j.ids.values()).count(uid) == 1,
                "ambiguous request actor",
            )

    def can_decline(self, path):
        return any(
            path
            == p.target("DELETE " + queue(kind) + "/:user_id", key, self.j.ids[REJECT])
            for kind, key in self.keys.items()
        )

    def create(self, kind, prefix):
        slug = "w02-public-" + kind
        data = dict(name=slug, path=slug, visibility="public")
        fields = dict(path=slug, visibility="public")
        group = kind == "groups"
        if group:
            fields.update(full_path=slug, parent_id=None)
        else:
            fields.update(p.CI, path_with_namespace=self.names["owner"] + "/" + slug)
            data.update(
                builds_access_level="disabled",
                auto_devops_enabled=False,
                default_branch="main",
                initialize_with_readme=False,
            )
        body = self.j.send(
            prefix + ".create", "POST /" + kind, status=201, data=data, fields=fields
        )
        if not body:
            return
        key = body.get("id")
        prior = {
            v for n, v in self.j.objects.items() if (n in (p.ROOT, p.CHILD)) == group
        }
        if not p.identifier(key) or key in prior:
            self.j.rows[-1]["differences"].append("id")
        elif body.get("request_access_enabled") is False:
            self.j.rows[-1]["differences"].append("request_access_enabled")
        elif self.readable(kind, prefix, key):
            self.keys[kind] = key

    def readable(self, kind, prefix, key):
        results = []
        for role in (REJECT, APPROVE):
            source = self.j.send(
                prefix + ".source." + role,
                f"GET /{kind}/:id",
                key,
                role=role,
                fields=dict(id=key, path="w02-public-" + kind, visibility="public"),
            )
            if key is not None:
                self.j.rows[-1]["public_source"] = bool(source)
            results.append(bool(source))
        return all(results)

    def actor(self, role):
        return dict(id=self.j.ids[role], username=self.names[role], state="active")

    def member(self, kind, prefix, role, granted=False):
        self.j.send(
            prefix + "." + role,
            f"GET /{kind}/:id/members/:user_id",
            self.keys.get(kind),
            uid=self.j.ids[role],
            status=200 if granted else 404,
            fields=dict(self.actor(role), access_level=40) if granted else {},
        )

    def decision(self, kind, prefix, role, *, missing=False, blocked=False):
        approve = role == APPROVE
        route = ("PUT " if approve else "DELETE ") + queue(kind) + "/:user_id"
        self.j.send(
            prefix + (".approve" if approve else ".decline"),
            route + ("/approve" if approve else ""),
            self.keys.get(kind),
            uid=self.j.ids[role],
            status=404 if missing else 201 if approve else 204,
            data={"access_level": 40} if approve else None,
            fields=dict(self.actor(role), access_level=40)
            if approve and not missing
            else {},
            blocked=blocked,
        )
        return self.ok()

    def ok(self):
        row = self.j.rows[-1]
        return row["status"] != "blocked" and not row["differences"]

    def apply(self, kind, prefix, role, *, blocked=False):
        key = self.keys.get(kind)
        details = self.actor(role)
        post = "POST " + queue(kind)
        get = "GET " + queue(kind)
        submission = self.j.send(
            prefix + ".submit",
            post,
            key,
            role=role,
            data={},
            status=201,
            fields=details,
            blocked=blocked,
        )
        if submission:
            timestamp = submission.get("requested_at")
            row = self.j.rows[-1]
            row["checked_fields"].append("requested_at")
            if not isinstance(timestamp, str) or not timestamp.strip():
                row["differences"].append("requested_at")
            details["requested_at"] = timestamp
        submitted = self.ok()
        self.j.send(
            prefix + ".duplicate",
            post,
            key,
            role=role,
            data={},
            status=400,
            blocked=not submitted,
        )
        self.j.send(
            prefix + ".restricted",
            get,
            key,
            role=role,
            status=403,
            blocked=not submitted,
        )
        self.j.send(
            prefix + ".pending", get, key, fields=[details], blocked=not submitted
        )
        approved = (
            self.decision(kind, prefix, role, blocked=not self.ok()) and role == APPROVE
        )
        self.member(kind, prefix + ".direct", role, approved)
        self.j.send(prefix + ".empty", get, key, fields=[])
        return approved

    def seed(self):
        for kind in PRIVATE:
            prefix = "requests." + kind
            self.create(kind, prefix)
            key = self.keys.get(kind)
            self.j.send(prefix + ".empty", "GET " + queue(kind), key, fields=[])
            self.j.send(
                prefix + ".outsider", "GET " + queue(kind), key, role=REJECT, status=403
            )
            for role in (REJECT, APPROVE):
                self.decision(kind, prefix + ".missing", role, missing=True)
                self.member(kind, prefix + ".missing", role)
            self.apply(kind, prefix + ".first", REJECT)
            # A second outsider can apply independently if the first request left no pending row.
            self.granted[kind] = self.apply(
                kind, prefix + ".second", APPROVE, blocked=not self.ok()
            )
            self.j.send(
                prefix + ".member",
                "POST " + queue(kind),
                key,
                role=APPROVE,
                data={},
                status=403,
                blocked=not self.granted[kind],
            )

    def verify(self, stage):
        for kind, private in PRIVATE.items():
            prefix = stage + ".requests." + kind
            key = self.keys.get(kind)
            granted = self.granted[kind]
            readable = self.readable(kind, prefix, key)
            get = "GET " + queue(kind)
            self.j.send(prefix + ".owner", get, key, fields=[])
            self.j.send(
                prefix + ".rejected",
                get,
                key,
                role=REJECT,
                status=403,
                blocked=not readable,
            )
            self.j.send(
                prefix + ".second",
                get,
                key,
                role=APPROVE,
                status=200 if granted else 403,
                blocked=not readable,
                fields=[] if granted else {},
            )
            self.member(kind, prefix + ".direct", REJECT)
            self.member(kind, prefix + ".direct", APPROVE, granted)
            self.j.send(
                prefix + ".private.owner", get, self.j.objects.get(private), fields=[]
            )
            self.j.send(
                prefix + ".private.outside",
                get,
                self.j.objects.get(private),
                role=REJECT,
                status=404,
            )
