use crate::{Api, GitAccount, Postgres, checked, serve, wait_for};
use data_encoding::HEXLOWER;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    fs,
    os::unix::process::CommandExt,
    path::{Path, PathBuf},
    process::{Command, Output, Stdio},
};

const TIME: &str = "2024-01-02T00:00:00Z";
const STORES: [&str; 12] = [
    "postgresql",
    "gitaly",
    "object_pools",
    "lfs",
    "uploads",
    "packages",
    "ci_artifacts",
    "ci_traces",
    "secure_files",
    "redis",
    "registry_metadata",
    "registry_blobs",
];

fn sha256(content: impl AsRef<[u8]>) -> String {
    HEXLOWER.encode(&Sha256::digest(content))
}

fn relation(ids: &[&str]) -> Value {
    let mut ids = ids.to_vec();
    ids.sort_unstable();
    let lines: String = ids.iter().map(|id| format!("{id}\n")).collect();
    json!({"records": ids.len(), "identities_sha256": sha256(lines)})
}

fn system_note(id: &str) -> Value {
    let mut notes = relation(&[id]);
    notes["accepted"] = json!([{"action": "unsupported", "reason": "system_note", "count": 1}]);
    notes
}

fn sql(db: &Postgres, statement: &str) -> String {
    let output = checked(Command::new("psql").args([
        "-XAtq",
        "-v",
        "ON_ERROR_STOP=1",
        db.dsn.as_str(),
        "-c",
        statement,
    ]));
    String::from_utf8(output).unwrap().trim().to_owned()
}

/// A frozen instance: a personal project, its fork in another personal namespace with an open
/// merge request, and a project in a nested group whose root gets a new name.
struct Source {
    snapshot: PathBuf,
    manifest: PathBuf,
    approved: String,
}

impl Source {
    fn create(root: &Path) -> Self {
        Self::create_with(root, |_| {}, |_| {})
    }

    /// Edit the snapshot before hashing it, then edit the inventory before planning.
    fn create_with(
        root: &Path,
        edit: impl FnOnce(&Path),
        change: impl FnOnce(&mut [Value]),
    ) -> Self {
        let snapshot = root.join("snapshot");
        for project in [42, 43, 44] {
            fs::create_dir_all(snapshot.join(format!("projects/{project}/tree"))).unwrap();
        }
        fs::create_dir_all(snapshot.join("groups/2")).unwrap();
        let (main, topic) = Self::write_repositories(root, &snapshot);
        Self::write_identities(&snapshot);
        Self::write_records(&snapshot, &main, &topic);
        edit(&snapshot);
        let manifest = root.join("manifest.json");
        Self::plan(&snapshot, &manifest, change);
        let approved = sha256(fs::read(&manifest).unwrap());
        Self {
            snapshot,
            manifest,
            approved,
        }
    }

    fn write_repositories(root: &Path, snapshot: &Path) -> (String, String) {
        let work = root.join("work");
        let git = |args: &[&str]| {
            let output = checked(
                Command::new("git")
                    .arg("-C")
                    .arg(&work)
                    .args([
                        "-c",
                        "user.name=Test",
                        "-c",
                        "user.email=test@example.invalid",
                    ])
                    .args(args)
                    .env("GIT_CONFIG_NOSYSTEM", "1")
                    .env("GIT_CONFIG_GLOBAL", "/dev/null"),
            );
            String::from_utf8(output).unwrap().trim().to_owned()
        };
        fs::create_dir(&work).unwrap();
        git(&["init", "-q", "-b", "main"]);
        git(&["commit", "-q", "--allow-empty", "-m", "Start"]);
        let main = git(&["rev-parse", "HEAD"]);
        let bundle = |project: i64| {
            let path = snapshot.join(format!("projects/{project}/project.bundle"));
            path.to_str().unwrap().to_owned()
        };
        git(&["bundle", "create", "-q", &bundle(42), "HEAD", "main"]);
        git(&["bundle", "create", "-q", &bundle(43), "HEAD", "main"]);
        git(&["switch", "-q", "-c", "topic"]);
        git(&["commit", "-q", "--allow-empty", "-m", "Propose"]);
        let topic = git(&["rev-parse", "HEAD"]);
        git(&["switch", "-q", "main"]);
        git(&[
            "bundle",
            "create",
            "-q",
            &bundle(44),
            "HEAD",
            "main",
            "topic",
        ]);
        (main, topic)
    }

    fn rows(path: PathBuf, rows: &[Value]) {
        let text: String = rows.iter().map(|row| format!("{row}\n")).collect();
        fs::write(path, text).unwrap();
    }

    fn write_identities(snapshot: &Path) {
        let account = |id: i64, name: &str| {
            json!({
                "id": id, "username": name, "name": name, "state": "active", "user_type": 0,
                "external": false, "verified_primary_email": null, "profile": {},
            })
        };
        Self::rows(
            snapshot.join("accounts.ndjson"),
            &[account(1, "alice"), account(20, "bob")],
        );
        fs::write(snapshot.join("existing-accounts.tsv"), "20\tbob\n").unwrap();
        fs::write(snapshot.join("groups/2/_all.ndjson"), "2\n3\n").unwrap();
        for group in [
            json!({"id": 2, "name": "Team", "path": "team", "parent_id": null}),
            json!({"id": 3, "name": "Core", "path": "core", "parent_id": 2}),
        ] {
            let path = snapshot.join(format!("groups/2/{}.json", group["id"]));
            fs::write(path, group.to_string()).unwrap();
        }
        fs::create_dir(snapshot.join("groups/2/3")).unwrap();
        Self::rows(
            snapshot.join("groups/2/3/members.ndjson"),
            &[json!({
                "id": 9, "source_id": 3, "source_type": "Namespace", "user_id": 20,
                "access_level": 30,
            })],
        );
    }

    fn write_records(snapshot: &Path, main: &str, topic: &str) {
        let write = |project: i64, name: &str, rows: &[Value]| {
            let path = format!("projects/{project}/tree/{name}.ndjson");
            Self::rows(snapshot.join(path), rows);
        };
        let member = |project: i64, id: i64, user: i64, level: i64| {
            json!({
                "id": id, "source_id": project, "source_type": "Project", "user_id": user,
                "access_level": level, "created_at": TIME,
            })
        };
        write(
            42,
            "project_members",
            &[member(42, 1, 1, 50), member(42, 2, 20, 30)],
        );
        write(
            44,
            "project_members",
            &[member(44, 3, 20, 50), member(44, 4, 1, 20)],
        );
        for (project, id) in [(42, 400), (43, 401)] {
            // Both projects use issue IID 1. No importer keeps the system note.
            let system_note = json!({
                "id": id * 10, "project_id": project, "noteable_type": "Issue", "noteable_id": id,
                "system": true, "author_id": 1, "note": "closed", "created_at": TIME,
                "updated_at": TIME,
            });
            let issue = json!({
                "id": id, "iid": 1, "project_id": project, "title": format!("Issue {id}"),
                "state": "opened", "confidential": false, "author_id": 1,
                "created_at": TIME, "updated_at": TIME, "notes": [system_note],
            });
            write(project, "issues", &[issue]);
        }
        let label = json!({"id": 7, "project_id": 42, "title": "bug", "color": "#fedcba"});
        write(42, "labels", &[label]);
        write(
            42,
            "merge_requests",
            &[json!({
                "id": 87, "iid": 1, "target_project_id": 42, "source_project_id": 44,
                "title": "Proposal from a fork", "state": "opened", "author_id": 20,
                "source_branch": "topic", "source_branch_sha": topic,
                "target_branch": "main", "target_branch_sha": main,
                "created_at": TIME, "updated_at": TIME,
                "label_links": [{"label_id": 7, "target_type": "MergeRequest", "target_id": 87}],
            })],
        );
    }

