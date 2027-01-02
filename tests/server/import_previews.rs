#[path = "import_previews/history.rs"]
mod history;

use crate::{Api, GitAccount, Postgres, TestProcess, checked, serve, wait_for};
use serde_json::{Value, json};
use sqlx::{Connection, PgConnection};
use std::{
    collections::BTreeMap,
    fs,
    path::{Path, PathBuf},
    process::{Child, Command, Output, Stdio},
};

const TIME: &str = "2024-01-02T00:00:00Z";
const DIGEST: &str = "0000000000000000000000000000000000000000000000000000000000000000";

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

/// The complete schema, every row and every sequence position.
fn database(db: &Postgres) -> String {
    let dump = checked(Command::new("pg_dump").arg(db.dsn.as_str()));
    String::from_utf8(dump)
        .unwrap()
        .lines()
        // Recent clients wrap a dump in a random token.
        .filter(|line| !line.starts_with("\\restrict") && !line.starts_with("\\unrestrict"))
        .map(|line| format!("{line}\n"))
        .collect()
}

/// Every path under the storage root with the contents of regular files.
fn storage(root: &Path) -> BTreeMap<PathBuf, Option<Vec<u8>>> {
    let mut entries = BTreeMap::new();
    let mut pending = vec![root.to_owned()];
    while let Some(directory) = pending.pop() {
        for entry in fs::read_dir(directory).unwrap() {
            let entry = entry.unwrap();
            let kind = entry.file_type().unwrap();
            if kind.is_dir() {
                pending.push(entry.path());
            }
            let content = kind.is_file().then(|| fs::read(entry.path()).unwrap());
            entries.insert(entry.path(), content);
        }
    }
    entries
}

fn rejected(output: &Output, reason: &str) {
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(!output.status.success(), "accepted, expected {reason:?}");
    assert!(stderr.contains(reason), "expected {reason:?} in {stderr}");
}

fn rows(path: &Path, rows: &[Value]) {
    let text: String = rows.iter().map(|row| format!("{row}\n")).collect();
    fs::write(path, text).unwrap();
}

/// Each command that promises to leave its target unchanged, with syntactically valid arguments.
fn read_only_commands(root: &Path) -> Vec<Vec<String>> {
    let missing = root.join("nonexistent").display().to_string();
    let missing = missing.as_str();
    let target = ["--owner", "alice", "--name", "demo"];
    let export = ["--source-project", "42", "--source", missing];
    let command = |name: &str, options: &[&[&str]]| -> Vec<String> {
        std::iter::once(name)
            .chain(options.concat())
            .map(str::to_owned)
            .collect()
    };
    vec![
        command(
            "import-repository",
            &[&target, &["--source", missing, "--dry-run"]],
        ),
        command(
            "import-repository",
            &[&target, &["--verify-target", "--expect-snapshot", DIGEST]],
        ),
        command(
            "import-protected-branches",
            &[
                &target,
                &export,
                &["--source-instance", "ce-lab", "--verify-target"],
            ],
        ),
        command(
            "import-forks",
            &[&[
                "--actor",
                "alice",
                "--source",
                missing,
                "--projects",
                missing,
                "--dry-run",
            ]],
        ),
        command("import-merge-settings", &[&target, &export, &["--dry-run"]]),
        command(
            "import-project-policies",
            &[&target, &export, &["--dry-run"]],
        ),
        command(
            "import-releases",
            &[&target, &export, &["--users", missing, "--dry-run"]],
        ),
        command(
            "import-merge-requests",
            &[&target, &export, &["--users", missing, "--dry-run"]],
        ),
        command(
            "import-ci-history",
            &[
                &target,
                &export,
                &[
                    "--source-instance",
                    "ce-lab",
                    "--files",
                    missing,
                    "--preflight",
                ],
            ],
        ),
        command("audit-project-export", &[&target, &export]),
        command("check-lfs", &[&target]),
    ]
}

