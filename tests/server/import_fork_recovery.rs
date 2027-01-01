use super::{GitAccount, Postgres, TestProcess, checked, request, serve, wait_for};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    ffi::CString,
    fs,
    os::unix::{fs::PermissionsExt, process::CommandExt},
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::mpsc,
    thread,
    time::Duration,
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

// The repositories root carries one exclusive lock for the whole storage: an
// offline import shares the staging lock inside it, and a server startup waits
// for that lock before cleaning orphan directories.
fn root_owned(root: &Path) -> bool {
    let path = CString::new(root.to_str().unwrap()).unwrap();
    let fd = unsafe { libc::open(path.as_ptr(), libc::O_RDONLY) };
    assert!(fd >= 0, "open the repositories root");
    let locked = unsafe { libc::flock(fd, libc::LOCK_EX | libc::LOCK_NB) };
    unsafe { libc::close(fd) };
    locked == -1
}

fn staging_dirs(stage: &Path, prefix: &str) -> Vec<PathBuf> {
    let Ok(entries) = fs::read_dir(stage) else {
        return Vec::new();
    };
    entries
        .filter_map(Result::ok)
        .map(|entry| entry.path())
        .filter(|path| {
            path.file_name()
                .and_then(|name| name.to_str())
                .is_some_and(|name| name.starts_with(prefix))
        })
        .collect()
}

