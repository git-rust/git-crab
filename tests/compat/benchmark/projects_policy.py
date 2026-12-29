"""W02 nested runner policy while builds stay disabled. No executor or job request."""

import projects as p

CREATE = "spec/services/projects/create_service_spec.rb"
UPDATE = "spec/services/groups/update_shared_runners_service_spec.rb"
USER = "spec/requests/api/user_runners_spec.rb"
LIST = "spec/requests/api/ci/runners_spec.rb"
RULES = {
    "policy_default": (CREATE, 1362, "true  | false | nil | true"),
    "policy_soft_default": (CREATE, 1363, "false | true  | nil | false"),
    "policy_explicit_on": (CREATE, 1382, "true  | false | true  | true"),
    "policy_soft_on": (CREATE, 1385, "false | true  | true  | true"),
    "policy_soft": (UPDATE, 262, "Namespace::SR_DISABLED_AND_OVERRIDABLE"),
    "policy_descendants": (UPDATE, 254, "allow_descendants_override_disabled_shared_runners"),
    "policy_cascade": (UPDATE, 256, "project.shared_runners_enabled }.from(true).to(false)"),
    "policy_denied": (USER, 31, "have_gitlab_http_status(:forbidden)"),
    "policy_instance_denied": (USER, 122, "when user is not an admin"),
    "policy_project": (USER, 183, "runner_type: 'project_type', project_id: project.id"),
    "policy_owner": (USER, 188, "creates a runner"),
    "policy_verify": (
        "spec/requests/api/ci/runner/runners_verify_post_spec.rb",
        61,
        "have_gitlab_http_status(:ok)",
    ),
    "policy_pagination": (LIST, 2933, "include_pagination_headers"),
    "policy_filter": (LIST, 2985, "type: :project_type"),
    "policy_filtered": (LIST, 2991, "description' => 'Project runner'"),
    "policy_roles": (LIST, 2906, "have_gitlab_http_status(:forbidden)"),
    "policy_server_filter": ("lib/api/ci/runners.rb", 486, "apply_filter(runners, params)"),
    "policy_type": ("lib/api/ci/runners.rb", 56, "filter_runners(runners, params[:type]"),
    "policy_enable": (
        "spec/services/projects/update_service_spec.rb",
        483,
        "project.reload.shared_runners_enabled",
    ),
}
GROUP = p.CHILD + "/policy"
CONTROL = GROUP + "/control"
REGISTER = "POST /user/runners"