#[test]
#[ignore = "requires local PostgreSQL executables"]
fn incompatible_project_schema_is_untouched() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let repos = root.path().join("repos");
    let log = root.path().join("app.log");
    sql(
        &db,
        "CREATE TABLE projects (id bigint PRIMARY KEY);
         INSERT INTO projects VALUES (42)",
    );
    let before = database(&db);
    let reason = "incompatible schema: projects.id is bigint, GitCrab requires UUID storage_id and a verified migration history";
    for _ in 0..2 {
        let mut server = TestProcess::start(
            db.forge()
                .env_remove("FORGE_SSH_LISTEN")
                .args(["serve", "--listen", "127.0.0.1:0", "--repos"])
                .arg(&repos),
            &log,
        );
        let status = wait_for(10, "startup to reject the target schema", || {
            server.0.try_wait().unwrap()
        });
        assert!(!status.success());
        assert_eq!(
            sql(&db, "SELECT to_regclass('_sqlx_migrations') IS NULL"),
            "t"
        );
        assert!(database(&db) == before, "serve changed the target");
        assert!(!repos.exists());
        assert!(fs::read_to_string(&log).unwrap().contains(reason));

        rejected(
            &db.forge().args(["create-user", "alice"]).output().unwrap(),
            reason,
        );
        assert!(database(&db) == before, "create-user changed the target");
    }
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables"]
async fn read_only_commands_never_create_or_upgrade_a_schema() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    let commands = read_only_commands(root.path());
    let refuse_all = |reason: &str| {
        let before = database(&db);
        for args in &commands {
            rejected(&db.forge().args(args).output().unwrap(), reason);
            assert!(database(&db) == before, "{args:?} changed the target");
        }
    };
    refuse_all("no GitCrab schema");
    assert_eq!(
        sql(
            &db,
            "SELECT count(*) FROM pg_tables WHERE schemaname='public'"
        ),
        "0"
    );

    let schema = gitcrab_schema::migrator();
    let pending = schema
        .iter()
        .filter(|m| m.migration_type.is_up_migration() && m.version > 402)
        .count();
    history::apply_through(&db, 402).await?;
    refuse_all(&format!("missing {pending} migrations"));

    // An ordinary write still upgrades the schema.
    checked(db.forge().args(["create-user", "alice"]));
    assert_eq!(
        sql(&db, "SELECT count(*) FROM _sqlx_migrations WHERE success"),
        schema
            .iter()
            .filter(|m| m.migration_type.is_up_migration())
            .count()
            .to_string()
    );

    // A read-only command waits for nobody and still respects an offline operation.
    let mut maintenance = PgConnection::connect(db.dsn.as_str()).await?;
    sqlx::query("SELECT pg_advisory_lock(x'466f726765'::bigint)")
        .execute(&mut maintenance)
        .await?;
    let blocked = db.forge().args(&commands[0]).output()?;
    rejected(&blocked, "database is busy");
    maintenance.close().await?;

    sql(
        &db,
        "UPDATE _sqlx_migrations SET checksum='\\x00' WHERE version=401",
    );
    refuse_all("migration 401 on the target database differs");
    sql(
        &db,
        "INSERT INTO _sqlx_migrations(version,description,success,checksum,execution_time)
         VALUES(999999,'future',true,'\\x00',0)",
    );
    refuse_all("unknown migration 999999");
    sql(
        &db,
        "UPDATE _sqlx_migrations SET success=false WHERE version=999999",
    );
    refuse_all("migration 999999 failed");
    Ok(())
}

struct Fixture {
    db: Postgres,
    root: PathBuf,
    repos: PathBuf,
    old: String,
    head: String,
}

