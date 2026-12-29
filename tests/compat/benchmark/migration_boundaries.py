"""D06. Inspect committed importer writes before and after each coordinator acknowledgement."""
import hashlib
from pathlib import Path

import ledger
import snapshot

# The project owners already have access through personal namespaces. Only
# the other member in each project receives a direct grant and a receipt.
WRITES = {
    ("accounts", None): [[1, "alice", False], [20, "bob", False]],
    ("groups", 2): [["node", 2, "crew"], ["node", 3, "crew/core"],
                    ["owner", 2, "alice", 50], ["grant", 3, 9, 20, "bob", 30]],
    ("repository", 42): [[42, "alice/demo"]],
    ("repository", 43): [[43, "crew/core/lib"]],
    ("repository", 44): [[44, "bob/demo"]],
    ("project_members", 42): [[2, 20, "bob", 30]],
    ("project_members", 44): [[4, 1, "alice", 20]],
    ("labels", 42): [[7, "bug", "#fedcba"]],
    ("issues", 42): [[400, 1, "alice", "Issue 400", 4001, "bob", "Note 400", 1]],
    ("issues", 43): [[401, 1, "bob", "Issue 401", 4011, "alice", "Note 401", 1]],
    ("fork", 44): [[42]],
    ("merge_requests", 42): [[87, 1, "bob", 44, "topic", "main", "bug"]],
}
TABLES = {
    "accounts": ("accounts", "gitlab_account_imports"),
    "groups": ("gitlab_group_nodes", "group_members"),
    "repository": ("projects", "gitlab_repository_import_projects"),
    "project_members": ("members",),
    "labels": ("project_labels", "gitlab_label_imports"),
    "issues": ("issues", "issue_notes", "issue_counters", "gitlab_issue_imports", "gitlab_issue_note_imports"),
    "fork": ("project_forks", "gitlab_fork_imports"),
    "merge_requests": ("reviews", "gitlab_review_imports", "review_sources", "review_labels"),
}
EFFECTS = ("ci_pipelines", "ci_jobs", "notification_deliveries", "delivery_effects", "integration_deliveries")


def counts(written):
    stages = [stage for stage, _ in list(WRITES)[:written]]
    result = dict.fromkeys(EFFECTS, 0)
    for stage, tables in TABLES.items():
        factor = 2 if stage in ("accounts", "groups") else 1
        result.update(dict.fromkeys(tables, stages.count(stage) * factor))
    result["gitlab_member_imports"] = stages.count("groups") + stages.count("project_members")
    return result


