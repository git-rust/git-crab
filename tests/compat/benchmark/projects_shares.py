"""Private group and project sharing on the W02 hierarchy."""

import ledger
import projects as p

GROUP = "spec/requests/api/groups_spec.rb"
PROJECT = "spec/requests/api/projects_spec.rb"
RULES = {
    "shared_projects": (GROUP, 2215, "match_array([project2.id, project4.id])"),
    "shared_groups": (GROUP, 2450, "contain_exactly(shared_group1.id"),
    "group_invitations": (GROUP, 2747, "contain_exactly(shared_group1.id"),
    "group_share": (GROUP, 4380, "have_gitlab_http_status(:created)"),
    "group_destination": (GROUP, 4383, "eq(shared_with_group.id)"),
    "group_destination_name": (GROUP, 4384, "eq(shared_with_group.name)"),
    "group_destination_path": (GROUP, 4385, "eq(shared_with_group.full_path)"),
    "group_share_level": (GROUP, 4386, "eq(Gitlab::Access::DEVELOPER)"),
    "group_share_date": (GROUP, 4387, "eq(expires_at.to_s)"),
    "group_duplicate": (GROUP, 4419, "have_gitlab_http_status(:conflict)"),
    "group_unshare": (GROUP, 4477, "have_gitlab_http_status(:no_content)"),
    "group_cleanup": (GROUP, 4478, "shared_with_group_links).to be_empty"),
    "group_unlinked": (GROUP, 4491, "have_gitlab_http_status(:not_found)"),
    "receiver_scope": (GROUP, 4600, "admin_project, source_project)).to be(false)"),
    "receiver_unshare": (GROUP, 4605, "have_gitlab_http_status(:no_content)"),
    "project_groups": (PROJECT, 2950, "with_shared: true"),
    "project_group_search": (PROJECT, 2973, "merge(search: 'shared')"),
    "location_headers": (PROJECT, 3016, "include_pagination_headers"),
    "location_search": (PROJECT, 3070, "search: 'group2'"),
    "project_share": (PROJECT, 4456, "have_gitlab_http_status(:created)"),
    "project_destination": (PROJECT, 4457, "eq(group.id)"),
    "project_share_level": (PROJECT, 4458, "eq(Gitlab::Access::DEVELOPER)"),
    "project_share_date": (PROJECT, 4459, "eq(expires_at.to_s)"),
    "project_duplicate": (PROJECT, 4521, "have_gitlab_http_status(:conflict)"),
    "project_invitations": (PROJECT, 4570, "contain_exactly(direct_group1.id"),
    "project_unshare": (PROJECT, 4721, "have_gitlab_http_status(:no_content)"),
    "project_cleanup": (PROJECT, 4722, "project_group_links).to be_empty"),
    "private_project_member": (p.MEMBERS_SPEC, 276, "linked_group_user.id"),
    "private_group_member": (p.MEMBERS_SPEC, 287, "invited_group_developer.id"),
    "linked_member_level": (
        p.MEMBERS_SPEC,
        310,
        "linked_group_user.id, Gitlab::Access::DEVELOPER",
    ),
    "invited_member_level": (
        p.MEMBERS_SPEC,
        311,
        "invited_group_developer.id, Gitlab::Access::GUEST",
    ),
}

ACTOR = "maintainer"
RECEIVER = "outsider"
EXPIRES = "2099-12-31"
RECEIVER_DELETE = "DELETE /groups/:id/shared_projects/:project_id"
LOCATIONS = "GET /projects/:id/share_locations"