impl Fixture {
    /// A project and its fork, each with a `topic` branch, on a stopped server.
    fn create(root: &Path) -> Self {
        let db = Postgres::start(root);
        let (app, base) = serve(db.forge(), root);
        let lead = GitAccount::create(&db, root, &base, "lead");
        let author = GitAccount::create(&db, root, &base, "author");
        let lead_api = Api::new(&base, &lead);
        let author_api = Api::new(&base, &author);
        let target = lead_api.post(
            "/api/v4/projects",
            json!({"name": "target", "initialize_with_readme": true}),
        );
        let target_id = target["id"].as_i64().unwrap();
        let author_id = author_api.get("/api/v4/user")["id"].as_i64().unwrap();
        let lead_id = lead_api.get("/api/v4/user")["id"].as_i64().unwrap();
        lead_api.expect(
            "POST",
            &format!("/api/v4/projects/{target_id}/members"),
            Some(json!({"user_id": author_id, "access_level": 30})),
            201,
        );
        let fork = author_api.post(
            &format!("/api/v4/projects/{target_id}/fork"),
            json!({"path": "source"}),
        );
        author_api.expect(
            "POST",
            &format!("/api/v4/projects/{}/members", fork["id"]),
            Some(json!({"user_id": lead_id, "access_level": 20})),
            201,
        );
        let clone = root.join("clone");
        let url = |project: &Value| project["http_url_to_repo"].as_str().unwrap().to_owned();
        checked(author.git(root).args(["clone", &url(&target)]).arg(&clone));
        let git = |args: &[&str]| {
            let output = checked(author.git(&clone).args(args));
            String::from_utf8(output).unwrap().trim().to_owned()
        };
        let old = git(&["rev-parse", "HEAD"]);
        git(&["switch", "-c", "topic"]);
        fs::write(clone.join("change"), "proposal\n").unwrap();
        git(&["add", "."]);
        git(&["commit", "-m", "Propose a change"]);
        git(&["tag", "v1"]);
        git(&["push", "origin", "topic", "v1"]);
        git(&["push", &url(&fork), "topic"]);
        let head = git(&["rev-parse", "HEAD"]);
        drop(app);
        fs::write(root.join("users.tsv"), "1\tlead\n66\tauthor\n").unwrap();
        fs::write(
            root.join("projects.tsv"),
            "91\tlead/target\n72\tauthor/source\n",
        )
        .unwrap();
        let repos = root.join("repos");
        // Previews must not depend on or create the shared staging directory.
        fs::remove_dir(repos.join(".forge-fork-staging")).unwrap();
        Self {
            db,
            root: root.to_owned(),
            repos,
            old,
            head,
        }
    }

    fn path(&self, name: &str) -> PathBuf {
        self.root.join(name)
    }

    fn import(&self, name: &str, source: &str) -> Command {
        let mut command = self.db.forge();
        command
            .args([name, "--owner", "lead", "--name", "target"])
            .args(["--source-project", "91", "--source"])
            .arg(self.path(source));
        command
    }

    fn import_reviews(&self) -> Command {
        let mut command = self.import("import-merge-requests", "reviews.ndjson");
        command
            .args(["--actor", "lead", "--users"])
            .arg(self.path("users.tsv"))
            .arg("--projects")
            .arg(self.path("projects.tsv"))
            .arg("--repos")
            .arg(&self.repos);
        command
    }

    fn import_releases(&self) -> Command {
        let mut command = self.import("import-releases", "releases.ndjson");
        command
            .arg("--users")
            .arg(self.path("users.tsv"))
            .arg("--repos")
            .arg(&self.repos);
        command
    }

    fn import_settings(&self) -> Command {
        let mut command = self.import("import-merge-settings", "project.json");
        command.arg("--repos").arg(&self.repos);
        command
    }

    fn import_policies(&self) -> Command {
        let mut command = self.import("import-project-policies", "tree");
        command.arg("--project-api").arg(self.path("policies.json"));
        command
    }

    fn import_forks(&self) -> Command {
        let mut command = self.db.forge();
        command
            .args(["import-forks", "--actor", "author", "--source"])
            .arg(self.path("forks.ndjson"))
            .arg("--projects")
            .arg(self.path("projects.tsv"));
        command
    }

    fn review(&self, id: i64, source_project: i64, target_branch_sha: &str) -> Value {
        json!({
            "id": id,
            "iid": id,
            "title": "Imported proposal",
            "source_branch": "topic",
            "target_branch": "main",
            "author_id": 66,
            "state": "opened",
            "source_project_id": source_project,
            "target_project_id": 91,
            "source_branch_sha": self.head,
            "target_branch_sha": target_branch_sha,
            "created_at": TIME,
            "updated_at": TIME,
            "notes": [{
                "id": id * 10,
                "project_id": 91,
                "noteable_type": "MergeRequest",
                "noteable_id": id,
                "system": false,
                "author_id": 1,
                "note": "Looks good",
                "created_at": TIME,
                "updated_at": TIME,
            }],
        })
    }