# One read-only statement observes the run, checkpoints, live target rows,
# source receipts and unfiltered counts in the same PostgreSQL snapshot.
SQL = """
 SELECT 'run' AS stage, NULL::bigint AS source,
        jsonb_build_array(source_instance,manifest_sha256,build_sha256,storage) AS facts,
        started_at::text AS target FROM migration_runs
 UNION ALL SELECT 'checkpoint',NULL,
        jsonb_build_array(source_instance,stage,object,input_sha256,result_sha256),completed_at::text
        FROM migration_checkpoints
 UNION ALL SELECT 'accounts',NULL,jsonb_build_array(x.source_user,a.username,x.restricted),a.api_id::text
        FROM gitlab_account_imports x JOIN accounts a USING(username)
        WHERE x.source_instance='ce-lab' AND NOT a.blocked
 UNION ALL SELECT 'groups',x.source_root,jsonb_build_array('node',g.source_group,n.full_path),n.id::text
        FROM gitlab_group_nodes g JOIN gitlab_group_imports x ON x.namespace_id=g.root_namespace_id
        JOIN namespaces n ON n.id=g.namespace_id
 UNION ALL SELECT 'groups',x.source_root,jsonb_build_array('owner',g.source_group,m.username,m.access_level),
        m.namespace_id::text FROM gitlab_group_imports x JOIN group_members m USING(namespace_id)
        JOIN gitlab_group_nodes g USING(namespace_id) WHERE m.expires_at IS NULL
 UNION ALL SELECT 'groups',2,jsonb_build_array('grant',g.source_group,x.source_member,x.source_user,
        m.username,m.access_level),m.namespace_id::text FROM gitlab_member_imports x
        JOIN group_members m USING(namespace_id,username) JOIN gitlab_group_nodes g USING(namespace_id)
        WHERE x.source_container=g.source_group AND x.access_level=m.access_level
        AND m.expires_at IS NULL AND x.expires_at IS NULL
 UNION ALL SELECT 'repository',x.source_id,jsonb_build_array(p.api_id,n.full_path),p.id::text
        FROM gitlab_repository_import_projects x JOIN projects p ON p.id=x.target_project
        JOIN namespace_routes n ON n.project_id=p.id
        WHERE x.source_instance='ce-lab' AND p.ready AND p.visibility='private'
 UNION ALL SELECT 'project_members',x.source_container,
        jsonb_build_array(x.source_member,x.source_user,m.username,x.access_level),p.id::text
        FROM gitlab_member_imports x JOIN members m USING(project_id,username)
        JOIN projects p ON p.id=m.project_id AND p.api_id=x.source_container
        WHERE forge_project_member_level(m.role)=x.access_level AND m.expires_at IS NULL AND x.expires_at IS NULL
 UNION ALL SELECT 'labels',x.source_project,jsonb_build_array(x.source_label,l.name,l.color),l.id::text
        FROM gitlab_label_imports x JOIN project_labels l ON l.id=x.label_id AND l.project_id=x.target_project
        JOIN projects p ON p.id=l.project_id AND p.api_id=x.source_project
 UNION ALL SELECT 'issues',x.source_project,jsonb_build_array(x.source_issue,i.iid,i.author,i.title,
        y.source_note,n.author,n.body,c.last_iid),jsonb_build_array(i.id,n.id)::text
        FROM gitlab_issue_imports x JOIN projects p ON p.id=x.target_project AND p.api_id=x.source_project
        JOIN issues i ON i.id=x.issue_id AND i.project_id=p.id JOIN issue_counters c ON c.project_id=p.id
        JOIN gitlab_issue_note_imports y ON y.target_project=x.target_project
          AND y.source_project=x.source_project AND y.source_issue=x.source_issue
        JOIN issue_notes n ON n.id=y.note_id AND n.issue_id=i.id
 UNION ALL SELECT 'fork',x.source_child,jsonb_build_array(x.source_parent),
        jsonb_build_array(c.id,p.id)::text FROM gitlab_fork_imports x
        JOIN project_forks f USING(project_id,parent_id)
        JOIN projects c ON c.id=f.project_id AND c.api_id=x.source_child
        JOIN projects p ON p.id=f.parent_id AND p.api_id=x.source_parent
 UNION ALL SELECT 'merge_requests',x.source_project,
        jsonb_build_array(x.source_review,r.iid,r.author,s.api_id,r.source_branch,r.target_branch,l.name),
        r.id::text FROM gitlab_review_imports x JOIN projects p ON p.id=x.target_project AND p.api_id=x.source_project
        JOIN reviews r ON r.id=x.review_id AND r.project_id=p.id
        JOIN review_sources a ON a.review_id=r.id JOIN projects s ON s.id=a.source_project_id
        JOIN review_labels rl ON rl.project_id=p.id AND rl.review_iid=r.iid
        JOIN project_labels l ON l.id=rl.label_id AND l.project_id=p.id
 UNION ALL SELECT 'counts',NULL,jsonb_build_object(
""" + ",".join(f"'{table}',(SELECT count(*) FROM {table})" for table in counts(0)) + "), 'counts'"