// Interrupt a whole fork MR import: the shim holds the CLI inside the preview
// copy, the staging prepare or the proposal publication, a killed dry run must
// leave no trace, a server startup waits for a real import that is staging, a
// SIGKILL after the SQL commit leaves two durable requests, and the parked
// snapshots survive the source branch deletion, the offline backup and a
// same-batch retry until they restore with the exact LFS content.
#[test]
#[ignore = "requires local PostgreSQL executables, Git, git-lfs and curl"]
fn import_fork_recovery_resumes_pending_reviews_after_cli_kill_and_restore() {
    let root = tempfile::Builder::new()
        .prefix("forge-fork-import-recovery-")
        .tempdir()
        .unwrap();
    let root = root.path();
    let live = root.join("live");
    let restored = root.join("restored");
    fs::create_dir(&live).unwrap();
    fs::create_dir(&restored).unwrap();
    let repos = live.join("repos");
    let stage = repos.join(".forge-fork-staging");
    let marker = root.join("started");
    let release = root.join("release");
    let mode = root.join("mode");
    let shim = root.join("bin");
    fs::create_dir(&shim).unwrap();
    let real_git = String::from_utf8(checked(Command::new("sh").args(["-c", "command -v git"])))
        .unwrap()
        .trim()
        .to_owned();
    fs::write(
        shim.join("git"),
        format!(
            "#!/bin/sh\ncase \"$*\" in\n  *\"/forge-preview-\"*\"/review-\"*\" fetch \"*) kind=preview ;;\n  *\".forge-fork-staging/review-\"*\" fetch \"*) kind=prepare ;;\n  *\" fetch \"*\":refs/forge/proposals/\"*) kind=publish ;;\n  *) kind=other ;;\nesac\nif [ \"$kind\" = \"$(cat '{mode}')\" ]; then\n  touch '{marker}'\n  for n in $(seq 1 1200); do [ -f '{release}' ] && break; sleep .025; done\nfi\nexec '{real}' \"$@\"\n",
            mode = mode.display(),
            marker = marker.display(),
            release = release.display(),
            real = real_git,
        ),
    )
    .unwrap();
    fs::set_permissions(shim.join("git"), fs::Permissions::from_mode(0o700)).unwrap();
    let shim_path = format!("{}:{}", shim.display(), std::env::var("PATH").unwrap());
    let users = root.join("users.tsv");
    fs::write(&users, "66\tauthor\n").unwrap();
    let map = root.join("map.tsv");
    fs::write(&map, "91\tlead/target\n72\tauthor/source\n").unwrap();
    let records = root.join("reviews.ndjson");
    let checkout = root.join("client");
    let backup = root.join("backup");
    let postgres = Postgres::start(&live);
    let lead_token = String::from_utf8(checked(postgres.forge().args(["create-user", "lead"])))
        .unwrap()
        .trim()
        .to_owned();
    let author_token = String::from_utf8(checked(postgres.forge().args(["create-user", "author"])))
        .unwrap()
        .trim()
        .to_owned();
    let cli_command = |extra: &[&str]| {
        let mut command = postgres.forge();
        command
            .args([
                "import-merge-requests",
                "--owner",
                "lead",
                "--name",
                "target",
                "--source-project",
                "91",
                "--projects",
                map.to_str().unwrap(),
                "--actor",
                "lead",
                "--users",
                users.to_str().unwrap(),
                "--repos",
                repos.to_str().unwrap(),
                "--source",
                records.to_str().unwrap(),
            ])
            .args(extra);
        command
    };
    // The CLI runs in its own process group so the test can SIGKILL the whole
    // tree, and its git children pass through the mode-armed shim.
    let start_cli = |gate: &str, extra: &[&str]| {
        fs::write(&mode, gate).unwrap();
        let _ = fs::remove_file(&marker);
        let _ = fs::remove_file(&release);
        let mut command = cli_command(extra);
        command
            .env("PATH", shim_path.clone())
            .env(
                "GIT_CONFIG_GLOBAL",
                root.join("gitconfig").to_str().unwrap(),
            )
            .env("GIT_CONFIG_NOSYSTEM", "1")
            .env("GIT_TERMINAL_PROMPT", "0")
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .process_group(0);
        let child = command.spawn().unwrap();
        let pid = child.id();
        let (tx, rx) = mpsc::channel();
        thread::spawn(move || {
            let output = child.wait_with_output().unwrap();
            tx.send(output).unwrap();
        });
        wait_for(5, &format!("CLI reaching {gate}"), || {
            if let Ok(output) = rx.try_recv() {
                panic!(
                    "CLI exited before reaching {gate}: {}",
                    String::from_utf8_lossy(&output.stdout)
                );
            }
            marker.exists().then_some(())
        });
        (pid, rx)
    };
    let (app, base) = serve(postgres.forge(), &live);
    let lead = GitAccount::with_token(&live, &base, "lead", &lead_token);
    let author = GitAccount::with_token(&live, &base, "author", &author_token);
    checked(author.git(&live).args(["lfs", "install", "--skip-repo"]));
    let (status, body) = request(&base, "/api/v4/user", &["--header", &lead.private]);
    assert_eq!(status, 200, "{body}");
    let lead_user: Value = serde_json::from_str(&body).unwrap();
    let lead_id = lead_user["id"].as_i64().unwrap();
    let (status, body) = request(&base, "/api/v4/user", &["--header", &author.private]);
    assert_eq!(status, 200, "{body}");
    let author_user: Value = serde_json::from_str(&body).unwrap();
    let author_id = author_user["id"].as_i64().unwrap();
    let (status, body) = request(
        &base,
        "/api/v4/projects",
        &[
            "--header",
            &lead.private,
            "--json",
            r#"{"name":"target","initialize_with_readme":true}"#,
        ],
    );
    assert_eq!(status, 201, "{body}");
    let target: Value = serde_json::from_str(&body).unwrap();
    let target_id = target["id"].as_i64().unwrap();
    let (status, body) = request(
        &base,
        &format!("/api/v4/projects/{target_id}/members"),
        &[
            "--header",
            &lead.private,
            "--json",
            &json!({"user_id": author_id, "access_level": 20}).to_string(),
        ],
    );
    assert_eq!(status, 201, "{body}");
    let (status, body) = request(
        &base,
        &format!("/api/v4/projects/{target_id}/repository/branches"),
        &[
            "--header",
            &lead.private,
            "--json",
            r#"{"branch":"stable","ref":"main"}"#,
        ],
    );
    assert_eq!(status, 201, "{body}");
    let (status, body) = request(
        &base,
        &format!("/api/v4/projects/{target_id}/fork"),
        &[
            "--header",
            &author.private,
            "--json",
            r#"{"path":"source"}"#,
        ],
    );
    assert_eq!(status, 201, "{body}");
    let forked: Value = serde_json::from_str(&body).unwrap();
    let fork_id = forked["id"].as_i64().unwrap();
    let (status, body) = request(
        &base,
        &format!("/api/v4/projects/{fork_id}/members"),
        &[
            "--header",
            &author.private,
            "--json",
            &json!({"user_id": lead_id, "access_level": 20}).to_string(),
        ],
    );
    assert_eq!(status, 201, "{body}");
    checked(author.git(&live).args([
        "clone",
        forked["http_url_to_repo"].as_str().unwrap(),
        checkout.to_str().unwrap(),
    ]));
    let old = String::from_utf8(checked(author.git(&checkout).args(["rev-parse", "HEAD"])))
        .unwrap()
        .trim()
        .to_owned();
    checked(author.git(&checkout).args(["switch", "-c", "topic"]));
    checked(author.git(&checkout).args(["lfs", "track", "*.bin"]));
    let chunk = b"exact fork bytes\0";
    let mut content = Vec::new();
    for _ in 0..1700 {
        content.extend_from_slice(chunk);
    }
    fs::write(checkout.join("asset.bin"), &content).unwrap();
    checked(author.git(&checkout).args(["add", "."]));
    checked(
        author
            .git(&checkout)
            .args(["commit", "-m", "Keep proposed file"]),
    );
    checked(author.git(&checkout).args(["push", "origin", "topic"]));
    let head = String::from_utf8(checked(author.git(&checkout).args(["rev-parse", "HEAD"])))
        .unwrap()
        .trim()
        .to_owned();
    let record = json!({
        "title": "Durable cross-project import",
        "source_branch": "topic",
        "author_id": 66,
        "state": "opened",
        "source_project_id": 72,
        "target_project_id": 91,
        "source_branch_sha": head,
        "target_branch_sha": old,
        "created_at": "2024-01-02T00:00:00Z",
        "updated_at": "2024-01-02T00:00:00Z",
    });
    let mut manifest = String::new();
    for (id, iid, branch) in [(103, 3, "main"), (105, 5, "stable")] {
        let mut entry = record.clone();
        entry["id"] = json!(id);
        entry["iid"] = json!(iid);
        entry["target_branch"] = json!(branch);
        manifest.push_str(&entry.to_string());
        manifest.push('\n');
    }
    fs::write(&records, manifest).unwrap();
    drop(app);
    // A dry run copies proposals outside the storage, so even SIGKILL leaves
    // no staged files, and the server can start while a preview is running.
    let (killed_pid, killed_rx) = start_cli("preview", &["--dry-run"]);
    assert!(staging_dirs(&stage, "").is_empty());
    assert_eq!(
        unsafe { libc::killpg(killed_pid as libc::pid_t, libc::SIGKILL) },
        0
    );
    killed_rx
        .recv_timeout(Duration::from_secs(10))
        .expect("the killed dry run never exits");
    assert!(staging_dirs(&stage, "").is_empty());
    assert_eq!(sql(&postgres, "SELECT count(*) FROM reviews"), "0");

    let app_log = live.join("startup.log");
    let start_server = || {
        let mut command = postgres.forge();
        command.env_remove("FORGE_SSH_LISTEN").args([
            "serve",
            "--listen",
            "127.0.0.1:0",
            "--ssh-listen",
            "127.0.0.1:0",
            "--repos",
            repos.to_str().unwrap(),
        ]);
        let mut server = TestProcess::start(&mut command, &app_log);
        wait_for(15, "the server to take the storage lock", || {
            let log = fs::read_to_string(&app_log).unwrap();
            assert!(server.0.try_wait().unwrap().is_none(), "{log}");
            root_owned(&repos).then_some(())
        });
        server
    };
    let listening = |server: &mut TestProcess| {
        wait_for(15, "the HTTP listener", || {
            let log = fs::read_to_string(&app_log).unwrap();
            assert!(server.0.try_wait().unwrap().is_none(), "{log}");
            log.split_inclusive('\n').find_map(|line| {
                line.strip_suffix('\n')?
                    .strip_prefix("Listening on ")
                    .map(str::to_owned)
            })
        })
    };

    // A real import holds the staging lock. The server waits for it, keeps the
    // copies in use, and removes them once the import is dead.
    let (import_pid, import_rx) = start_cli("prepare", &[]);
    let mut server = start_server();
    thread::sleep(Duration::from_secs(1));
    let log = fs::read_to_string(&app_log).unwrap();
    assert!(!log.contains("Listening on"), "{log}");
    assert!(
        !staging_dirs(&stage, "review-").is_empty(),
        "the import never staged its copies"
    );
    assert_eq!(
        unsafe { libc::killpg(import_pid as libc::pid_t, libc::SIGKILL) },
        0
    );
    import_rx
        .recv_timeout(Duration::from_secs(10))
        .expect("the killed import never exits");
    listening(&mut server);
    assert!(staging_dirs(&stage, "review-").is_empty());
    assert_eq!(sql(&postgres, "SELECT count(*) FROM reviews"), "0");
    drop(server);

    let (_dry_pid, dry_rx) = start_cli("preview", &["--dry-run"]);
    let mut server = start_server();
    assert!(staging_dirs(&stage, "review-").is_empty());
    fs::write(&release, b"").unwrap();
    let dry = dry_rx
        .recv_timeout(Duration::from_secs(45))
        .expect("the dry run never finishes");
    assert!(
        dry.status.success(),
        "{}",
        String::from_utf8_lossy(&dry.stderr)
    );
    assert!(
        String::from_utf8_lossy(&dry.stdout).contains("dry run: 2 merge requests"),
        "{}",
        String::from_utf8_lossy(&dry.stdout)
    );
    let address = listening(&mut server);
    let base = format!("http://{address}");
    // The live service is running, so normal authenticated Git can delete the
    // branch after the crash.
    let author = GitAccount::with_token(&live, &base, "author", &author_token);
    let (status, body) = request(
        &base,
        &format!("/api/v4/projects/{fork_id}"),
        &["--header", &author.private],
    );
    assert_eq!(status, 200, "{body}");
    let fork: Value = serde_json::from_str(&body).unwrap();
    let fork_url = fork["http_url_to_repo"].as_str().unwrap().to_owned();
    checked(
        author
            .git(&checkout)
            .args(["remote", "set-url", "origin", &fork_url]),
    );
    assert_eq!(sql(&postgres, "SELECT count(*) FROM reviews"), "0");
    let (cli_pid, cli_rx) = start_cli("publish", &[]);
    // The SQL commit and the parked snapshots are durable before the
    // publication transfer, and the SIGKILL leaves exactly that state.
    assert_eq!(
        sql(
            &postgres,
            "SELECT count(*) FROM review_sources WHERE initial_sha IS NOT NULL"
        ),
        "2"
    );
    assert_eq!(staging_dirs(&stage, "pending-review-").len(), 2);
    assert_eq!(
        unsafe { libc::killpg(cli_pid as libc::pid_t, libc::SIGKILL) },
        0,
        "the interrupted import died on its own"
    );
    cli_rx
        .recv_timeout(Duration::from_secs(10))
        .expect("the killed CLI never exits");
    checked(author.git(&checkout).args(["push", "origin", ":topic"]));
    drop(server);
    fs::write(&release, b"").unwrap();
    checked(postgres.forge().args([
        "backup",
        "--repos",
        repos.to_str().unwrap(),
        "--destination",
        backup.to_str().unwrap(),
    ]));
    let manifest: Value =
        serde_json::from_str(&fs::read_to_string(backup.join("manifest.json")).unwrap()).unwrap();
    assert_eq!(manifest["version"], json!(2));
    assert_eq!(manifest["pending_reviews"].as_array().unwrap().len(), 2);
    // The retry recognizes the durable requests, publishes them from the
    // parked snapshots and leaves nothing pending.
    let mut retry = cli_command(&[]);
    retry
        .env(
            "GIT_CONFIG_GLOBAL",
            root.join("gitconfig").to_str().unwrap(),
        )
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .env("GIT_TERMINAL_PROMPT", "0");
    let retry_out = String::from_utf8_lossy(&checked(&mut retry)).to_string();
    assert!(retry_out.contains("2 previously imported"), "{retry_out}");
    assert!(
        staging_dirs(&stage, "pending-review-").is_empty(),
        "{retry_out}"
    );
    let content = content.clone();
    let head = head.clone();
    let verify = |base: &str, storage: &Path, pg: &Postgres| {
        let lead = GitAccount::with_token(root, base, "lead", &lead_token);
        let (status, body) = request(
            base,
            &format!("/api/v4/projects/{target_id}/merge_requests"),
            &["--header", &lead.private],
        );
        assert_eq!(status, 200, "{body}");
        let listed: Vec<Value> = serde_json::from_str(&body).unwrap();
        let mut iids: Vec<i64> = listed
            .iter()
            .map(|mr| mr["iid"].as_i64().unwrap())
            .collect();
        iids.sort_unstable();
        assert_eq!(iids, vec![3, 5]);
        let oid = format!("{:x}", Sha256::digest(&content));
        for iid in [3, 5] {
            let (status, body) = request(
                base,
                &format!("/api/v4/projects/{target_id}/merge_requests/{iid}"),
                &["--header", &lead.private],
            );
            assert_eq!(status, 200, "{body}");
            let mr: Value = serde_json::from_str(&body).unwrap();
            assert_eq!(mr["sha"], json!(head));
            assert_eq!(mr["source_project_id"], json!(fork_id));
            let (status, body) = request(
                base,
                &format!("/api/v4/projects/{target_id}/merge_requests/{iid}/changes"),
                &["--header", &lead.private],
            );
            assert_eq!(status, 200, "{body}");
            let changes: Value = serde_json::from_str(&body).unwrap();
            let asset = changes["changes"]
                .as_array()
                .unwrap()
                .iter()
                .find(|change| change["new_path"] == json!("asset.bin"))
                .expect("the imported diff has the asset");
            assert!(asset["diff"].as_str().unwrap().contains(&oid), "{body}");
        }
        let uuid = sql(
            pg,
            &format!("SELECT id FROM public.forge_projects WHERE api_id={target_id}"),
        );
        let object = storage
            .join(format!("{uuid}.git"))
            .join("forge-lfs")
            .join(&oid[..2])
            .join(&oid[2..]);
        assert_eq!(fs::read(&object).unwrap(), content);
    };
    let (app, base) = serve(postgres.forge(), &live);
    verify(&base, &repos, &postgres);
    drop(app);
    // The offline backup restores the durable requests, and the first reads
    // publish them from the restored snapshots.
    let restored_pg = Postgres::start(&restored);
    checked(restored_pg.forge().args([
        "restore",
        "--source",
        backup.to_str().unwrap(),
        "--repos",
        restored.join("repos").to_str().unwrap(),
    ]));
    let (_app, base) = serve(restored_pg.forge(), &restored);
    verify(&base, &restored.join("repos"), &restored_pg);
    assert!(
        staging_dirs(
            &restored.join("repos").join(".forge-fork-staging"),
            "pending-review-"
        )
        .is_empty()
    );
}
