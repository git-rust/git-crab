use super::{GitAccount, Postgres, TestProcess, checked, request, serve_with_args, wait_for};
use serde_json::Value;
use std::{
    fs,
    os::unix::fs::PermissionsExt,
    process::Command,
    thread,
    time::{Duration, Instant},
};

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

// Interrupt a restore after file publication and recover without replacing
// existing files: the killed supervisor's pg_restore child keeps the storage
// lock, mismatched storage and an occupied database stay untouched, and a real
// SQL permission failure rolls back before the loader retries successfully.
#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn interrupted_restore_keeps_files_and_locks_until_retry() {
    let root = tempfile::Builder::new()
        .prefix("forge-restore-interruption-")
        .tempdir()
        .unwrap();
    let root = root.path();
    let live = root.join("live");
    let fresh = root.join("fresh");
    fs::create_dir(&live).unwrap();
    fs::create_dir(&fresh).unwrap();
    let snapshot = root.join("backup");
    let token;
    let project_id;
    let tip;
    {
        let live_pg = Postgres::start(&live);
        token = String::from_utf8(checked(live_pg.forge().args(["create-user", "owner"])))
            .unwrap()
            .trim()
            .to_owned();
        let (live_app, base) = serve_with_args(live_pg.forge(), &live, &[]);
        let owner = GitAccount::with_token(&live, &base, "owner", &token);
        let (status, body) = request(
            &base,
            "/api/v4/projects",
            &[
                "--header",
                &owner.bearer,
                "--json",
                r#"{"name":"saved","initialize_with_readme":true}"#,
            ],
        );
        assert_eq!(status, 201, "{body}");
        let project: Value = serde_json::from_str(&body).unwrap();
        project_id = project["id"].as_i64().unwrap();
        tip = String::from_utf8(checked(owner.git(&live).args([
            "ls-remote",
            &format!("{base}/owner/saved.git"),
            "HEAD",
        ])))
        .unwrap()
        .split_whitespace()
        .next()
        .expect("the new project has a tip")
        .to_owned();
        drop(live_app);
        checked(live_pg.forge().args([
            "backup",
            "--repos",
            live.join("repos").to_str().unwrap(),
            "--destination",
            snapshot.to_str().unwrap(),
        ]));
    }
    // The wrapped pg_restore passes --file= calls through and gates everything
    // else so the test can kill the supervisor while the child waits.
    let scripts = root.join("bin");
    fs::create_dir(&scripts).unwrap();
    let waiting = root.join("pg-restore-ready");
    let release = root.join("pg-restore-continue");
    let exited = root.join("child-ended");
    let real = String::from_utf8(checked(
        Command::new("sh").args(["-c", "command -v pg_restore"]),
    ))
    .unwrap()
    .trim()
    .to_owned();
    let wrapper = format!(
        "#!/bin/sh\ncase \"$1\" in\n  --file=*) exec '{real}' \"$@\" ;;\nesac\ntouch '{waiting}'\nfor n in $(seq 1 600); do [ -f '{release}' ] && break; sleep .05; done\ntouch '{exited}'\nexit 71\n",
        waiting = waiting.display(),
        release = release.display(),
        exited = exited.display(),
    );
    let wrapper_path = scripts.join("pg_restore");
    fs::write(&wrapper_path, wrapper).unwrap();
    fs::set_permissions(&wrapper_path, fs::Permissions::from_mode(0o700)).unwrap();
    let fresh_pg = Postgres::start(&fresh);
    let destination = fresh.join("repos");
    let path = format!(
        "{}:{}",
        scripts.to_str().unwrap(),
        std::env::var("PATH").unwrap()
    );
    let restore_command = |resume: bool| {
        let mut command = fresh_pg.forge();
        command.args([
            "restore",
            "--source",
            snapshot.to_str().unwrap(),
            "--repos",
            destination.to_str().unwrap(),
        ]);
        if resume {
            command.arg("--resume");
        }
        command
    };
    let log = root.join("restore.log");
    // Only the first run sees the gated wrapper; every later run uses the
    // real pg_restore, as the Python original did.
    let mut interrupted = restore_command(false);
    interrupted.env("PATH", path.as_str());
    let mut service = TestProcess::start(&mut interrupted, &log);
    wait_for(20, "the restore to reach its SQL child", || {
        assert!(
            service.0.try_wait().unwrap().is_none(),
            "{}",
            fs::read_to_string(&log).unwrap()
        );
        waiting.exists().then_some(())
    });
    // The file half already published the repositories before the gate.
    assert!(destination.is_dir());
    assert!(fs::read_dir(&destination).unwrap().any(|entry| {
        entry
            .map(|entry| {
                entry
                    .path()
                    .extension()
                    .and_then(|ext| ext.to_str())
                    .is_some_and(|ext| ext == "git")
            })
            .unwrap_or(false)
    }));
    service.0.kill().unwrap();
    service.0.wait().unwrap();
    let retry = restore_command(true).output().unwrap();
    assert!(!retry.status.success());
    let stderr = String::from_utf8_lossy(&retry.stderr);
    assert!(
        stderr.contains("repository directory is in use"),
        "{stderr}"
    );
    assert_eq!(
        sql(
            &fresh_pg,
            "SELECT count(*) FROM pg_tables WHERE schemaname='public'"
        ),
        "0"
    );
    // Release the gated child and wait for it to end on its own.
    fs::write(&release, b"").unwrap();
    let deadline = Instant::now() + Duration::from_secs(5);
    while !exited.exists() {
        assert!(
            Instant::now() < deadline,
            "the gated child never exited: {}",
            fs::read_to_string(&log).unwrap()
        );
        thread::sleep(Duration::from_millis(25));
    }
    assert!(!restore_command(false).output().unwrap().status.success());
    // Resume cannot silently trust an altered ref or an unrelated file.
    let repo = fs::read_dir(&destination)
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .find(|path| path.extension().and_then(|ext| ext.to_str()) == Some("git"))
        .expect("the restored repository");
    let head = repo.join("HEAD");
    let original = fs::read(&head).unwrap();
    fs::write(&head, [&original[..], b"modified"].concat()).unwrap();
    let mismatch = restore_command(true).output().unwrap();
    assert!(!mismatch.status.success());
    let stderr = String::from_utf8_lossy(&mismatch.stderr);
    assert!(stderr.contains("differs from snapshot"), "{stderr}");
    assert_eq!(
        fs::read(&head).unwrap(),
        [&original[..], b"modified"].concat()
    );
    fs::write(&head, &original).unwrap();
    let extra = destination.join("unrelated");
    fs::write(&extra, "preserve this file").unwrap();
    let unlisted = restore_command(true).output().unwrap();
    assert!(!unlisted.status.success());
    let stderr = String::from_utf8_lossy(&unlisted.stderr);
    assert!(stderr.contains("unlisted entry"), "{stderr}");
    assert_eq!(fs::read_to_string(&extra).unwrap(), "preserve this file");
    fs::remove_file(&extra).unwrap();
    // A real role without CREATE cannot load the dump. PostgreSQL rolls back,
    // then the same operator can retry after correcting the database privilege.
    sql(
        &fresh_pg,
        "CREATE ROLE loader LOGIN; REVOKE CREATE ON SCHEMA public FROM PUBLIC",
    );
    let (_, rest) = fresh_pg.dsn.as_str().split_once('@').unwrap();
    let loader_url = format!("postgresql://loader@{rest}");
    let mut denied = restore_command(true);
    denied.env("DATABASE_URL", loader_url.as_str());
    let denied = denied.output().unwrap();
    assert!(!denied.status.success());
    let stderr = String::from_utf8_lossy(&denied.stderr);
    assert!(stderr.contains("permission denied"), "{stderr}");
    assert_eq!(
        sql(
            &fresh_pg,
            "SELECT count(*) FROM pg_tables WHERE schemaname='public'"
        ),
        "0"
    );
    // Restoring pg_trgm needs CREATE on the database as well as on its schema.
    sql(
        &fresh_pg,
        "GRANT CREATE ON DATABASE postgres TO loader; GRANT CREATE ON SCHEMA public TO loader",
    );
    let mut loaded = restore_command(true);
    loaded.env("DATABASE_URL", loader_url.as_str());
    checked(&mut loaded);
    let empty = restore_command(true).output().unwrap();
    let stderr = String::from_utf8_lossy(&empty.stderr);
    assert!(stderr.contains("empty database"), "{stderr}");
    let (_fresh_app, base) = serve_with_args(fresh_pg.forge(), &fresh, &[]);
    let owner = GitAccount::with_token(&fresh, &base, "owner", &token);
    let (status, body) = request(
        &base,
        &format!("/api/v4/projects/{project_id}"),
        &["--header", &owner.private],
    );
    assert_eq!(status, 200, "{body}");
    let served = String::from_utf8(checked(owner.git(&fresh).args([
        "ls-remote",
        &format!("{base}/owner/saved.git"),
        "HEAD",
    ])))
    .unwrap();
    assert_eq!(served.split_whitespace().next().unwrap(), tip);
}