class Policy:
    def __init__(self, journey):
        self.j = journey
        self.group = self.runner = None
        self.projects = {}
        self.expected = {}
        self.soft = False
        self.reporter = False

    def setting(self, body, field, expected):
        row = self.j.rows[-1]
        if expected is None:
            row["review"] = "unconfirmed-null-semantics"
            return
        row["expected_setting"] = expected
        row["checked_fields"].append(field)
        if body and p.value(body, field) != expected:
            row["differences"].append(field)
            row["related_issue"] = 840 if field == p.POLICY else 850

    def group_read(self, label, *, path=False, expected="enabled"):
        body = self.j.send(
            label,
            p.GROUP,
            GROUP if path else self.group,
            fields=dict(
                id=self.group,
                visibility="private",
                full_path=GROUP,
                parent_id=self.j.objects.get(p.CHILD),
            ),
            blocked=self.group is None,
        )
        self.setting(body, p.POLICY, expected)
        return body

    def read(self, label, name, *, path=False, description=None):
        key = self.projects.get(name)
        fields = dict(p.CI, id=key, path_with_namespace=GROUP + "/" + name, visibility="private")
        if description is not None:
            fields["description"] = description
        body = self.j.send(
            label,
            p.PROJECT,
            GROUP + "/" + name if path else key,
            fields=fields,
            blocked=key is None,
        )
        self.setting(body, p.SWITCH, self.expected[name])
        return body

    def create(self, name, expected, *, explicit=False, blocked=False):
        self.expected[name] = expected
        payload = dict(
            name=name,
            path=name,
            namespace_id=self.group,
            visibility="private",
            builds_access_level="disabled",
            auto_devops_enabled=False,
            default_branch="main",
            initialize_with_readme=False,
        )
        if explicit:
            payload[p.SWITCH] = expected
        label = "policy.create." + name
        body = self.j.send(
            label,
            "POST /projects",
            status=201,
            data=payload,
            fields=dict(p.CI, visibility="private", path_with_namespace=GROUP + "/" + name),
            blocked=blocked or self.group is None,
        )
        self.setting(body, p.SWITCH, expected)
        if body:
            key = body.get("id")
            taken = [v for k, v in self.j.objects.items() if k not in (p.ROOT, p.CHILD)]
            if not p.identifier(key) or key in self.projects.values() or key in taken:
                self.j.rows[-1]["differences"].append("id")
            else:
                self.projects[name] = key
        if not self.read(label + ".path", name, path=True):
            self.projects.pop(name, None)

    def grant(self, label):
        uid = self.j.ids["reporter"]
        return self.j.send(
            label,
            p.ALL,
            self.projects.get("control"),
            uid=uid,
            fields=dict(id=uid, access_level=20, username="reporter"),
        )

    def register(self):
        pid = self.projects.get("control")
        self.reporter = bool(self.grant("policy.reporter"))
        self.j.send(
            "policy.denied.edit",
            "PUT /projects/:id",
            pid,
            role="reporter",
            status=403,
            data={p.SWITCH: False},
            blocked=not self.reporter,
        )
        self.read("policy.denied.readback", "control")
        data = dict(
            runner_type="project_type",
            project_id=pid,
            paused=False,
            run_untagged=False,
            tag_list=["policy"],
            description="Policy control",
        )
        self.j.send(
            "policy.denied.register",
            REGISTER,
            data=data,
            role="reporter",
            status=403,
            blocked=not self.reporter,
        )
        self.j.send(
            "policy.denied.instance",
            REGISTER,
            data=dict(runner_type="instance_type"),
            status=403,
            blocked=pid is None,
        )
        self.j.send("policy.empty", p.RUNNERS, pid, runner_type="project_type", fields=[])
        empty = self.j.rows[-1]
        created = self.j.send(
            "policy.register",
            REGISTER,
            data=data,
            status=201,
            blocked=pid is None or bool(empty["differences"]),
        )
        token = created.get("token")
        result = self.j.rows[-1]
        if result["status"] == 201 and not result["differences"]:
            if p.identifier(created.get("id")) and isinstance(token, str) and token.strip():
                self.runner = created["id"]
            else:
                result["differences"].append("registration")
        check = self.j.send(
            "policy.verify",
            "POST /runners/verify",
            role="anonymous",
            data=dict(token=token, system_id="s_123456789abc"),
            fields=dict(id=self.runner),
            blocked=self.runner is None,
        )
        if not check:
            self.runner = None

    def updates(self):
        pid = self.projects.get("control")
        for name, value in (("disable", False), ("omit", None), ("enable", True)):
            label = "policy." + name
            data = dict(description=name)
            if value is not None:
                data[p.SWITCH] = value
            expected = self.expected["control"] if value is None else value
            body = self.j.send(
                label,
                "PUT /projects/:id",
                pid,
                data=data,
                fields=dict(p.CI, id=pid, description=name, shared_runners_enabled=expected),
            )
            if body:
                self.expected["control"] = expected
            self.read(
                label + ".readback",
                "control",
                path=True,
                description=name if body or value is None else None,
            )

    def seed(self):
        parent = self.j.objects.get(p.CHILD)
        data = dict(name="policy", path="policy", parent_id=parent, visibility="private")
        group = self.j.send(
            "policy.group",
            "POST /groups",
            status=201,
            data=data,
            fields=dict(parent_id=parent, full_path=GROUP, visibility="private"),
            blocked=parent is None,
        )
        self.setting(group, p.POLICY, "enabled")
        if group:
            key = group.get("id")
            if p.identifier(key) and key not in (parent, self.j.objects.get(p.ROOT)):
                self.group = key
            else:
                self.j.rows[-1]["differences"].append("id")
        if not self.group_read("policy.group.path", path=True):
            self.group = None

        self.create("control", True)
        self.create("on", True, explicit=True)
        self.create("off", False, explicit=True)
        self.create("review", True)
        self.register()

        self.updates()
        self.j.send(
            "policy.null",
            "PUT /projects/:id",
            self.projects.get("review"),
            data={p.SWITCH: None},
            status=None,
        )
        null = self.j.rows[-1]
        if null["status"] not in (200, 400, 422, "blocked"):
            null["differences"].append("status")
        self.expected["review"] = None
        self.read("policy.null.readback", "review", path=True)

        updated = self.j.send(
            "policy.soft",
            "PUT /groups/:id",
            self.group,
            data={p.POLICY: p.SOFT},
            fields=dict(id=self.group, shared_runners_setting=p.SOFT),
        )
        actual = self.group_read(
            "policy.soft.path", path=True, expected=p.SOFT if updated else "enabled"
        )
        self.soft = bool(updated and actual and p.value(actual, p.POLICY) == p.SOFT)
        if self.soft:
            self.expected.update(dict.fromkeys(self.expected, False))
        self.read("policy.cascade", "control")
        self.create("default", False, blocked=not self.soft)
        self.create("override", True, explicit=True, blocked=not self.soft)

    def verify(self, stage):
        prefix = stage + ".policy."
        confirmed = set()
        for mode in ("id", "path"):
            self.group_read(
                prefix + "group." + mode,
                path=mode == "path",
                expected=p.SOFT if self.soft else "enabled",
            )
            for name in self.expected:
                body = self.read(prefix + name + "." + mode, name, path=mode == "path")
                if name == "control" and body:
                    confirmed.add(mode)
        pid = self.projects.get("control")
        fields = [dict(id=self.runner, runner_type="project_type", paused=False, is_shared=False)]
        for mode, key in (("id", pid), ("path", CONTROL)):
            for kind, expected in (("project_type", fields), ("instance_type", [])):
                self.j.send(
                    prefix + kind + "." + mode,
                    p.RUNNERS,
                    key,
                    runner_type=kind,
                    fields=expected,
                    blocked=self.runner is None or mode not in confirmed,
                )
        current = self.grant(prefix + "effective")
        self.j.send(
            prefix + "reporter",
            p.RUNNERS,
            pid,
            runner_type="project_type",
            role="reporter",
            status=403,
            blocked=not (self.reporter and current),
        )
        self.j.send(
            prefix + "outsider",
            p.RUNNERS,
            pid,
            runner_type="project_type",
            role="outsider",
            status=404,
        )