    /// Run a preview and require an identical database and storage tree afterwards.
    fn preview(&self, mut command: Command) -> Output {
        let database_before = database(&self.db);
        let storage_before = storage(&self.repos);
        let output = command.arg("--dry-run").output().unwrap();
        assert!(
            database(&self.db) == database_before,
            "{command:?} changed the database"
        );
        assert!(
            storage(&self.repos) == storage_before,
            "{command:?} changed the storage"
        );
        output
    }

    fn accepts(&self, command: Command, report: &str) {
        let output = self.preview(command);
        let stderr = String::from_utf8_lossy(&output.stderr);
        let stdout = String::from_utf8_lossy(&output.stdout);
        assert!(output.status.success(), "{stderr}");
        assert!(stdout.contains(report), "expected {report:?} in {stdout}");
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn previews_leave_ids_files_and_refs_unchanged_after_success_and_failure() {
    let root = tempfile::tempdir().unwrap();
    let fixture = Fixture::create(root.path());
    let next_ids = || {
        sql(
            &fixture.db,
            "SELECT last_value,is_called FROM reviews_api_id_seq
             UNION ALL SELECT last_value,is_called FROM issue_notes_id_seq",
        )
    };
    let untouched = next_ids();

    let reviews = fixture.path("reviews.ndjson");
    let valid = [
        fixture.review(3, 91, &fixture.old),
        fixture.review(5, 72, &fixture.old),
    ];
    rows(&reviews, &valid);
    fixture.accepts(
        fixture.import_reviews(),
        "dry run: 2 merge requests imported",
    );
    // The first record already consumed IDs when the second one fails.
    rows(
        &reviews,
        &[valid[0].clone(), fixture.review(7, 72, &fixture.head)],
    );
    rejected(
        &fixture.preview(fixture.import_reviews()),
        "does not match the exported SHA",
    );

    let releases = fixture.path("releases.ndjson");
    let release = json!({
        "tag": "v1", "name": "First", "author_id": 1, "sha": fixture.head, "project_id": 91,
        "created_at": TIME, "updated_at": TIME, "released_at": TIME,
    });
    rows(&releases, std::slice::from_ref(&release));
    fixture.accepts(fixture.import_releases(), "1 releases ready");
    let mut unavailable = release.clone();
    unavailable["tag"] = json!("v2");
    unavailable["sha"] = json!("1".repeat(40));
    rows(&releases, &[release.clone(), unavailable]);
    rejected(
        &fixture.preview(fixture.import_releases()),
        "references unavailable commit",
    );

    let settings = fixture.path("project.json");
    fs::write(&settings, r#"{"id":91,"squash_option":"always"}"#).unwrap();
    fixture.accepts(fixture.import_settings(), r#""dry_run":true"#);
    fs::write(&settings, r#"{"id":92,"squash_option":"always"}"#).unwrap();
    rejected(
        &fixture.preview(fixture.import_settings()),
        "source project ID does not match",
    );

    fs::create_dir(fixture.path("tree")).unwrap();
    let policies = fixture.path("policies.json");
    fs::write(&policies, r#"{"id":91,"lfs_enabled":false}"#).unwrap();
    fixture.accepts(fixture.import_policies(), r#""dry_run": true"#);
    fs::write(&policies, r#"{"id":92,"lfs_enabled":false}"#).unwrap();
    assert!(!fixture.preview(fixture.import_policies()).status.success());

    let forks = fixture.path("forks.ndjson");
    let fork = json!({"id": 72, "forked_from_project": {"id": 91}});
    rows(&forks, &[json!({"id": 91}), fork]);
    fixture.accepts(
        fixture.import_forks(),
        "dry run: 0 new links, 1 existing links",
    );
    let reversed = json!({"id": 91, "forked_from_project": {"id": 72}});
    rows(&forks, &[reversed]);
    assert!(!fixture.preview(fixture.import_forks()).status.success());

    // Positive control: the real import still writes and takes the very next IDs.
    assert_eq!(next_ids(), untouched);
    rows(&reviews, &valid);
    let output = String::from_utf8(checked(&mut fixture.import_reviews())).unwrap();
    assert!(output.starts_with("2 merge requests imported"), "{output}");
    assert_eq!(
        sql(
            &fixture.db,
            "SELECT string_agg(api_id::text,',' ORDER BY iid) FROM reviews"
        ),
        "1,2"
    );
    assert_eq!(
        sql(
            &fixture.db,
            "SELECT string_agg(id::text,',' ORDER BY id) FROM review_comments"
        ),
        "1,2"
    );
    rows(&releases, &[release]);
    let output = String::from_utf8(checked(&mut fixture.import_releases())).unwrap();
    assert!(output.starts_with("1 releases imported"), "{output}");
}

/// Wait until `count` sessions of the target database are blocked by another session.
fn wait_for_blocked(db: &Postgres, count: usize) {
    let blocked = "SELECT count(*) FROM pg_stat_activity
                   WHERE datname=current_database() AND cardinality(pg_blocking_pids(pid))<>0";
    wait_for(30, "a blocked import", || {
        (sql(db, blocked) == count.to_string()).then_some(())
    });
}

fn start(mut command: Command) -> Child {
    command
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap()
}

fn finishes(child: Child, report: &str) {
    let output = child.wait_with_output().unwrap();
    let stderr = String::from_utf8_lossy(&output.stderr);
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(output.status.success(), "{stderr}");
    assert!(stdout.contains(report), "expected {report:?} in {stdout}");
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
async fn closure_preview_respects_issue_assignment_and_edit_order() {
    let root = tempfile::tempdir().unwrap();
    let fixture = Fixture::create(root.path());
    let mut row = fixture.review(3, 91, &fixture.old);
    row["state"] = json!("closed");
    row["metrics"] = json!({"latest_closed_at":TIME,"latest_closed_by_id":1});
    row["resource_state_events"] = json!([{
        "id":93,"merge_request_id":3,"issue_id":null,"user_id":1,"created_at":TIME,"state":"closed",
        "source_commit":null,"source_merge_request_id":null,
        "close_after_error_tracking_resolve":false,"close_auto_resolve_prometheus_alert":false
    }]);
    rows(&fixture.path("reviews.ndjson"), &[row]);

    let mut writer = PgConnection::connect(fixture.db.dsn.as_str())
        .await
        .unwrap();
    let mut tx = writer.begin().await.unwrap();
    sqlx::query("LOCK TABLE resource_events IN ROW EXCLUSIVE MODE")
        .execute(&mut *tx)
        .await
        .unwrap();
    let mut preview = fixture.import_reviews();
    preview.arg("--dry-run");
    let preview = start(preview);
    wait_for_blocked(&fixture.db, 1);
    // The writer must still be able to finish the edit while the preview waits.
    let edit = sqlx::query("LOCK TABLE issue_edit_events IN ROW EXCLUSIVE MODE NOWAIT")
        .execute(&mut *tx)
        .await;
    tx.commit().await.unwrap();
    finishes(preview, "dry run: 1 merge requests imported");
    edit.unwrap();
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
async fn review_preview_locks_note_writers_before_copying_the_shared_sequence() {
    let root = tempfile::tempdir().unwrap();
    let fixture = Fixture::create(root.path());
    rows(
        &fixture.path("reviews.ndjson"),
        &[fixture.review(3, 91, &fixture.old)],
    );
    let mut writer = PgConnection::connect(fixture.db.dsn.as_str())
        .await
        .unwrap();
    let mut tx = writer.begin().await.unwrap();
    sqlx::query("LOCK TABLE issue_design_notes IN ROW EXCLUSIVE MODE")
        .execute(&mut *tx)
        .await
        .unwrap();
    let mut preview = fixture.import_reviews();
    preview.arg("--dry-run");
    let mut preview = start(preview);
    // An issue import may write both kinds of note in one transaction. The
    // preview must first exclude ordinary writers and only then wait for designs.
    let ordered = wait_for(30, "the design writer", || {
        if preview.try_wait().unwrap().is_some() {
            return Some(false);
        }
        let locks = sql(
            &fixture.db,
            "SELECT EXISTS(SELECT FROM pg_locks WHERE pid=p.pid AND granted
                 AND relation='issue_notes'::regclass AND mode='ShareRowExclusiveLock')
               AND NOT EXISTS(SELECT FROM pg_locks WHERE pid=p.pid AND relation='issue_notes_id_seq'::regclass)
             FROM pg_locks p WHERE NOT granted AND relation='issue_design_notes'::regclass",
        );
        (!locks.is_empty()).then_some(locks == "t")
    });
    tx.commit().await.unwrap();
    finishes(preview, "dry run: 1 merge requests imported");
    assert!(ordered);
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
async fn preview_waits_for_an_import_of_the_same_project() {
    let root = tempfile::tempdir().unwrap();
    let fixture = Fixture::create(root.path());
    let ids = "SELECT string_agg(api_id::text,',' ORDER BY api_id) FROM reviews";
    rows(
        &fixture.path("reviews.ndjson"),
        &[fixture.review(3, 91, &fixture.old)],
    );
    let mut writer = PgConnection::connect(fixture.db.dsn.as_str())
        .await
        .unwrap();

    // An import that already holds the project continues while a preview waits for it.
    let mut tx = writer.begin().await.unwrap();
    sqlx::query("LOCK TABLE review_counters IN SHARE MODE")
        .execute(&mut *tx)
        .await
        .unwrap();
    let import = start(fixture.import_reviews());
    wait_for_blocked(&fixture.db, 1);
    let mut preview = fixture.import_reviews();
    preview.arg("--dry-run");
    let preview = start(preview);
    wait_for_blocked(&fixture.db, 2);
    tx.commit().await.unwrap();
    finishes(import, "1 merge requests imported, 0 previously imported");
    finishes(preview, "0 merge requests imported, 1 previously imported");
    assert_eq!(sql(&fixture.db, ids), "1");
    assert_eq!(
        sql(
            &fixture.db,
            "SELECT last_value,is_called FROM reviews_api_id_seq
             UNION ALL SELECT last_value,is_called FROM issue_notes_id_seq",
        ),
        "1|t\n1|t"
    );
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
async fn review_versions_wait_for_the_parent_tables_in_previews_and_imports() {
    use sha2::{Digest, Sha256};

    let root = tempfile::tempdir().unwrap();
    let fixture = Fixture::create(root.path());
    let mut row = fixture.review(3, 91, &fixture.old);
    row["latest_merge_request_diff_id"] = json!(87);
    rows(&fixture.path("reviews.ndjson"), &[row]);
    let manifest = fixture.path("versions.ndjson");
    let patch = "@@ -0,0 +1 @@\n+proposal\n";
    fs::write(fixture.path("diff.bin"), patch).unwrap();
    rows(
        &manifest,
        &[json!({
            "source_project":91, "source_review":3, "version_id":87, "created_at":TIME,
            "base_commit_sha":fixture.old, "start_commit_sha":fixture.old, "head_commit_sha":fixture.head,
            "blob":"diff.bin", "sha256":format!("{:x}",Sha256::digest(patch)), "size":patch.len(),
            "metadata":{"state":"collected","real_size":"1","commits":[{"id":fixture.head}],
                "files":[{"offset":0,"size":patch.len(),"binary":false,"old_path":"change","new_path":"change",
                "a_mode":"0","b_mode":"100644","new_file":true,"renamed_file":false,"deleted_file":false,
                "collapsed":false,"too_large":false}]}
        })],
    );

    let mut writer = PgConnection::connect(fixture.db.dsn.as_str())
        .await
        .unwrap();
    for preview in [true, false] {
        let mut tx = writer.begin().await.unwrap();
        // Another project has started creating a review and still needs its version.
        sqlx::query("LOCK TABLE reviews IN SHARE ROW EXCLUSIVE MODE")
            .execute(&mut *tx)
            .await
            .unwrap();
        let mut command = fixture.import_reviews();
        command.arg("--external-diffs").arg(&manifest);
        if preview {
            command.arg("--dry-run");
        }
        let child = start(command);
        wait_for_blocked(&fixture.db, 1);
        let version = sqlx::query("LOCK TABLE review_diff_versions IN ROW EXCLUSIVE MODE NOWAIT")
            .execute(&mut *tx)
            .await;
        tx.commit().await.unwrap();
        finishes(child, "1 merge requests imported");
        version.unwrap();
    }
}
