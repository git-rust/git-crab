#[path = "migration_rehearsal/access.rs"]
mod access;
#[path = "migration_rehearsal/companions.rs"]
mod companions;
#[path = "migration_rehearsal/pooled_fork.rs"]
mod pooled_fork;
#[path = "migration_rehearsal/rollback.rs"]
mod rollback;

use super::{
    Api, GitAccount, Postgres, TestProcess, checked, request, serve, serve_with_args,
    transport::git_ssh::{SshKey, listen_info},
    wait_for,
};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use sqlx::{Connection, PgConnection};
use std::{fs, os::unix::process::ExitStatusExt, path::Path, process::Command};

const NAMESPACE: &str = "migration/nested";
const PROJECT: &str = "/api/v4/projects/migration%2Fnested%2Farchive";

fn project_command(db: &Postgres, subcommand: &str) -> Command {
    let mut command = db.forge();
    command.args([subcommand, "--owner", NAMESPACE, "--name", "archive"]);
    command
}

fn sql(db: &Postgres, statement: &str) -> String {
    String::from_utf8(checked(Command::new("psql").args([
        "-XAtq",
        "-v",
        "ON_ERROR_STOP=1",
        db.dsn.as_str(),
        "-c",
        statement,
    ])))
    .unwrap()
    .trim()
    .to_owned()
}

fn worker_phase(db: &Postgres) -> Value {
    serde_json::from_slice(&checked(db.forge().arg("worker-status"))).unwrap()
}

fn objects(path: &Path) -> Vec<String> {
    let git = || {
        let mut git = Command::new("git");
        git.current_dir(path)
            .env("GIT_CONFIG_NOSYSTEM", "1")
            .env("GIT_CONFIG_GLOBAL", "/dev/null");
        git
    };
    checked(git().args(["fsck", "--strict"]));
    let bytes = checked(git().args(["rev-list", "--objects", "--no-object-names", "--all"]));
    let mut ids: Vec<_> = String::from_utf8(bytes)
        .unwrap()
        .lines()
        .map(str::to_owned)
        .collect();
    ids.sort_unstable();
    ids
}

/// Use a private, ephemeral trust anchor. The loopback proxy only terminates TLS.
fn https(root: &Path, base: &str) -> (TestProcess, String) {
    let log = root.join("tls.log");
    let mut proxy = TestProcess::start(
        Command::new("python3")
            .current_dir(root)
            .args(["-I", "-c", include_str!("migration_rehearsal/tls.py")])
            .arg(base.strip_prefix("http://127.0.0.1:").unwrap()),
        &log,
    );
    let port = wait_for(15, "the loopback TLS listener", || {
        let log = fs::read_to_string(&log).unwrap();
        assert!(proxy.0.try_wait().unwrap().is_none(), "{log}");
        log.lines().next()?.parse::<u16>().ok()
    });
    (proxy, format!("https://127.0.0.1:{port}"))
}

fn post(base: &str, path: &str, actor: &str, input: Value) -> Value {
    let (status, body) = request(
        base,
        path,
        &["--header", actor, "--json", &input.to_string()],
    );
    assert_eq!(status, 201, "{path}: {body}");
    serde_json::from_str(&body).unwrap()
}

async fn interrupt(
    db: &Postgres,
    command: &mut Command,
    log: &Path,
    check_before_kill: impl FnOnce(),
) {
    // Both fixture triggers stop their transaction at this lock until the CLI is gone.
    let mut connection = PgConnection::connect(db.dsn.as_str()).await.unwrap();
    let mut gate = connection.begin().await.unwrap();
    sqlx::query("SELECT pg_advisory_xact_lock(196245)")
        .execute(&mut *gate)
        .await
        .unwrap();
    let waiting =
        "SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND objid=196245 AND NOT granted";
    let mut process = TestProcess::start(command, log);
    wait_for(15, "the migration transaction to pause", || {
        assert!(
            process.0.try_wait().unwrap().is_none(),
            "{}",
            fs::read_to_string(log).unwrap()
        );
        (sql(db, waiting) == "1").then_some(())
    });
    check_before_kill();
    process.0.kill().unwrap();
    assert!(!process.0.wait().unwrap().success());
    gate.rollback().await.unwrap();
    wait_for(15, "the interrupted transaction to unlock", || {
        (sql(db, waiting) == "0").then_some(())
    });
}