def repository_result(source, ids):
    base = ids[42 if source == 44 else source]["commit"]
    refs = f"refs/heads/main\n\0refs/heads/main\0{base}\n"
    if source == 44:
        refs += f"refs/heads/topic\0{ids[44]['commit']}\n"
    # The preserve-ID adapter binds the Git snapshot to this source project.
    prefix = b"forge:preserve-gitlab-project-id:v1\0" + source.to_bytes(8, "big") + b"ce-lab\0"
    return ledger.digest(prefix + hashlib.sha256(refs.encode()).digest())


def pins(manifest, ids):
    root = manifest.parent / "snapshot"

    def digest(name):
        return ledger.digest(ledger.read_file(root, name))

    entries = []
    for stage, source in WRITES:
        result = None
        subject = f"project:{source}"
        if stage in ("accounts", "groups"):
            if stage == "accounts":
                subject = "instance"
                files = ("accounts.ndjson", "existing-accounts.tsv")
                result = ledger.digest(b'[{"1":"alice","20":"bob"},[]]')
            else:
                subject = "group:2"
                files = sorted(p.relative_to(root).as_posix() for p in (root / "groups/2").rglob("*") if p.is_file())
            data = ledger.digest("".join(f"{digest(name)}  {name}\n" for name in files).encode())
        elif stage == "repository":
            data = ledger.digest(digest(f"projects/{source}/project.bundle").encode())
            result = repository_result(source, ids)
        elif stage == "fork":
            data = ledger.digest(manifest.read_bytes())
        else:
            data = digest(f"projects/{source}/tree/{stage}.ndjson")
        entries.append(["ce-lab", stage, subject, data, result])
    return entries


class Audit:
    def __init__(self, manifest, binary_sha256, ids):
        self.checkpoints = pins(manifest, ids)
        self.run = ["ce-lab", ledger.digest(manifest.read_bytes()), binary_sha256,
                    str((manifest.parent / "repos").resolve())]
        self.observations = []
        self.targets = {}

    def observe(self, acknowledged, rows):
        snapshot.require(type(acknowledged) is int and acknowledged == len(self.observations) <= len(WRITES),
                         "missing boundary")
        written = min(acknowledged + 1, len(WRITES))
        expected = [["run", None, self.run], ["counts", None, counts(written)]]
        expected += [["checkpoint", None, item] for item in self.checkpoints[:acknowledged]]
        writes = [[stage, source, item] for (stage, source), items in list(WRITES.items())[:written]
                  for item in items]
        expected.extend(writes)
        actual = [[r["stage"], r["source"], r["facts"]] for r in rows]
        for stage in dict.fromkeys(item[0] for item in expected):
            seen = [row for row in actual if row[0] == stage]
            wanted = [row for row in expected if row[0] == stage]
            if stage == "counts" and len(seen) == 1:
                for table, count in wanted[0][2].items():
                    snapshot.require(ledger.encode(seen[0][2][table]) == ledger.encode(count),
                                     f"unexpected count for {table}")
            snapshot.require(sorted(map(ledger.encode, seen)) == sorted(map(ledger.encode, wanted)),
                             f"unmatched {stage} evidence")
        snapshot.require(len(actual) == len(expected), "unexpected future write")
        targets = {ledger.encode(key): row["target"] for key, row in zip(actual, rows) if key[0] != "counts"}
        snapshot.require(all(isinstance(value, str) and value for value in targets.values())
                         and self.targets.items() <= targets.items(), "durable identity changed")
        self.targets = targets
        # Storage paths and native IDs vary across clean receivers.
        projection = sorted(ledger.encode(item) for item in actual if item[0] != "run")
        self.observations.append(dict(acknowledged=acknowledged, written=written, objects=len(writes),
                                      projection_sha256=ledger.digest(b"".join(projection))))

    def summary(self):
        snapshot.require(len(self.observations) == len(WRITES)+1, "missing final restart")
        return dict(observations=self.observations, checkpoints_sha256=ledger.digest(ledger.encode(self.checkpoints)),
                    implementation_sha256=ledger.digest(Path(__file__).read_bytes()))