class Shares:
    def __init__(self, journey, username):
        self.j = journey
        self.uid = journey.ids[ACTOR]
        self.receiver_id = journey.ids[RECEIVER]
        self.username = username
        ledger.require(
            all(
                p.identifier(uid) and list(journey.ids.values()).count(uid) == 1
                for uid in (self.uid, self.receiver_id)
            ),
            "ambiguous sharing actor",
        )
        self.recipient = None
        self.active = False
        self.bound = {}

    def member(self, level):
        return dict(id=self.uid, username=self.username, access_level=level)

    def bind(self):
        slug = p.SHARE_RECIPIENT
        data = dict(path=slug, name=slug, visibility="private")
        group = self.j.send(
            "shares.create",
            "POST /groups",
            data=data,
            status=201,
            fields=dict(data, full_path=slug, parent_id=None),
        )
        if not group:
            return
        key = group.get("id")
        if not p.identifier(key) or key in (
            self.j.objects.get(p.ROOT),
            self.j.objects.get(p.CHILD),
        ):
            self.j.rows[-1]["differences"].append("id")
            return
        self.recipient = key
        user = self.j.send(
            "shares.add",
            "POST /groups/:id/members",
            key,
            data=dict(user_id=self.uid, access_level=40),
            status=201,
            fields=self.member(40),
        )
        if not user:
            return
        owner = self.j.send(
            "shares.receiver.add",
            "POST /groups/:id/members",
            key,
            data=dict(user_id=self.receiver_id, access_level=50),
            status=201,
            fields=dict(id=self.receiver_id, access_level=50),
        )
        if not owner:
            return
        self.bound = {
            name: self.j.objects.get(name) for name in (p.ROOT, p.NESTED, p.PERSONAL)
        }

    def allowed(self, role, path):
        if not self.recipient:
            return False
        for name, key in self.bound.items():
            if not key:
                continue
            kind = "groups" if name == p.ROOT else "projects"
            if (
                role == "owner"
                and name != p.PERSONAL
                and path
                == p.target(f"DELETE /{kind}/:id/share/:group_id", key, self.recipient)
            ):
                return True
            if (
                role == RECEIVER
                and name == p.NESTED
                and path == p.target(RECEIVER_DELETE, self.recipient, key)
            ):
                return True
        return False

    def info(self, name, prefix, granted, *, blocked=False):
        group = name == p.ROOT
        kind = "groups" if group else "projects"
        key = self.bound.get(name)
        missing = blocked or key is None
        target = dict(id=self.recipient, name=p.SHARE_RECIPIENT)
        source = dict(id=key)
        if group:
            source["full_path"] = name
        else:
            source["path_with_namespace"] = name

        def get(label, route, source_id, **kw):
            self.j.send(
                prefix + "." + label, "GET " + route, source_id, blocked=missing, **kw
            )

        get(
            "outgoing",
            f"/{kind}/:id/invited_groups",
            key,
            fields=[target] if granted else [],
        )
        incoming = [source] if granted else []
        if name == p.NESTED and self.active:
            incoming = [dict(id=self.bound[p.PERSONAL], path_with_namespace=p.PERSONAL)]
        get("incoming", f"/groups/:id/{kind}/shared", self.recipient, fields=incoming)
        if not group:
            get(
                "with-shared",
                "/projects/:id/groups",
                key,
                fields=[target] if granted else [],
            )
        get("direct", f"/{kind}/:id/members/:user_id", key, uid=self.uid, status=404)
        get(
            "effective",
            f"/{kind}/:id/members/all/:user_id",
            key,
            uid=self.uid,
            status=200 if granted else 404,
            fields=self.member(30) if granted else {},
        )
        get(
            "read",
            f"/{kind}/:id",
            key,
            role=ACTOR,
            status=200 if granted else 404,
            fields=source if granted else {},
        )

    def share(self, name, prefix, *, receiver=False, retain=False):
        group = name == p.ROOT
        kind = "groups" if group else "projects"
        key = self.bound.get(name)
        post = f"POST /{kind}/:id/share"
        data = dict(group_id=self.recipient, group_access=30, expires_at=EXPIRES)
        fields = data
        if group:
            link = dict(
                group_id=self.recipient,
                group_access_level=30,
                expires_at=EXPIRES,
                group_name=p.SHARE_RECIPIENT,
                group_full_path=p.SHARE_RECIPIENT,
            )
            fields = dict(id=key, shared_with_groups=[link])
        self.info(name, prefix + ".before", False)
        if not group:
            self.j.send(
                prefix + ".location",
                LOCATIONS,
                key,
                fields=[dict(id=self.recipient, name=p.SHARE_RECIPIENT)],
            )
        grant = self.j.send(
            prefix + ".link", post, key, data=data, status=201, fields=fields
        )
        self.j.send(
            prefix + ".duplicate", post, key, data=data, status=409, blocked=not grant
        )
        self.info(name, prefix + ".active", True, blocked=not grant)
        if retain:
            self.active = bool(grant)
            return
        route = f"DELETE /{kind}/:id/share/:group_id"
        source, target = key, self.recipient
        if receiver:
            route = RECEIVER_DELETE
            source, target = target, source
            # This account owns the receiving group only. Require a capped
            # project grant before exercising the receiving owner's action.
            grant = self.j.send(
                prefix + ".limited",
                p.ALL,
                key,
                uid=self.receiver_id,
                fields=dict(id=self.receiver_id, access_level=30),
                blocked=not grant,
            )
        self.j.send(
            prefix + ".unlink",
            route,
            source,
            role=RECEIVER if receiver else "owner",
            uid=target,
            status=204,
            blocked=not grant,
        )
        self.info(name, prefix + ".removed", False, blocked=not grant)
        if group:
            self.j.send(
                prefix + ".absent",
                route,
                source,
                uid=target,
                status=404,
                blocked=not grant,
            )

    def seed(self):
        self.bind()
        self.share(p.ROOT, "shares.group")
        self.share(p.NESTED, "shares.project")
        self.share(p.NESTED, "shares.receiver", receiver=True)
        self.share(p.PERSONAL, "shares.retain", retain=True)

    def verify(self, stage):
        prefix = stage + ".shares."
        self.j.send(
            prefix + "recipient",
            "GET /groups/:id/members/:user_id",
            self.recipient,
            uid=self.uid,
            fields=self.member(40),
            blocked=not self.bound,
        )
        self.info(p.ROOT, prefix + "group", False)
        self.info(p.NESTED, prefix + "project", False)
        self.info(p.PERSONAL, prefix + "retain", True, blocked=not self.active)
