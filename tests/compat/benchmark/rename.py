"""Private project handoffs across transfer, rename and process restart."""

import re
from urllib.parse import quote

import ledger
import rename_clients as transport
import rename_data as d


class Journey:
    def __init__(self, client, ids, *, with_lfs=False, with_fork_wiki=False, fault="none"):
        ledger.require(fault == "none" or (with_lfs and fault == "wrong-fork-lfs"), "bad control")
        self.client = client
        self.ids = ids
        self.with_lfs = with_lfs
        self.with_fork_wiki = with_fork_wiki
        self.fault = fault
        self.rows = []
        self.prefix = "seed"
        self.tracked = {}
        self.transfer_attempted = False

    @property
    def source_png(self):
        return d.SOURCE_PNG if self.with_fork_wiki else d.IMAGE

    def record(
        self, label, domain, status, route=None, expected=None, actor="owner", extension=None
    ):
        selector = self.prefix + "." + label
        ledger.require(not any(r["selector"] == selector for r in self.rows), "duplicate selector")
        row = dict(
            selector=selector, domain=domain, role=actor, status=status, route=route, differences=[]
        )
        if extension:
            row["extension"] = extension
        if expected is not None:
            row["expected_status"] = expected
            if status != expected:
                row["differences"].append("status")
        self.rows.append(row)

    def check(self, **tests):
        self.rows[-1]["differences"].extend(name for name, value in tests.items() if not value)

    def api(
        self,
        label,
        area,
        key,
        *args,
        expected=200,
        data=None,
        actor="owner",
        query="",
        media=None,
        discard=False,
    ):
        route = d.ROUTES[key]
        verb, path = route.split()
        ledger.require(
            len(args) == path.count(":")
            and all(d.positive(i) or i in ("Home", "proof.txt", *d.PATHS) for i in args),
            "unbound path",
        )
        for value in args:
            path = re.sub(":[a-z_]+", quote(str(value), safe=""), path, count=1)
        result = self.client.request(verb, "/api/v4" + path + query, actor, data, media)
        self.record(label, area, result["status"], route, expected, actor)
        if discard:
            return None
        if expected == 301:
            self.check(**d.redirect(self.client.base, self.pid, result))
        return result["body"]

    def seed(self):
        for name, role, level in ((d.SOURCE, "reporter", 20), (d.TARGET, "maintainer", 40)):
            group = self.api(
                name,
                "W02",
                "group",
                expected=201,
                data=dict(path=name, name=name, visibility="private"),
            )
            self.check(private=d.matches(group, dict(visibility="private", full_path=name)))
            gid = group["id"]
            self.tracked[name] = gid
            data = dict(user_id=self.ids[role], access_level=level)
            member = self.api("add." + role, "W02", "member", gid, expected=201, data=data)
            self.check(granted=d.matches(member, dict(id=data["user_id"], access_level=level)))
        project = self.api(
            "create",
            "W02",
            "project",
            expected=201,
            data=dict(
                name="origin",
                path="origin",
                namespace_id=self.tracked[d.SOURCE],
                visibility="private",
                initialize_with_readme=False,
                default_branch="main",
                auto_devops_enabled=False,
                lfs_enabled=True,
            ),
        )
        self.pid = project["id"]
        ledger.require(
            d.positive(self.pid)
            and d.matches(project, dict(path_with_namespace=d.OLD, visibility="private")),
            "not private",
        )
        self.lfs(d.OLD, "upload")
        self.start, self.head = self.client.push()
        self.record("push", "W03", "observed")
        self.issue = self.api(
            "active", "W04", "issue", self.pid, data=dict(title=d.TITLE), expected=201
        )
        self.removed = self.api(
            "remove.create",
            "W04",
            "issue",
            self.pid,
            data=dict(title=d.REMOVED),
            expected=201,
        )
        self.deleted = self.removed["iid"]
        self.check(distinct=self.deleted != self.issue["iid"] and self.removed["id"] != self.issue["id"])
        self.api("remove", "W04", "remove", self.pid, self.deleted, expected=204)
        self.api(
            "wiki",
            "W06",
            "wiki",
            self.pid,
            expected=201,
            data=dict(title="Home", content="R00needle"),
        )
        upload = self.api(
            "attach",
            "W06",
            "attach",
            self.pid,
            expected=201,
            data=transport.attachment(self.source_png),
            media="multipart/form-data; boundary=R00BOUND",
        )
        self.image = upload["file_path"]
        ledger.require(d.upload_path(self.image), "wrong attachment")
        self.markdown = f"R00needle\n![image]({self.image})"
        self.api("edit", "W06", "edit", self.pid, "Home", data=dict(content=self.markdown))
        fork = self.api(
            "copy",
            "W03",
            "fork",
            self.pid,
            expected=201,
            data=dict(name="private-copy", path="private-copy", visibility="private"),
        )
        self.copy = fork["id"]
        self.check(distinct=self.copy != self.pid)

    def transfer(self, *, disconnect=False, wrong_readback=False):
        ledger.require(not self.transfer_attempted and (disconnect or not wrong_readback), "invalid transfer attempt")
        self.transfer_attempted = True
        self.prefix = "handoff"
        if disconnect:
            namespace = self.tracked[d.TARGET]
            self.client.disconnect_transfer(self.pid, namespace)
            self.record("transfer", "W02", "unobserved", d.ROUTES["transfer"])
            project = self.api("recover", "W02", "read", self.copy if wrong_readback else self.pid)
            if wrong_readback:
                ledger.require(d.matches(project, dict(id=self.copy, path_with_namespace=d.FORK, visibility="private")),
                               "control did not read back the seeded fork")
            self.check(
                project=d.matches(project, dict(id=self.pid, path_with_namespace=d.MOVED, visibility="private")),
                namespace=isinstance(project, dict) and d.matches(project.get("namespace"), dict(id=namespace)),
            )
            return not self.rows[-1]["differences"]

        # The recorder observes HTTP status. Recovery deliberately gets no acknowledgement.
        self.api(
            "transfer",
            "W02",
            "transfer",
            self.pid,
            data=dict(namespace=self.tracked[d.TARGET]),
            discard=True,
        )
        return None

    def rename(self):
        self.prefix = "handoff"
        updated = self.api(
            "rename", "W02", "rename", self.pid, data=dict(name="renamed", path="renamed")
        )
        self.check(namespace=d.matches(updated, dict(id=self.pid, path_with_namespace=d.FINAL)))

    def lfs(self, path, action, *, blob=d.BLOB):
        meta = dict(oid=ledger.digest(blob), size=len(blob))
        root = "/" + path + ".git/info/lfs/objects/"
        url = root + meta["oid"] + ("/" + str(meta["size"]) if action == "upload" else "")
        payload = dict(operation=action, transfers=["basic"], objects=[meta])
        batch = self.client.request(
            "POST", root + "batch", data=payload, media="application/vnd.git-lfs+json", git=True
        )
        self.record("lfs.batch", "W03", batch["status"], expected=200)
        items = (batch["body"] or {}).get("objects", [])
        item = items[0] if len(items) == 1 else {}
        href = item.get("actions", {}).get(action, {}).get("href")
        self.check(object=d.matches(item, meta), href=href == self.client.base + url)
        if href != self.client.base + url:
            self.record("lfs." + action, "W03", "blocked")
            return
        if action == "upload":
            result = self.client.request(
                "PUT", url, data=blob, media="application/octet-stream", git=True
            )
        else:
            result = self.client.request("GET", url, git=True)
        self.record("lfs." + action, "W03", result["status"], expected=200)
        if action == "download":
            self.check(bytes=result["raw"] == blob)

    def paths(self, index):
        pid = self.pid
        for i, path in enumerate(d.PATHS):
            code = 200 if i == index else 301 if i < index else 404
            row = self.api(f"path.{i}", "W02", "read", path, query="?license=true", expected=code)
            if code == 200:
                self.check(current=d.matches(row, dict(id=pid, path_with_namespace=path)))
            result = self.client.request(
                "GET", "/" + path + ".git/info/refs?service=git-upload-pack", git=True
            )
            self.record(f"git.{i}", "W03", result["status"], expected=404 if i > index else 200)
            if i <= index:
                self.check(main=(self.head + " refs/heads/main").encode() in result["raw"])
        for role, level, allowed in (("reporter", 20, index == 0), ("maintainer", 40, index > 0)):
            code = 200 if allowed else 404
            result = self.api(
                "role." + role, "W02", "inherited", pid, self.ids[role], expected=code
            )
            if allowed:
                self.check(role=d.matches(result, dict(id=self.ids[role], access_level=level)))
            data = self.api("access." + role, "W02", "read", pid, actor=role, expected=code)
            if allowed:
                self.check(
                    project=d.matches(data, dict(id=pid, path_with_namespace=d.PATHS[index]))
                )

    def search(self, scope):
        hits = self.search_results("search." + scope, self.pid, scope, "R00needle")
        return self.one(hits)

    def search_results(self, label, project, scope, term):
        ledger.require(d.positive(project), "unbound project search")
        route = f"/api/v4/projects/{project}/search?scope={scope}&search={term}"
        result = self.client.request("GET", route)
        self.record(
            label,
            "W06",
            result["status"],
            expected=200,
            extension="GET /projects/:id/search",
        )
        return result["body"]

    def one(self, data):
        ok = isinstance(data, list) and len(data) == 1 and isinstance(data[0], dict)
        self.check(singleton=ok)
        return data[0] if ok else {}

    def pinned(self, key, value):
        self.check(stable=d.positive(value) and self.tracked.setdefault(key, value) == value)

    def snapshots(self, graph, path):
        for key, project, repo in (("clone", "project", path), ("fork.clone", "fork", d.FORK)):
            wrong = (
                self.fault == "wrong-fork-lfs"
                and self.prefix == "restart.verify"
                and project == "fork"
            )
            options = dict(lfs_head=self.head, wrong_lfs=wrong) if self.with_lfs else {}
            snapshot = graph[key] = self.client.clone(repo, **options)
            self.record(key, "W03", "observed")
            self.check(
                snapshot=d.matches(
                    snapshot,
                    dict(head=self.head, content_sha256=ledger.digest(d.PROOF), pointer=True),
                )
            )
            if not self.with_lfs:
                continue
            label = project + ".lfs.client"
            fetch = snapshot.get("lfs")
            if fetch is None:
                self.record(label, "W03", "blocked")
                continue
            ledger.fields(fetch, ("repository", "fetch", "fsck", "size", "sha256"))
            self.record(label, "W03", "observed")
            self.rows[-1].update(fetch, head=snapshot["head"])
            actual = fetch["repository"]
            self.check(
                fetch=d.matches(fetch, dict(fetch=0)),
                fsck=d.matches(fetch, dict(fsck=0)),
                bytes=d.matches(fetch, dict(size=len(d.BLOB), sha256=ledger.digest(d.BLOB))),
                project=d.matches(
                    graph[project],
                    dict(
                        id=self.copy if project == "fork" else self.pid,
                        path_with_namespace=repo,
                        http_url_to_repo=f"{self.client.base}/{repo}.git",
                    ),
                ),
                repository=d.matches(graph[project], dict(path_with_namespace=actual)),
            )

    def verify(self, prefix, index):
        self.prefix = prefix
        path = d.PATHS[index]
        base = self.client.base + "/" + path
        pid = self.pid
        self.paths(index)
        graph = {}
        project = graph["project"] = self.api(
            "canonical", "W02", "read", pid, query="?license=true"
        )
        self.check(
            project=d.matches(
                project, dict(id=pid, path_with_namespace=path, web_url=base, visibility="private")
            ),
            group=d.matches(
                project.get("namespace"), dict(id=self.tracked[d.TARGET if index else d.SOURCE])
            ),
        )
        issue = graph["issue"] = self.api("issue", "W04", "get", pid, self.issue["iid"])
        self.check(
            active=d.matches(
                issue,
                dict(
                    id=self.issue["id"],
                    iid=self.issue["iid"],
                    state="opened",
                    title=d.TITLE,
                    web_url=base + f"/-/work_items/{self.issue['iid']}",
                ),
            )
        )
        self.api("deleted", "W04", "get", pid, self.deleted, expected=404)
        graph["search"] = self.search("issues")
        hit = self.search("wiki_blobs")
        self.check(home=d.matches(hit, dict(project_id=pid, path="Home.md")))
        page = graph["wiki"] = self.api("wiki", "W06", "home", pid, "Home")
        self.check(content=d.matches(page, dict(content=self.markdown)))
        result = self.client.request("GET", f"/{path}/-/wikis/{self.image}")
        self.record("image.http", "W06", result["status"], expected=200)
        self.check(bytes=result["raw"] == self.source_png)
        graph["image"] = self.client.clone(path, self.image)
        self.record("image.git", "W06", "observed")
        self.check(bytes=d.matches(graph["image"], dict(sha256=ledger.digest(self.source_png))))
        row = graph["file"] = self.api("file", "W03", "file", pid, "proof.txt", query="?ref=main")
        self.check(proof=d.content(row))
        fork = graph["fork"] = self.api("fork", "W03", "read", self.copy)
        self.check(
            copy=d.matches(
                fork, dict(id=self.copy, path_with_namespace=d.FORK, visibility="private")
            )
        )
        listing = self.one(self.api("forks", "W03", "forks", pid))
        self.check(copy=d.matches(listing, dict(id=self.copy, path_with_namespace=d.FORK)))
        self.snapshots(graph, path)
        self.lfs(path, "download")
        for key, name, domain in (("pipeline", "pipelines", "W07"), ("job", "jobs", "W07R")):
            item = graph[key] = self.one(self.api(name, domain, name, pid))
            oid = item.get("id")
            self.pinned(key, oid)
            self.check(
                pending=d.matches(item, dict(status="pending", web_url=f"{base}/-/{name}/{oid}"))
            )
        events = self.api("events", "W06", "events", pid, query="?action=pushed")
        self.check(ordered=d.history(events, pid, self.start, self.head))
        if isinstance(events, list) and len(events) == 2:
            for i, event in enumerate(events):
                self.pinned("push" + str(i), event.get("id"))
        self.record("handoffs", "R00", "observed")
        self.rows[-1]["differences"] = d.edges(graph, fork_wiki=self.with_fork_wiki)