    /// Build the manifest with `plan-migration`, as an operator would.
    fn plan(snapshot: &Path, manifest: &Path, change: impl FnOnce(&mut [Value])) {
        let mut files = Vec::new();
        let mut pending = vec![snapshot.to_owned()];
        while let Some(directory) = pending.pop() {
            for entry in fs::read_dir(directory).unwrap() {
                let path = entry.unwrap().path();
                if path.is_dir() {
                    pending.push(path);
                    continue;
                }
                let content = fs::read(&path).unwrap();
                files.push(json!({
                    "path": path.strip_prefix(snapshot).unwrap(),
                    "size": content.len(),
                    "sha256": sha256(&content),
                }));
            }
        }
        let stores: Vec<_> = STORES
            .iter()
            .map(|kind| {
                let files: Vec<_> = files
                    .iter()
                    .filter(|file| {
                        let path = file["path"].as_str().unwrap();
                        let store = if path.ends_with(".bundle") {
                            "gitaly"
                        } else if path.contains("/uploads/") {
                            "uploads"
                        } else if path.contains("/secure/") {
                            "secure_files"
                        } else if path.contains("/generic-files/") || path.contains("/npm-files/") {
                            "packages"
                        } else if path.ends_with("/ci-history-files/6.bin") {
                            "ci_traces"
                        } else if path.contains("/ci-history-files/") {
                            "ci_artifacts"
                        } else if path.contains("/lfs/") {
                            "lfs"
                        } else {
                            "postgresql"
                        };
                        store == *kind
                    })
                    .collect();
                if files.is_empty() {
                    return json!({"kind": kind, "location": "none", "state": "empty"});
                }
                json!({
                    "kind": kind, "location": "lab", "state": "captured", "captured_at": TIME,
                    "files": files,
                })
            })
            .collect();
        let capture = json!({
            "format_version": 1, "source_instance": "ce-lab", "edition": "ce",
            "version": "19.6.2", "revision": "0123abcd", "schema_version": "20261112221109",
            "freeze": {"started_at": TIME, "ended_at": TIME},
            "stores": stores,
            "keys": [{"name": "db_key_base", "reference": "vault:lab/db_key_base"}],
        });
        let project = |id: i64, path: &str, namespace: i64, relations: Value| {
            json!({
                "kind": "project", "id": id, "path": path, "namespace_id": namespace,
                "repository_bytes": 1, "relations": relations,
            })
        };
        let mut fork = project(
            44,
            "bob/demo",
            20,
            json!({"project_members": relation(&["3", "4"])}),
        );
        fork["forked_from"] = json!(42);
        let mut grouped = project(
            43,
            "team/core/lib",
            3,
            json!({"issues": relation(&["401"]), "issue_notes": system_note("4010")}),
        );
        grouped["records"] = json!({"wiki": 1});
        let mut inventory = [
            json!({"kind": "namespace", "id": 10, "type": "user", "path": "alice", "owner_id": 1}),
            json!({"kind": "namespace", "id": 20, "type": "user", "path": "bob", "owner_id": 20}),
            json!({
                "kind": "namespace", "id": 2, "type": "group", "path": "team",
                "target_path": "crew",
            }),
            json!({
                "kind": "namespace", "id": 3, "type": "group", "path": "team/core",
                "parent_id": 2,
            }),
            project(
                42,
                "alice/demo",
                10,
                json!({
                    "project_members": relation(&["1", "2"]),
                    "issues": relation(&["400"]),
                    "issue_notes": system_note("4000"),
                    "labels": relation(&["7"]),
                    "merge_requests": relation(&["87"]),
                    "merge_request_links": relation(&["87:label:7"]),
                }),
            ),
            grouped,
            fork,
        ];
        change(&mut inventory);
        fs::write(snapshot.join("capture.json"), capture.to_string()).unwrap();
        let inventory_path = manifest.with_extension("ndjson");
        Self::rows(inventory_path.clone(), &inventory);
        checked(
            Command::new(env!("CARGO_BIN_EXE_forge-server"))
                .args(["plan-migration", "--capture"])
                .arg(snapshot.join("capture.json"))
                .arg("--inventory")
                .arg(&inventory_path)
                .arg("--output")
                .arg(manifest),
        );
    }
}

struct Target<'a> {
    source: &'a Source,
    root: PathBuf,
    db: Postgres,
}

impl<'a> Target<'a> {
    fn create(source: &'a Source, root: &Path, name: &str) -> Self {
        let root = root.join(name);
        fs::create_dir(&root).unwrap();
        Self {
            source,
            db: Postgres::start(&root),
            root,
        }
    }

    /// The snapshot maps source user 20 to this existing account.
    fn with_bob(source: &'a Source, root: &Path, name: &str) -> Self {
        let target = Self::create(source, root, name);
        checked(target.db.forge().args(["create-user", "bob"]));
        target
    }

    fn command(&self, report: &str) -> Command {
        let mut command = self.db.forge();
        command
            .args(["run-migration", "--group-owner", "alice", "--manifest"])
            .arg(&self.source.manifest)
            .args(["--approved-sha256", &self.source.approved, "--snapshot"])
            .arg(&self.source.snapshot)
            .arg("--repos")
            .arg(self.root.join("repos"))
            .arg("--report")
            .arg(self.root.join(report));
        command
    }

    fn report(&self, name: &str) -> Value {
        serde_json::from_slice(&fs::read(self.root.join(name)).unwrap()).unwrap()
    }

    fn completes(&self, name: &str) -> Value {
        checked(&mut self.command(name));
        let report = self.report(name);
        assert_eq!(report["status"], json!("verified_with_remaining_work"));
        report
    }

    fn refuses(&self, command: &mut Command, reason: &str) -> Output {
        let output = command.output().unwrap();
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(!output.status.success());
        assert!(stderr.contains(reason), "expected {reason:?} in {stderr}");
        output
    }

    fn interrupt_issue_import(&self) {
        sql(
            &self.db,
            "CREATE FUNCTION hold() RETURNS trigger LANGUAGE plpgsql AS
             $$ BEGIN PERFORM pg_sleep(60); RETURN NEW; END $$;
             CREATE TRIGGER hold BEFORE INSERT ON gitlab_issue_imports
             FOR EACH ROW EXECUTE FUNCTION hold()",
        );
        let mut child = self
            .command("killed.json")
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .process_group(0)
            .spawn()
            .unwrap();
        wait_for(30, "the issue import", || {
            assert!(
                child.try_wait().unwrap().is_none(),
                "the migration ended early"
            );
            let waiting = "SELECT count(*) FROM pg_stat_activity WHERE wait_event='PgSleep'";
            (sql(&self.db, waiting) == "1").then_some(())
        });
        child.kill().unwrap();
        child.wait().unwrap();
        sql(
            &self.db,
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity
             WHERE pid<>pg_backend_pid() AND datname=current_database()",
        );
        sql(
            &self.db,
            "DROP TRIGGER hold ON gitlab_issue_imports; DROP FUNCTION hold()",
        );
    }