fn expect_failure(command: &mut Command, reason: &str) {
    let output = command.output().unwrap();
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        !output.status.success() && stderr.contains(reason),
        "{stderr}"
    );
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables, Git, curl, OpenSSH, OpenSSL and Python 3"]
async fn interrupted_imports_resume_and_restore_to_an_independent_instance() {
    let root = tempfile::Builder::new()
        .prefix("forge-migration-")
        .tempdir()
        .unwrap();
    let pool = tempfile::tempdir_in(root.path()).unwrap();
    let source = pool.path().join("source");
    let git = |path: &Path| {
        let mut command = Command::new("git");
        command
            .current_dir(path)
            .env("GIT_CONFIG_NOSYSTEM", "1")
            .env("GIT_CONFIG_GLOBAL", "/dev/null")
            .env("GIT_TERMINAL_PROMPT", "0");
        command
    };
    checked(git(root.path()).args(["init", "-b", "main"]).arg(&source));
    let asset = "LFS restore fixture\n".repeat(16_384);
    let oid = format!("{:x}", Sha256::digest(asset.as_bytes()));
    fs::write(
        source.join("asset.bin"),
        format!(
            "version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {}\n",
            asset.len()
        ),
    )
    .unwrap();
    fs::write(source.join("README.md"), "migration fixture\n").unwrap();
    checked(git(&source).args(["add", "--", "README.md", "asset.bin"]));
    checked(git(&source).args([
        "-c",
        "user.name=Migration Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-m",
        "Source history",
    ]));
    checked(git(&source).args([
        "-c",
        "user.name=Migration Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "tag",
        "-a",
        "snapshot",
        "-m",
        "Annotated source checkpoint",
    ]));
    // Capture a dependent bare repository. No source objects are available during import.
    let shared = root.path().join("dependent.git");
    checked(
        git(root.path())
            .args(["clone", "--bare", "--shared"])
            .arg(&source)
            .arg(&shared),
    );
    assert!(shared.join("objects/info/alternates").is_file());
    let expected_objects = objects(&shared);
    let bundle = root.path().join("project.bundle");
    checked(
        git(&shared)
            .args(["bundle", "create"])
            .arg(&bundle)
            .arg("--all"),
    );
    let refs = checked(git(&source).args(["ls-remote", "--refs", "."]));
    let head = checked(git(&source).args(["ls-remote", "--symref", ".", "HEAD"]));
    pool.close().unwrap();
    assert!(
        !git(&shared)
            .args(["fsck", "--strict"])
            .output()
            .unwrap()
            .status
            .success()
    );

    let wiki = companions::History::create(root.path(), "Home.md");
    let snippet = companions::History::create(root.path(), "snippet.txt");
    let users = root.path().join("users.tsv");
    fs::write(&users, "1\towner\n2\treader\n").unwrap();
    let issue_file = root.path().join("issues.ndjson");
    let date = "2026-01-02T03:04:05Z";
    let issue = json!({
        "id": 71, "iid": 4, "project_id": 8, "author_id": 1,
        "title": "Preserve the migrated issue", "state": "opened", "confidential": false,
        "created_at": date, "updated_at": date, "assignee_id": 2,
        "notes": [{"id": 51, "project_id": 8, "noteable_id": 71, "noteable_type": "Issue",
            "note": "An imported reply", "system": false, "author_id": 2,
            "created_at": date, "updated_at": date}]
    });
    fs::write(&issue_file, format!("{issue}\n")).unwrap();

    let backup = root.path().join("snapshot");
    let verify_history = |base: &str, owner: &GitAccount, outsider: &GitAccount| {
        wiki.verify(base, ".wiki", owner, outsider);
        snippet.verify(base, "/snippets/43", owner, outsider);
    };
    let verify_project = |base: &str, reader: &GitAccount, outsider: &str| {
        reader.bind_git(base);
        let get = |path: &str| {
            let (status, body) = request(base, path, &["--header", &reader.basic]);
            assert_eq!(status, 200, "{path}: {body}");
            serde_json::from_str::<Value>(&body).unwrap()
        };
        let query = get(PROJECT);
        assert_eq!(query["default_branch"], "main");
        assert!(query["permissions"]["project_access"].is_null());
        assert_eq!(query["permissions"]["group_access"]["access_level"], 20);
        assert_eq!(request(base, PROJECT, &["--header", outsider]).0, 404);
        let issue = get(&format!("{PROJECT}/issues/4"));
        let replies = get(&format!("{PROJECT}/issues/4/notes"));
        assert_eq!(issue["title"], "Preserve the migrated issue");
        assert_eq!(issue["assignee"]["username"], "reader");
        assert_eq!(replies.as_array().unwrap().len(), 1);
        assert_eq!(replies[0]["body"], "An imported reply");
        assert_eq!(replies[0]["author"]["username"], "reader");
        let path = format!("/{NAMESPACE}/archive.git/info/lfs/objects/{oid}");
        let (status, downloaded) = request(base, &path, &["--header", &reader.basic]);
        assert_eq!(status, 200);
        assert!(
            downloaded == asset,
            "downloaded LFS bytes differ from the source"
        );
        assert_eq!(request(base, &path, &["--header", outsider]).0, 404);

        let url = query["http_url_to_repo"].as_str().unwrap();
        assert_eq!(
            checked(reader.git(root.path()).args(["ls-remote", "--refs", url])),
            refs
        );
        assert_eq!(
            checked(
                reader
                    .git(root.path())
                    .args(["ls-remote", "--symref", url, "HEAD"])
            ),
            head
        );
        let checkout = tempfile::tempdir_in(root.path()).unwrap();
        checked(
            reader
                .git(root.path())
                .args(["clone", "--quiet", url])
                .arg(checkout.path()),
        );
        assert_eq!(objects(checkout.path()), expected_objects);
        assert_eq!(
            fs::read_to_string(checkout.path().join("README.md")).unwrap(),
            "migration fixture\n"
        );
        json!([query["id"], issue["id"], replies[0]["id"]])
    };

    let (owner, reader, outsider, owner_key, reader_key, identities) = {
        let live = tempfile::tempdir_in(root.path()).unwrap();
        let db = Postgres::start(live.path());
        let (app, base) = serve(db.forge(), live.path());
        let [owner, reader, outsider] = ["owner", "reader", "outsider"]
            .map(|name| GitAccount::create(&db, root.path(), &base, name));
        let owner_key = SshKey::register(root.path(), "owner", Api::new(&base, &owner));
        let reader_key = SshKey::register(root.path(), "reader", Api::new(&base, &reader));
        let repos = live.path().join("repos");
        let parent = post(
            &base,
            "/api/v4/groups",
            &owner.basic,
            json!({"path":"migration", "name":"Migration"}),
        );
        post(
            &base,
            "/api/v4/groups",
            &owner.basic,
            json!({"path":"nested", "name":"Nested", "parent_id":parent["id"]}),
        );
        post(
            &base,
            &format!("/api/v4/groups/{}/members", parent["id"]),
            &owner.basic,
            json!({"username":"reader", "access_level":20}),
        );

        let import = || {
            let mut command = project_command(&db, "import-repository");
            command
                .args(["--default-branch", "main", "--repos"])
                .arg(&repos)
                .arg("--source")
                .arg(&bundle);
            command
        };
        let plan: Value = serde_json::from_slice(&checked(import().arg("--dry-run"))).unwrap();
        assert_eq!(plan["action"], "create");
        let pin = plan["snapshot_sha256"].as_str().unwrap();
        sql(&db, "CREATE FUNCTION pause_publication() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN PERFORM pg_advisory_xact_lock(196245); RETURN NEW; END; $$;
            CREATE TRIGGER pause_publication BEFORE UPDATE OF ready ON public.projects
            FOR EACH ROW WHEN (NEW.path='archive' AND NEW.ready) EXECUTE FUNCTION pause_publication();");
        let project_id = || {
            sql(
                &db,
                "SELECT id FROM public.forge_projects WHERE name='archive'",
            )
        };
        interrupt(
            &db,
            import().args(["--expect-snapshot", pin]),
            &live.path().join("git-import.log"),
            || {
                assert!(repos.join(format!("{}.git/HEAD", project_id())).is_file());
                assert_eq!(request(&base, PROJECT, &["--header", &owner.basic]).0, 404);
                let log = live.path().join("second-writer.log");
                let mut second = TestProcess::start(
                    db.forge()
                        .args(["serve", "--listen", "127.0.0.1:0", "--repos"])
                        .arg(&repos),
                    &log,
                );
                let status = wait_for(10, "the second server to exit", || {
                    second.0.try_wait().unwrap()
                });
                let output = fs::read_to_string(log).unwrap();
                assert!(
                    !status.success() && output.contains("repository directory is in use"),
                    "{output}"
                );
                expect_failure(
                    db.forge()
                        .args(["backup", "--repos"])
                        .arg(&repos)
                        .arg("--destination")
                        .arg(&backup),
                    "database is busy",
                );
                assert!(!backup.exists());
            },
        )
        .await;
        sql(&db, "DROP TRIGGER pause_publication ON public.projects");
        let pending_id = project_id();
        assert_eq!(request(&base, PROJECT, &["--header", &owner.basic]).0, 404);
        checked(import().args(["--expect-snapshot", pin]));
        assert_eq!(project_id(), pending_id);
        let report: Value = serde_json::from_slice(&checked(
            project_command(&db, "import-repository")
                .args(["--verify-target", "--expect-snapshot", pin, "--repos"])
                .arg(&repos),
        ))
        .unwrap();
        assert_eq!(report["action"], "verified");

        let import_issues = || {
            let mut command = project_command(&db, "import-issues");
            command
                .args(["--source-project", "8", "--source"])
                .arg(&issue_file)
                .arg("--users")
                .arg(&users);
            command
        };
        let issue_url = format!("{PROJECT}/issues/4");
        sql(&db, "CREATE FUNCTION pause_note() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN PERFORM pg_advisory_xact_lock(196245); RETURN NEW; END; $$;
            CREATE TRIGGER pause_note AFTER INSERT ON issue_notes FOR EACH ROW EXECUTE FUNCTION pause_note();");
        interrupt(
            &db,
            &mut import_issues(),
            &live.path().join("issue-import.log"),
            || {
                assert_eq!(
                    request(&base, &issue_url, &["--header", &owner.basic]).0,
                    404
                );
            },
        )
        .await;
        sql(&db, "DROP TRIGGER pause_note ON issue_notes");
        assert_eq!(sql(&db, "SELECT count(*) FROM gitlab_issue_imports"), "0");
        checked(&mut import_issues());
        assert!(
            String::from_utf8_lossy(&checked(&mut import_issues()))
                .contains("0 issues imported, 1 previously imported")
        );

        let cache = root.path().join("lfs-cache");
        let object = cache.join(&oid[..2]).join(&oid[2..4]).join(&oid);
        fs::create_dir_all(object.parent().unwrap()).unwrap();
        fs::write(&object, vec![b'x'; asset.len()]).unwrap();
        let import_lfs = || {
            let mut command = project_command(&db, "import-lfs");
            command
                .arg("--repos")
                .arg(&repos)
                .arg("--source")
                .arg(&cache);
            command
        };
        expect_failure(&mut import_lfs(), "LFS size or SHA-256 mismatch");
        let object_url = format!("/{NAMESPACE}/archive.git/info/lfs/objects/{oid}");
        assert_eq!(
            request(&base, &object_url, &["--header", &reader.basic]).0,
            404
        );
        fs::write(&object, asset.as_bytes()).unwrap();

        // A per-file limit stops the child during the staging write without a timing race.
        let command = import_lfs();
        let interrupted = Command::new("sh")
            .env("DATABASE_URL", db.dsn.as_str())
            .args(["-c", "ulimit -f 128 && exec \"$@\"", "lfs-import"])
            .arg(command.get_program())
            .args(command.get_args())
            .output()
            .unwrap();
        assert!(
            interrupted.status.signal().is_some(),
            "LFS importer did not stop during copy: {}",
            String::from_utf8_lossy(&interrupted.stderr)
        );
        let staging = repos.join(".forge-lfs-incoming");
        let mut files = fs::read_dir(&staging).unwrap();
        let partial = files.next().unwrap().unwrap().metadata().unwrap();
        assert!(partial.is_file() && (1..asset.len() as u64).contains(&partial.len()));
        assert!(files.next().is_none());
        assert_eq!(
            request(&base, &object_url, &["--header", &reader.basic]).0,
            404
        );

        checked(&mut import_lfs());
        assert!(fs::read_dir(&staging).unwrap().next().is_none());
        assert!(
            String::from_utf8_lossy(&checked(&mut import_lfs()))
                .contains("0 copied, 1 already verified")
        );
        wiki.import_wiki(&db, &repos);
        snippet.import_snippet(&db, &repos);
        verify_history(&base, &owner, &outsider);
        let identities = verify_project(&base, &reader, &outsider.basic);
        drop(app);
        let (app, base) = serve(db.forge(), live.path());
        verify_history(&base, &owner, &outsider);
        assert_eq!(verify_project(&base, &reader, &outsider.basic), identities);
        drop(app);
        checked(
            db.forge()
                .args(["backup", "--repos"])
                .arg(&repos)
                .arg("--destination")
                .arg(&backup),
        );
        let report: Value = serde_json::from_slice(&checked(
            db.forge()
                .env_remove("DATABASE_URL")
                .args(["verify-backup", "--git-fsck", "--source"])
                .arg(&backup),
        ))
        .unwrap();
        assert_eq!(report["git_fsck"], true);
        assert_eq!(report["repositories"], 2);
        (owner, reader, outsider, owner_key, reader_key, identities)
    };

    let restored = tempfile::tempdir_in(root.path()).unwrap();
    let db = Postgres::start(restored.path());
    let repos = restored.path().join("repos");
    assert!(!repos.exists());
    assert_eq!(
        sql(
            &db,
            "SELECT count(*) FROM pg_tables WHERE schemaname='public'"
        ),
        "0"
    );
    let restore = || {
        let mut command = db.forge();
        command
            .args(["restore", "--source"])
            .arg(&backup)
            .arg("--repos")
            .arg(&repos);
        command
    };
    // Pause the real pg_restore after creating a table inside its transaction.
    sql(
        &db,
        "CREATE FUNCTION pause_restore() RETURNS event_trigger LANGUAGE plpgsql AS $$
         BEGIN PERFORM pg_advisory_xact_lock(196245); END; $$;
         CREATE EVENT TRIGGER pause_restore ON ddl_command_end
         WHEN TAG IN ('CREATE TABLE') EXECUTE FUNCTION pause_restore();",
    );
    let mut connection = PgConnection::connect(db.dsn.as_str()).await.unwrap();
    let mut gate = connection.begin().await.unwrap();
    sqlx::query("SELECT pg_advisory_xact_lock(196245)")
        .execute(&mut *gate)
        .await
        .unwrap();
    let log = restored.path().join("restore.log");
    let mut process = TestProcess::start(&mut restore(), &log);
    let waiting = "SELECT pid FROM pg_locks WHERE locktype='advisory'
                   AND objid=196245 AND NOT granted";
    let pid = wait_for(15, "pg_restore to pause after DDL", || {
        assert!(
            process.0.try_wait().unwrap().is_none(),
            "{}",
            fs::read_to_string(&log).unwrap()
        );
        sql(&db, waiting).parse::<u32>().ok()
    });
    assert!(repos.is_dir());
    let phase = worker_phase(&db);
    assert_eq!(phase["phase"], "restore");
    assert_eq!(phase["workers_paused"], true);
    assert!(phase["checkpoint"].is_null());
    expect_failure(restore().arg("--resume"), "database is busy");
    assert_eq!(
        sql(&db, &format!("SELECT pg_terminate_backend({pid},10000)")),
        "t"
    );
    assert!(!process.0.wait().unwrap().success());
    gate.rollback().await.unwrap();
    let interrupted = worker_phase(&db);
    assert_eq!(interrupted["phase"], "stopped");
    assert_eq!(interrupted["workers_paused"], false);
    assert_eq!(
        sql(
            &db,
            "SELECT count(*) FROM pg_tables WHERE schemaname='public'"
        ),
        "0"
    );
    sql(
        &db,
        "DROP EVENT TRIGGER pause_restore; DROP FUNCTION pause_restore()",
    );
    expect_failure(
        &mut restore(),
        "destination repository directory already exists",
    );
    checked(restore().arg("--resume"));
    assert_eq!(
        sql(
            &db,
            "SELECT reltuples >= 0 FROM pg_class WHERE oid = 'public.projects'::regclass"
        ),
        "t",
        "restore must collect planner statistics before the first project lookup"
    );
    expect_failure(
        restore().arg("--resume"),
        "restore requires an empty database",
    );
    let root = restored.path();
    let (_app, base) = serve_with_args(db.forge(), root, &["--ssh-listen", "127.0.0.1:0"]);
    assert_eq!(worker_phase(&db)["phase"], "serving");
    verify_history(&base, &owner, &outsider);
    assert_eq!(verify_project(&base, &reader, &outsider.basic), identities);

    let (_proxy, tls) = https(root, &base);
    reader.bind_git(&tls);
    let remote = format!("{tls}/{NAMESPACE}/archive.git");
    let https_clone = root.join("https.git");
    checked(
        reader
            .git(root)
            .env_remove("GIT_SSL_NO_VERIFY")
            .env("GIT_SSL_CAINFO", root.join("cert.pem"))
            .env("NO_PROXY", "127.0.0.1")
            .env("no_proxy", "127.0.0.1")
            .args(["clone", "--bare", &remote])
            .arg(&https_clone),
    );
    assert_eq!(objects(&https_clone), expected_objects);

    let (port, hosts) = listen_info(root);
    let ssh = format!("ssh://git@127.0.0.1:{port}/{NAMESPACE}/archive.git");
    let clone = root.join("ssh.git");
    checked(
        reader_key
            .git(&reader, root, &hosts)
            .args(["clone", "--bare", &ssh])
            .arg(&clone),
    );
    assert_eq!(objects(&clone), expected_objects);
    let write = ["push", &ssh, "HEAD:refs/heads/restored"];
    let result = reader_key
        .git(&reader, &clone, &hosts)
        .args(write)
        .output()
        .unwrap();
    assert!(!result.status.success());
    assert_eq!(
        checked(
            owner_key
                .git(&owner, &clone, &hosts)
                .args(["ls-remote", "--refs", &ssh])
        ),
        refs
    );
    checked(owner_key.git(&owner, &clone, &hosts).args(write));
    let published = checked(reader_key.git(&reader, root, &hosts).args([
        "ls-remote",
        &ssh,
        "refs/heads/restored",
    ]));
    let tip = checked(git(&clone).args(["rev-parse", "HEAD"]));
    assert_eq!(
        String::from_utf8(published).unwrap(),
        format!(
            "{}\trefs/heads/restored\n",
            String::from_utf8(tip).unwrap().trim()
        )
    );
}

#[path = "migration_rehearsal/cutover.rs"]
mod cutover;