    /// Identities, grants, content and refs. Generated issue and merge request IDs stay out: an
    /// interrupted transaction uses up IDs, and only the source ID and the IID are preserved.
    fn state(&self) -> String {
        let rows = sql(
            &self.db,
            "SELECT 'project',api_id::text,owner,name,visibility,ready::text FROM public.forge_projects
             UNION ALL SELECT 'member',p.api_id::text,m.username,m.role,'','' FROM members m
                 JOIN public.forge_projects p ON p.id=m.project_id
             UNION ALL SELECT 'group',full_path,kind,'','','' FROM namespaces
             UNION ALL SELECT 'grant',n.full_path,g.username,g.access_level::text,'','' FROM group_members g
                 JOIN namespaces n ON n.id=g.namespace_id
             UNION ALL SELECT 'issue',p.api_id::text,x.source_issue::text,i.iid::text,i.title,i.author
                 FROM issues i JOIN public.forge_projects p ON p.id=i.project_id
                 JOIN gitlab_issue_imports x ON x.issue_id=i.id
             UNION ALL SELECT 'review',p.api_id::text,x.source_review::text,r.iid::text,r.title,r.author
                 FROM reviews r JOIN public.forge_projects p ON p.id=r.project_id
                 JOIN gitlab_review_imports x ON x.review_id=r.id
             UNION ALL SELECT 'fork',c.api_id::text,p.api_id::text,'','','' FROM project_forks f
                 JOIN public.forge_projects c ON c.id=f.project_id JOIN public.forge_projects p ON p.id=f.parent_id
             UNION ALL SELECT 'link',r.iid::text,l.name,'','','' FROM review_labels x
                 JOIN project_labels l ON l.id=x.label_id
                 JOIN reviews r ON r.project_id=x.project_id AND r.iid=x.review_iid
             ORDER BY 1,2,3,4,5,6",
        );
        let refs: String = [42, 43, 44]
            .iter()
            .map(|project| {
                let id = sql(
                    &self.db,
                    &format!("SELECT id FROM public.forge_projects WHERE api_id={project}"),
                );
                let refs = checked(
                    Command::new("git")
                        .arg("--git-dir")
                        .arg(self.root.join(format!("repos/{id}.git")))
                        .args(["for-each-ref", "refs/heads", "refs/tags"]),
                );
                format!("{project}\n{}", String::from_utf8(refs).unwrap())
            })
            .collect();
        format!("{rows}\n{refs}")
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn resumes_an_interrupted_migration_to_the_same_result() {
    let root = tempfile::tempdir().unwrap();
    let source = Source::create(root.path());
    let control = Target::with_bob(&source, root.path(), "a");
    let report = control.completes("report.json");
    let stages: Vec<_> = report["steps"]
        .as_array()
        .unwrap()
        .iter()
        .map(|step| {
            format!(
                "{}:{}",
                step["stage"].as_str().unwrap(),
                step["subject"]["source_id"]
            )
        })
        .collect();
    assert_eq!(
        stages,
        [
            "accounts:null",
            "groups:2",
            "repository:42",
            "repository:43",
            "repository:44",
            "project_members:42",
            "project_members:44",
            "labels:42",
            "issues:42",
            "issues:43",
            "fork:44",
            "merge_requests:42",
        ]
    );
    let projects = report["projects"].as_array().unwrap();
    assert!(
        projects
            .iter()
            .all(|project| project["verified"] == json!(true))
    );
    assert_eq!(projects[1]["target_path"], json!("crew/core/lib"));
    assert_eq!(projects[1]["remaining"][0]["record_type"], json!("wiki"));
    assert_eq!(projects[0]["remaining"], json!([]));
    control.refuses(
        control.command("verify.json").arg("--verify-only"),
        "remaining work",
    );
    assert_eq!(control.report("verify.json")["ready_for_rehearsal"], false);

    // Kill the second run inside the first issue import.
    let target = Target::with_bob(&source, root.path(), "b");
    checked(target.db.forge().args(["create-user", "operator"]));
    target.interrupt_issue_import();
    assert_eq!(
        sql(&target.db, "SELECT count(*) FROM migration_checkpoints"),
        "8"
    );
    let report = target.completes("resumed.json");
    let resumed = |report: &Value| {
        let steps = report["steps"].as_array().unwrap();
        steps
            .iter()
            .filter(|step| step["progress"] == "resumed")
            .count()
    };
    assert_eq!(resumed(&report), 8);
    sql(
        &target.db,
        "DELETE FROM namespaces WHERE full_path='operator'",
    );
    assert_eq!(target.state(), control.state());

    let report = target.completes("again.json");
    assert_eq!(resumed(&report), 12);
    assert_eq!(target.state(), control.state());

    let (app, base) = serve(target.db.forge(), &target.root);
    let token = checked(target.db.forge().args(["rotate-token", "alice"]));
    let token = String::from_utf8(token).unwrap();
    let alice = GitAccount::with_token(&target.root, &base, "alice", token.trim());
    let api = Api::new(&base, &alice);
    for (id, path) in [(42, "alice%2Fdemo"), (43, "crew%2Fcore%2Flib")] {
        let project = api.get(&format!("/api/v4/projects/{id}"));
        assert_eq!(project["id"], json!(id));
        assert_eq!(
            api.get(&format!("/api/v4/projects/{path}"))["id"],
            json!(id)
        );
        let url = project["http_url_to_repo"].as_str().unwrap();
        let refs = checked(alice.git(&target.root).args(["ls-remote", url, "main"]));
        assert!(!refs.is_empty());
    }
    let created = api.post("/api/v4/projects", json!({"name": "next"}));
    assert_eq!(
        created["id"],
        json!(45),
        "the next ID follows the reserved ones"
    );
    target.refuses(&mut target.command("live.json"), "database is busy");
    drop(app);
}

#[test]
#[ignore = "requires local PostgreSQL executables and Git"]
fn refuses_to_resume_on_changed_inputs_or_targets() {
    let root = tempfile::tempdir().unwrap();
    let source = Source::create(root.path());
    let target = Target::with_bob(&source, root.path(), "a");
    target.completes("report.json");
    target.refuses(&mut target.command("report.json"), "already exists");
    let mut attempt = 0;
    let mut refuses = |reason: &str| {
        attempt += 1;
        let name = format!("refused-{attempt}.json");
        target.refuses(&mut target.command(&name), reason);
        assert_eq!(target.report(&name)["status"], json!("incomplete"));
    };

    sql(
        &target.db,
        "UPDATE members SET role='maintainer' WHERE username='bob'",
    );
    refuses("ProjectMembers records of project 42 are Changed");
    sql(
        &target.db,
        "UPDATE members SET role='writer' WHERE username='bob'",
    );
    for (table, field) in [
        ("members", "created_at"),
        ("gitlab_member_imports", "source_created_at"),
    ] {
        let update = |value: &str| {
            sql(
                &target.db,
                &format!(
                    "UPDATE {table} SET {field}={value} WHERE username='bob' AND project_id IS NOT NULL"
                ),
            );
        };
        update(&format!("{field}+INTERVAL '1 microsecond'"));
        refuses("ProjectMembers records of project 42 are Changed");
        update(&format!("'{TIME}'"));
    }
    sql(&target.db, "UPDATE issues SET title='edited'");
    refuses("Issues records of project 42 are Changed");
    sql(
        &target.db,
        "UPDATE issues i SET title='Issue '||r.source_issue FROM gitlab_issue_imports r
         WHERE r.issue_id=i.id",
    );
    let repository = sql(
        &target.db,
        "SELECT id FROM public.forge_projects WHERE api_id=44",
    );
    let repository = target.root.join(format!("repos/{repository}.git"));
    let git = |args: &[&str]| {
        checked(
            Command::new("git")
                .arg("--git-dir")
                .arg(&repository)
                .args(args),
        );
    };
    git(&["update-ref", "refs/heads/extra", "refs/heads/main"]);
    refuses("the repository of project 44 changed");
    git(&["update-ref", "-d", "refs/heads/extra"]);

    let link = "(SELECT id FROM public.forge_projects WHERE api_id=42)";
    sql(&target.db, "DELETE FROM project_forks");
    refuses("the fork link of project 44 was changed or removed");
    let other_parent = "(SELECT id FROM public.forge_projects WHERE api_id=43)";
    let relink = |parent: &str| {
        format!(
            "DELETE FROM project_forks;
             INSERT INTO project_forks(project_id,parent_id,creator,copied_repository)
             SELECT id,{parent},'bob',false FROM public.forge_projects WHERE api_id=44"
        )
    };
    sql(&target.db, &relink(other_parent));
    refuses("the fork link of project 44 was changed or removed");
    sql(&target.db, &relink(link));

    let mapping = source.snapshot.join("existing-accounts.tsv");
    let original = fs::read_to_string(&mapping).unwrap();
    fs::write(&mapping, "20\talice\n").unwrap();
    refuses("existing-accounts.tsv changed since the manifest was approved");
    fs::write(&mapping, original).unwrap();

    let labels = source.snapshot.join("projects/42/tree/labels.ndjson");
    let original = fs::read_to_string(&labels).unwrap();
    fs::write(&labels, original.replace("bug", "gub")).unwrap();
    refuses("changed since the manifest was approved");
    fs::write(&labels, original).unwrap();
    let unlisted = source.snapshot.join("projects/42/tree/releases.ndjson");
    fs::write(&unlisted, "").unwrap();
    refuses("is not listed in the approved manifest");
    fs::remove_file(&unlisted).unwrap();

    let storage = target.root.join("repos").display().to_string();
    let other = root.path().join("other-repos").display().to_string();
    let mut wrong_storage = altered(&target, &storage, &other);
    let mut wrong_digest = altered(&target, &source.approved, &"0".repeat(64));
    target.refuses(
        &mut wrong_storage,
        "started with a different repository storage",
    );
    target.refuses(&mut wrong_digest, "differs from the approved digest");
    target.completes("restored.json");
}

#[test]
#[ignore = "requires local PostgreSQL executables and Git"]
fn verified_group_grant_dates_must_match_the_snapshot_and_the_live_role() {
    let root = tempfile::tempdir().unwrap();
    let source = Source::create_with(
        root.path(),
        |snapshot| {
            Source::rows(
                snapshot.join("groups/2/3/members.ndjson"),
                &[json!({
                    "id":9,"source_id":3,"source_type":"Namespace","user_id":20,"access_level":30,
                    "created_at":"2024-01-02T02:00:00.123456+02:00"
                })],
            );
        },
        |_| {},
    );
    let target = Target::with_bob(&source, root.path(), "a");
    target.completes("initial.json");
    for (table, field, reason) in [
        (
            "group_members",
            "created_at",
            "direct grants differ from the import, first bob in group 3",
        ),
        (
            "gitlab_member_imports",
            "group_source_created_at",
            "imported memberships differ from the approved snapshot, first bob in group 3",
        ),
    ] {
        let update = |value: &str| {
            sql(
                &target.db,
                &format!(
                    "UPDATE {table} SET {field}={value} WHERE username='bob' AND namespace_id IS NOT NULL"
                ),
            );
        };
        update(&format!("{field}+INTERVAL '1 microsecond'"));
        target.refuses(&mut target.command(&format!("{table}.json")), reason);
        update("'2024-01-02T00:00:00.123456Z'");
    }
    target.completes("restored.json");
}

#[test]
#[ignore = "requires local PostgreSQL executables and Git"]
fn refuses_to_resume_on_unexpected_access_or_a_lost_source_project() {
    let root = tempfile::tempdir().unwrap();
    let source = Source::create(root.path());
    let target = Target::with_bob(&source, root.path(), "a");
    checked(target.db.forge().args(["create-user", "guest"]));
    target.completes("report.json");
    // Without its checkpoint the last import would run again.
    sql(
        &target.db,
        "DELETE FROM migration_checkpoints WHERE stage='merge_requests'",
    );
    let project = |id: i64| format!("(SELECT id FROM public.forge_projects WHERE api_id={id})");
    let group = |path: &str| format!("(SELECT id FROM namespaces WHERE full_path='{path}')");
    let member = |id: i64, name: &str| {
        let project = project(id);
        (
            format!(
                "INSERT INTO members(project_id,username,role) VALUES({project},'{name}','maintainer')"
            ),
            format!("DELETE FROM members WHERE project_id={project} AND username='{name}'"),
        )
    };
    let level = |path: &str, name: &str, change: &str, original: &str| {
        let place = format!("WHERE namespace_id={} AND username='{name}'", group(path));
        (
            format!("UPDATE group_members SET {change} {place}"),
            format!("UPDATE group_members SET {original} {place}"),
        )
    };
    let team = group("crew");
    let core = group("crew/core");
    let cases = [
        // Project 43 has no member export, project 42 has one.
        (member(43, "guest"), "guest in project 43"),
        (member(42, "guest"), "guest in project 42"),
        (
            (
                format!(
                    "INSERT INTO project_group_links(project_id,group_id,group_access)
                     VALUES({},{team},30)",
                    project(42)
                ),
                "DELETE FROM project_group_links".to_owned(),
            ),
            "group crew in project 42",
        ),
        (
            (
                format!("INSERT INTO group_members VALUES({team},'guest',50)"),
                "DELETE FROM group_members WHERE username='guest'".to_owned(),
            ),
            "guest in group 2",
        ),
        (
            (
                format!("DELETE FROM group_members WHERE namespace_id={core}"),
                format!("INSERT INTO group_members VALUES({core},'bob',30)"),
            ),
            "bob in group 3",
        ),
        (
            level("crew/core", "bob", "access_level=40", "access_level=30"),
            "bob in group 3",
        ),
        (
            level(
                "crew/core",
                "bob",
                "expires_at='2999-01-01'",
                "expires_at=NULL",
            ),
            "bob in group 3",
        ),
        (
            level("crew", "alice", "access_level=40", "access_level=50"),
            "alice in group 2",
        ),
    ];
    let refuses = |name: &str, reason: &str| {
        target.refuses(&mut target.command(name), reason);
        let report = target.report(name);
        assert_eq!(report["status"], json!("incomplete"));
        let steps = report["steps"].as_array().unwrap();
        assert!(steps.iter().all(|step| step["progress"] == "pending"));
    };
    for (index, ((change, restore), named)) in cases.iter().enumerate() {
        sql(&target.db, change);
        refuses(
            &format!("grant-{index}.json"),
            &format!("1 direct grants differ from the import, first {named};"),
        );
        sql(&target.db, restore);
    }
    target.completes("restored.json");

    // A separate import adds a grant together with a matching receipt.
    checked(target.db.forge().args(["create-user", "carol"]));
    let users = root.path().join("other-users.tsv");
    fs::write(&users, "20\tbob\n77\tcarol\n").unwrap();
    let extra = |id: i64, kind: &str| {
        json!({
            "id": 50, "source_id": id, "source_type": kind, "user_id": 77, "access_level": 40,
        })
    };
    let import = |command: &str, source: &Path, target_options: &[&str]| {
        checked(
            target
                .db
                .forge()
                .arg(command)
                .arg("--source")
                .arg(source)
                .arg("--users")
                .arg(&users)
                .args(target_options),
        );
    };
    let undo = "DELETE FROM members WHERE username='carol';
                DELETE FROM group_members WHERE username='carol';
                DELETE FROM gitlab_member_imports WHERE username='carol'";
    let unexplained = |place: &str| {
        format!("1 imported memberships differ from the approved snapshot, first carol in {place};")
    };
    for (id, owner, name) in [(43, "crew/core", "lib"), (42, "alice", "demo")] {
        let file = root.path().join(format!("members-{id}.ndjson"));
        Source::rows(file.clone(), &[extra(id, "Project")]);
        let source_project = id.to_string();
        let options = [
            "--owner",
            owner,
            "--name",
            name,
            "--source-project",
            &source_project,
        ];
        import("import-project-members", &file, &options);
        refuses(
            &format!("import-{id}.json"),
            &format!("1 ProjectMembers records of project {id} are Changed"),
        );
        sql(&target.db, undo);
    }
    let groups = root.path().join("other-groups");
    fs::create_dir_all(groups.join("2")).unwrap();
    for file in ["_all.ndjson", "2.json", "3.json"] {
        fs::copy(
            source.snapshot.join("groups/2").join(file),
            groups.join(file),
        )
        .unwrap();
    }
    Source::rows(groups.join("2/members.ndjson"), &[extra(2, "Namespace")]);
    let options = ["--owner", "alice", "--source-root", "2", "--path", "crew"];
    import("import-groups", &groups, &options);
    refuses("import-groups.json", &unexplained("group 2"));
    sql(&target.db, undo);

    // The same holds for any other record, here an issue in a project without members.
    let file = root.path().join("issues-43.ndjson");
    let issue = json!({
        "id": 499, "iid": 99, "project_id": 43, "title": "Added later", "state": "opened",
        "confidential": false, "author_id": 20, "created_at": TIME, "updated_at": TIME,
    });
    Source::rows(file.clone(), &[issue]);
    let options = [
        "--owner",
        "crew/core",
        "--name",
        "lib",
        "--source-project",
        "43",
    ];
    import("import-issues", &file, &options);
    refuses("issue.json", "1 Issues records of project 43 are Changed");
    sql(&target.db, "DELETE FROM issues WHERE title='Added later'");

    // A finished step cannot lose a grant together with its receipt either.
    sql(
        &target.db,
        "CREATE TABLE lost AS SELECT * FROM gitlab_member_imports WHERE namespace_id IS NOT NULL;
         DELETE FROM gitlab_member_imports WHERE namespace_id IS NOT NULL;
         DELETE FROM group_members WHERE username='bob'",
    );
    refuses(
        "lost.json",
        "1 imported memberships differ from the approved snapshot, first bob in group 3;",
    );
    sql(
        &target.db,
        &format!(
            "INSERT INTO gitlab_member_imports SELECT * FROM lost; DROP TABLE lost;
             INSERT INTO group_members VALUES({core},'bob',30)"
        ),
    );
    target.completes("imports.json");

    // The parent link of the fork stays valid, only the merge request loses its source.
    sql(
        &target.db,
        "CREATE TABLE saved AS SELECT review_id,source_project_id,initial_sha FROM review_sources;
         DELETE FROM review_sources",
    );
    assert_eq!(sql(&target.db, "SELECT count(*) FROM saved"), "1");
    assert_eq!(sql(&target.db, "SELECT count(*) FROM project_forks"), "1");
    refuses(
        "source.json",
        "MergeRequests records of project 42 are Changed",
    );
    sql(
        &target.db,
        "INSERT INTO review_sources(review_id,source_project_id,initial_sha) SELECT * FROM saved;
         DROP TABLE saved",
    );
    target.completes("complete.json");
}

fn namespace_plan(source: &Source) -> Command {
    let mut plan = Command::new(env!("CARGO_BIN_EXE_forge-server"));
    plan.env_remove("DATABASE_URL")
        .args([
            "run-migration",
            "--plan",
            "--check-namespace-ids",
            "--manifest",
        ])
        .arg(&source.manifest)
        .args(["--approved-sha256", &source.approved, "--snapshot"])
        .arg(&source.snapshot);
    plan
}

#[test]
#[ignore = "requires Git"]
fn checks_review_version_inventory_before_opening_the_target() {
    // Each snapshot is approved with its own file digests. Only the separate
    // inventory can detect an earlier omission from both arrays.
    let check = |review: Option<Value>, versions: Option<Value>, reason: Option<&str>| {
        let root = tempfile::tempdir().unwrap();
        let source = Source::create_with(
            root.path(),
            |snapshot| {
                if let Some(row) = &review {
                    let path = snapshot.join("projects/43/tree/merge_requests.ndjson");
                    Source::rows(path, std::slice::from_ref(row));
                }
            },
            |inventory| {
                let relations = &mut inventory[5]["relations"];
                if review.is_some() {
                    relations["merge_requests"] = relation(&["61"]);
                }
                if let Some(expected) = versions {
                    relations["merge_request_diff_versions"] = expected;
                }
            },
        );
        let command = || {
            let mut cmd = Command::new(env!("CARGO_BIN_EXE_forge-server"));
            cmd.env_remove("DATABASE_URL")
                .args(["run-migration", "--manifest"])
                .arg(&source.manifest)
                .args(["--approved-sha256", &source.approved, "--snapshot"])
                .arg(&source.snapshot);
            cmd
        };
        let mut plan = command();
        plan.arg("--plan");
        if let Some(reason) = reason {
            let report = root.path().join("report.json");
            let mut run = command();
            run.arg("--report").arg(&report);
            for mut cmd in [plan, run] {
                let output = cmd.output().unwrap();
                let error = String::from_utf8_lossy(&output.stderr);
                assert!(
                    !output.status.success() && error.contains(reason),
                    "{error}"
                );
            }
            assert!(!report.exists());
        } else {
            checked(&mut plan);
        }
    };
    let review = |ids: &[i64]| {
        let diffs: Vec<_> = ids
            .iter()
            .map(|id| json!({"id":id,"merge_request_id":61,"project_id":43}))
            .collect();
        json!({"id":61,"target_project_id":43,"source_project_id":43,"state":"closed",
               "latest_merge_request_diff_id":ids.last(),"inline_diff_ids":ids,"inline_diffs":diffs})
    };
    let both = || Some(relation(&["61:84", "61:101"]));
    check(Some(review(&[84, 101])), both(), None);
    check(Some(review(&[101])), None, None);
    check(None, Some(relation(&[])), None);
    let empty = || Some(relation(&[]));
    check(Some(json!({"id":61,"target_project_id":43})), empty(), None);
    for target in [json!(0), json!(99), Value::Null] {
        let mut outside = review(&[84, 101]);
        outside["target_project_id"] = target;
        check(Some(outside), empty(), None);
    }
    check(Some(json!({"id":61})), empty(), None);
    let mut invalid = review(&[84, 101]);
    invalid["inline_diff_ids"] = Value::Null;
    check(Some(invalid), both(), Some("invalid merge request diff"));
    let mut none = review(&[]);
    none["latest_merge_request_diff_id"] = json!(101);
    check(Some(none), empty(), Some("invalid merge request diff"));
    let mut legacy = review(&[101]);
    legacy.as_object_mut().unwrap().remove("inline_diff_ids");
    let single = || Some(relation(&["61:101"]));
    check(
        Some(legacy.clone()),
        single(),
        Some("invalid merge request diff"),
    );
    legacy["state"] = json!("opened");
    check(Some(legacy), single(), None);
    let mut wrong_empty = relation(&["61:84"]);
    wrong_empty["records"] = json!(0);
    check(None, Some(wrong_empty), Some("version identities"));
    check(None, both(), Some("merge_requests.ndjson"));
    check(Some(review(&[101])), both(), Some("version count"));
    check(Some(review(&[85, 101])), both(), Some("version identities"));
    check(Some(review(&[84, 84])), both(), Some("inline diff IDs"));
    check(
        Some(review(&[101])),
        Some(relation(&[])),
        Some("version count"),
    );
    let mut wrong = review(&[84, 101]);
    wrong["inline_diffs"][0]["merge_request_id"] = json!(62);
    check(Some(wrong), both(), Some("invalid merge request diff"));
    let mut missing = review(&[84, 101]);
    missing["inline_diffs"].as_array_mut().unwrap().remove(0);
    check(Some(missing), both(), Some("inline diff IDs"));
}

#[test]
#[ignore = "requires Git"]
fn reports_fresh_namespace_id_collisions_offline() {
    let root = tempfile::tempdir().unwrap();
    let source = Source::create_with(
        root.path(),
        |snapshot| {
            fs::remove_file(snapshot.join("existing-accounts.tsv")).unwrap();
            let file = snapshot.join("accounts.ndjson");
            let blocked = json!({"id":30,"username":"former","state":"blocked"});
            let active = fs::read_to_string(&file).unwrap();
            fs::write(&file, format!("{blocked}\n{active}")).unwrap();
        },
        |_| {},
    );
    let output = namespace_plan(&source).output().unwrap();
    assert!(!output.status.success());
    // Personal namespace IDs 1, 2 and 3 would occupy both the root and its subgroup.
    assert_eq!(
        serde_json::from_slice::<Value>(&output.stdout).unwrap(),
        json!({"group_collisions":2,"personal_id_changes":2,"unlisted_accounts":1})
    );
    fs::write(source.snapshot.join("accounts.ndjson"), "").unwrap();
    let changed = namespace_plan(&source).output().unwrap();
    assert!(!changed.status.success());
    assert!(changed.stdout.is_empty());
    assert!(String::from_utf8_lossy(&changed.stderr).contains("changed since the manifest"));
}

#[test]
#[ignore = "requires Git"]
fn refuses_a_restricted_personal_owner_before_reporting_namespace_ids() {
    let root = tempfile::tempdir().unwrap();
    let source = Source::create_with(
        root.path(),
        |snapshot| {
            fs::remove_file(snapshot.join("existing-accounts.tsv")).unwrap();
            Source::rows(
                snapshot.join("accounts.ndjson"),
                &[
                    json!({"id":1,"username":"alice","state":"blocked"}),
                    json!({"id":20,"username":"bob","state":"active"}),
                ],
            );
        },
        |_| {},
    );
    let output = namespace_plan(&source).output().unwrap();
    assert!(!output.status.success());
    assert!(output.stdout.is_empty());
    assert!(String::from_utf8_lossy(&output.stderr).contains("inactive namespace owner"));
}

#[test]
#[ignore = "requires Git"]
fn user_and_group_can_share_a_number_in_different_id_spaces() {
    let root = tempfile::tempdir().unwrap();
    let source = Source::create_with(
        root.path(),
        |snapshot| {
            fs::remove_file(snapshot.join("existing-accounts.tsv")).unwrap();
            let tree = snapshot.join("groups/20");
            fs::rename(snapshot.join("groups/2"), &tree).unwrap();
            fs::rename(tree.join("2.json"), tree.join("20.json")).unwrap();
            fs::write(tree.join("_all.ndjson"), "20\n3\n").unwrap();
            for (file, field) in [("20.json", "id"), ("3.json", "parent_id")] {
                let path = tree.join(file);
                let mut group: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
                group[field] = json!(20);
                fs::write(path, group.to_string()).unwrap();
            }
        },
        |rows| {
            // User 20 owns namespace 2. Group 20 is a different resource.
            rows[0]["id"] = json!(1);
            rows[1]["id"] = json!(2);
            rows[2]["id"] = json!(20);
            rows[3]["parent_id"] = json!(20);
            rows[4]["namespace_id"] = json!(1);
            rows[6]["namespace_id"] = json!(2);
        },
    );
    let output = checked(&mut namespace_plan(&source));
    assert_eq!(
        serde_json::from_slice::<Value>(&output).unwrap(),
        json!({"group_collisions":0,"personal_id_changes":0,"unlisted_accounts":0})
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables and Git"]
fn stops_on_an_occupied_project_id_and_prints_a_plan_offline() {
    let root = tempfile::tempdir().unwrap();
    let source = Source::create(root.path());
    let target = Target::with_bob(&source, root.path(), "a");
    checked(target.db.forge().args(["create-user", "local"]));
    sql(
        &target.db,
        "INSERT INTO public.projects(storage_id,owner,path,default_branch,id) OVERRIDING SYSTEM VALUE
         VALUES(gen_random_uuid(),'local','taken','main',43)",
    );
    target.refuses(
        &mut target.command("report.json"),
        "source project ID is already in use",
    );
    let report = target.report("report.json");
    let failed: Vec<_> = report["steps"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|step| step["progress"] == "failed")
        .map(|step| step["subject"]["source_id"].clone())
        .collect();
    assert_eq!(failed, [json!(43)]);
    assert_eq!(
        sql(
            &target.db,
            "SELECT f.name FROM public.forge_projects f
             JOIN public.projects p ON p.storage_id=f.id AND p.path=f.name AND p.id=f.api_id
             WHERE p.id=43 AND p.owner='local'"
        ),
        "taken"
    );

    let unknown = namespace_plan(&source).output().unwrap();
    assert!(!unknown.status.success());
    assert!(unknown.stdout.is_empty());
    assert!(String::from_utf8_lossy(&unknown.stderr).contains("existing accounts require"));

    let plan = checked(
        Command::new(env!("CARGO_BIN_EXE_forge-server"))
            .env_remove("DATABASE_URL")
            .args(["run-migration", "--plan", "--manifest"])
            .arg(&source.manifest)
            .args(["--approved-sha256", &source.approved, "--snapshot"])
            .arg(&source.snapshot),
    );
    let plan: Value = serde_json::from_slice(&plan).unwrap();
    let plan = plan.as_array().unwrap();
    assert_eq!(plan.len(), 12);
    assert_eq!(plan[3]["target_path"], "crew/core/lib");
    assert_eq!(plan[3]["depends_on"][0]["subject"]["source_id"], 2);
    assert_eq!(plan[10]["depends_on"][1]["stage"], "repository");
    assert_eq!(plan[10]["depends_on"][1]["subject"]["source_id"], 42);
    assert_eq!(plan[11]["depends_on"][1]["stage"], "fork");
    assert_eq!(plan[11]["depends_on"][1]["subject"]["source_id"], 44);
}

/// Replace the values of a complete command, as clap rejects a repeated option.
fn altered(target: &Target, from: &str, to: &str) -> Command {
    let mut command = target.db.forge();
    command.args(
        target
            .command("altered.json")
            .get_args()
            .map(|argument| argument.to_str().unwrap().replace(from, to)),
    );
    command
}

#[test]
#[ignore = "requires local PostgreSQL executables and Git"]
fn rejects_an_unapproved_manifest_before_it_opens_the_schema() {
    let root = tempfile::tempdir().unwrap();
    let source = Source::create(root.path());
    let target = Target::create(&source, root.path(), "a");
    let mut newer: Value = serde_json::from_slice(&fs::read(&source.manifest).unwrap()).unwrap();
    newer["format_version"] = json!(2);
    let content = newer.to_string();
    let path = root.path().join("newer.json");
    fs::write(&path, &content).unwrap();
    let mut wrong_version = target.db.forge();
    wrong_version
        .args(["run-migration", "--manifest"])
        .arg(&path)
        .args(["--approved-sha256", &sha256(&content), "--snapshot"])
        .arg(&source.snapshot)
        .arg("--report")
        .arg(target.root.join("newer-report.json"));
    // Spaces after the document change neither its meaning nor its approval.
    let mut content = fs::read(&source.manifest).unwrap();
    content.resize(4 * 1024 * 1024 + 1, b' ');
    let oversized = root.path().join("oversized.json");
    fs::write(&oversized, &content).unwrap();
    let mut too_large = target.db.forge();
    too_large
        .args(["run-migration", "--group-owner", "alice", "--manifest"])
        .arg(&oversized)
        .args(["--approved-sha256", &sha256(&content), "--snapshot"])
        .arg(&source.snapshot)
        .arg("--repos")
        .arg(target.root.join("repos"))
        .arg("--report")
        .arg(target.root.join("oversized-report.json"));
    let mut unknown_finding = target.command("unknown.json");
    unknown_finding.args(["--accept-finding", "no_projects:inventory"]);
    let mut mapped = target.command("mapped.json");
    mapped.args(["--accept-finding", "unmapped_group_member:3/9"]);
    for (mut command, reason) in [
        (mapped, "has no finding unmapped_group_member:3/9"),
        (
            altered(&target, &source.approved, &"0".repeat(64)),
            "differs from the approved digest",
        ),
        (wrong_version, "unsupported manifest version 2"),
        (too_large, "source manifest exceeds 4 MiB"),
        (unknown_finding, "has no finding no_projects:inventory"),
    ] {
        target.refuses(&mut command, reason);
        let tables = "SELECT count(*) FROM pg_tables WHERE schemaname='public'";
        assert_eq!(sql(&target.db, tables), "0", "{reason}");
        assert!(!target.root.join("repos").exists());
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables and Git"]
fn verifies_a_lost_fork_link_only_after_an_explicit_decision() {
    let root = tempfile::tempdir().unwrap();
    let source = Source::create_with(
        root.path(),
        |_| {},
        |inventory| {
            // The parent of project 42 stays behind, and nothing else is left to import.
            for project in inventory {
                if project["id"] == json!(42) && project["kind"] == "project" {
                    project["forked_from"] = json!(7);
                }
                if project["kind"] == "project" {
                    project["records"] = json!({});
                }
            }
        },
    );
    let target = Target::with_bob(&source, root.path(), "a");
    let run = |name: &str, accepted: &[&str]| {
        checked(target.command(name).args(accepted));
        target.report(name)
    };
    let report = run("undecided.json", &[]);
    assert_eq!(report["status"], json!("verified_with_remaining_work"));
    let finding = &report["findings"][0];
    assert_eq!(finding["code"], json!("fork_parent_outside_plan"));
    assert_eq!(finding["subject"], json!("alice/demo"));
    assert_eq!(finding["accepted"], json!(false));
    let decision = ["--accept-finding", "fork_parent_outside_plan:alice/demo"];
    let report = run("decided.json", &decision);
    assert_eq!(report["findings"][0]["accepted"], json!(true));
    assert_eq!(report["status"], json!("verified"));
}

#[test]
#[ignore = "requires local PostgreSQL executables and Git"]
fn verifies_direct_and_inherited_guests_without_repository_access() {
    let root = tempfile::tempdir().unwrap();
    let source = Source::create_with(
        root.path(),
        |snapshot| {
            let append = |file: &str, row: Value| {
                let path = snapshot.join(file);
                let rows = fs::read_to_string(&path).unwrap() + &format!("{row}\n");
                fs::write(path, rows).unwrap();
            };
            append(
                "accounts.ndjson",
                json!({
                    "id": 30, "username": "carol", "name": "Carol", "state": "active",
                    "user_type": 0, "external": false,
                }),
            );
            let guest = |id, source, kind: &str, created: &str| {
                json!({
                    "id": id, "source_id": source, "source_type": kind, "user_id": 30,
                    "access_level": 10, "created_at": created, "expires_at": "2099-12-31",
                })
            };
            let inherited = guest(10, 3, "Namespace", "2024-01-02T03:00:00.000001+03:00");
            append("groups/2/3/members.ndjson", inherited);
            let direct = guest(5, 42, "Project", TIME);
            append("projects/42/tree/project_members.ndjson", direct);
        },
        |inventory| {
            for project in inventory {
                if project["kind"] == "project" {
                    project["records"] = json!({});
                    if project["id"] == 42 {
                        project["relations"]["project_members"] = relation(&["1", "2", "5"]);
                    }
                }
            }
        },
    );
    let target = Target::with_bob(&source, root.path(), "a");
    checked(&mut target.command("first.json"));
    checked(target.command("proof.json").arg("--verify-only"));
    assert_eq!(target.report("proof.json")["ready_for_rehearsal"], true);
    let grants = "SELECT api_id,role,direct_level,group_level FROM project_membership
                  WHERE actor='carol' AND api_id IN (42,43) ORDER BY api_id";
    assert_eq!(sql(&target.db, grants), "42|guest|10|\n43|guest||10");
    let readable = "SELECT count(*) FROM project_access WHERE actor='carol' AND api_id IN (42,43)";
    assert_eq!(sql(&target.db, readable), "0");
    // Distinguish grants to the same user even after the live memberships are revoked.
    let receipts = "SELECT count(*) FROM gitlab_member_imports WHERE username='carol'
                    AND access_level=10 AND expires_at='2099-12-31'
                    AND ((source_container=42 AND source_created_at='2024-01-02T00:00:00Z')
                      OR (source_container=3 AND group_source_created_at='2024-01-02T00:00:00.000001Z'))";
    assert_eq!(sql(&target.db, receipts), "2");
    let change = |column: &str| {
        let query = format!("UPDATE members SET {column} WHERE username='carol'");
        sql(&target.db, &query);
    };
    for role in ["planner", "reader"] {
        change(&format!("role='{role}'"));
        target.refuses(
            target.command(&format!("{role}.json")).arg("--verify-only"),
            "ProjectMembers records of project 42 are Changed",
        );
    }
    change("role='guest',expires_at=NULL");
    target.refuses(
        target.command("extended.json").arg("--verify-only"),
        "ProjectMembers records of project 42 are Changed",
    );
    change("expires_at='2099-12-31'");
    sql(
        &target.db,
        "DELETE FROM group_members WHERE username='carol'",
    );
    target.refuses(&mut target.command("retry.json"), "carol in group 3");
    assert_eq!(sql(&target.db, grants), "42|guest|10|");
    let members = "SELECT count(*) FROM members WHERE username='carol'";
    sql(&target.db, "DELETE FROM members WHERE username='carol'");
    let users = root.path().join("users.tsv");
    fs::write(&users, "1\talice\n20\tbob\n30\tcarol\n").unwrap();
    let file = source
        .snapshot
        .join("projects/42/tree/project_members.ndjson");
    let mut import = target.db.forge();
    import.args([
        "import-project-members",
        "--owner",
        "alice",
        "--name",
        "demo",
        "--source-project",
        "42",
    ]);
    checked(import.arg("--users").arg(users).arg("--source").arg(file));
    assert_eq!(sql(&target.db, members), "0");
    assert_eq!(sql(&target.db, receipts), "2");
}

#[test]
#[ignore = "requires local PostgreSQL executables and Git"]
fn skipped_group_members_need_individual_decisions_on_every_run() {
    let root = tempfile::tempdir().unwrap();
    let source = Source::create_with(
        root.path(),
        |snapshot| {
            let member = |id, user, level| {
                json!({
                    "id": id, "source_id": 3, "source_type": "Namespace", "user_id": user,
                    "access_level": level,
                })
            };
            let mut restricted = member(10, 20, 10);
            restricted["forge_import_restricted"] = json!(true);
            Source::rows(
                snapshot.join("groups/2/3/members.ndjson"),
                &[member(9, 99, 30), restricted],
            );
            // The first member is an author whom the source has blocked.
            let accounts = snapshot.join("accounts.ndjson");
            let blocked = json!({"id": 99, "username": "gone", "state": "blocked"});
            let rows = fs::read_to_string(&accounts).unwrap() + &format!("{blocked}\n");
            fs::write(accounts, rows).unwrap();
        },
        |inventory| {
            for project in inventory {
                if project["kind"] == "project" {
                    project["records"] = json!({});
                }
            }
        },
    );
    let target = Target::with_bob(&source, root.path(), "a");
    let report = target.completes("first.json");
    let findings = &report["findings"];
    assert_eq!(findings.as_array().unwrap().len(), 2);
    assert_eq!(findings[0]["code"], "unmapped_group_member");
    assert_eq!(findings[0]["subject"], "3/9");
    assert_eq!(findings[1]["code"], "restricted_group_member");
    assert_eq!(findings[1]["subject"], "3/10");

    let one = ["--accept-finding", "unmapped_group_member:3/9"];
    let other = ["--accept-finding", "restricted_group_member:3/10"];
    checked(target.command("one.json").args(one));
    let report = target.report("one.json");
    assert_eq!(report["status"], "verified_with_remaining_work");
    assert_eq!(report["findings"][0]["accepted"], true);
    assert_eq!(report["findings"][1]["accepted"], false);

    checked(target.command("both.json").args(one).args(other));
    assert_eq!(target.report("both.json")["status"], "verified");
    assert_eq!(target.completes("resume.json")["findings"], *findings);
    let members = "SELECT count(*) FROM group_members m JOIN namespaces n ON n.id=m.namespace_id
                   WHERE n.full_path='crew/core'";
    assert_eq!(sql(&target.db, members), "0");
}

#[test]
#[ignore = "requires local PostgreSQL executables and Git"]
fn a_member_kept_blocked_on_the_target_can_be_accepted_on_every_run() {
    let root = tempfile::tempdir().unwrap();
    let carol = |state: &str| {
        json!({
            "id": 30, "username": "carol", "name": "Carol", "state": state, "user_type": 0,
            "external": false,
        })
    };
    let source = Source::create_with(
        root.path(),
        |snapshot| {
            let accounts = snapshot.join("accounts.ndjson");
            let rows = fs::read_to_string(&accounts).unwrap() + &format!("{}\n", carol("active"));
            fs::write(accounts, rows).unwrap();
            let member = json!({
                "id": 11, "source_id": 3, "source_type": "Namespace", "user_id": 30,
                "access_level": 30,
            });
            Source::rows(snapshot.join("groups/2/3/members.ndjson"), &[member]);
            fs::remove_file(snapshot.join("projects/42/tree/merge_requests.ndjson")).unwrap();
        },
        |inventory| {
            for project in inventory {
                if project["kind"] == "project" {
                    project["records"] = json!({});
                    let relations = project["relations"].as_object_mut().unwrap();
                    relations.remove("merge_requests");
                    relations.remove("merge_request_links");
                }
            }
        },
    );
    let earlier = root.path().join("earlier.ndjson");
    Source::rows(earlier.clone(), &[carol("blocked")]);
    let target = |name| {
        let target = Target::with_bob(&source, root.path(), name);
        let mut import = target.db.forge();
        import.args(["import-accounts", "--source-instance", "ce-lab", "--source"]);
        checked(import.arg(&earlier));
        target
    };
    let decision = ["--accept-finding", "unmapped_group_member:3/11"];
    let verified = |target: &Target, name: &str| {
        checked(target.command(name).args(decision));
        let report = target.report(name);
        assert_eq!(report["status"], "verified");
        let proof = format!("proof-{name}");
        checked(target.command(&proof).arg("--verify-only").args(decision));
        assert_eq!(target.report(&proof)["ready_for_rehearsal"], true);
        assert_eq!(report["findings"].as_array().unwrap().len(), 1);
        assert_eq!(report["findings"][0]["accepted"], true);
        let access = "SELECT blocked,(SELECT count(*) FROM group_members WHERE username='carol')
                      FROM accounts WHERE username='carol'";
        assert_eq!(sql(&target.db, access), "t|0");
    };

    // The operator follows the report of the first run.
    let resumed = target("a");
    let finding = &resumed.completes("first.json")["findings"][0];
    assert_eq!(finding["code"], "unmapped_group_member");
    assert_eq!(finding["subject"], "3/11");
    let action = finding["action"].as_str().unwrap();
    assert!(
        action.contains("Source user 30 has no active account"),
        "{action}"
    );
    verified(&resumed, "resume.json");

    // The decision is already known before the first run.
    verified(&target("b"), "decided.json");
}

#[path = "run_migration/stores.rs"]
mod stores;

#[path = "run_migration/graph.rs"]
mod graph;
