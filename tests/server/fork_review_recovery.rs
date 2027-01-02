use super::{GitAccount, Postgres, checked, request, serve, wait_for};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    fs,
    os::unix::fs::PermissionsExt,
    process::{Command, Output},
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

// A proposal submission in its own process so the test can act on the cluster
// while the staging copy waits. The trailing write-out keeps the HTTP status.
fn post_mr(
    url: String,
    payload: String,
    header: String,
) -> (
    mpsc::Receiver<std::io::Result<Output>>,
    thread::JoinHandle<()>,
) {
    let (tx, rx) = mpsc::channel();
    let call = thread::spawn(move || {
        let output = Command::new("curl")
            .args([
                "--silent",
                "--show-error",
                "--noproxy",
                "*",
                "--max-time",
                "25",
                "--write-out",
                "\n%{http_code}",
                "--header",
                &header,
                "--json",
                &payload,
                &url,
            ])
            .output();
        let _ = tx.send(output);
    });
    (rx, call)
}

fn http_status(output: &Output) -> u16 {
    String::from_utf8(output.stdout.clone())
        .unwrap()
        .lines()
        .last()
        .expect("curl wrote a status")
        .parse()
        .unwrap()
}

// Hold the staging copy of a fork proposal, rotate the author's token or
// revoke the reader grant before the proposal is published, then fail the
// initial publication transfer: exactly one MR survives, and the pinned LFS
// snapshot outlives the source branch deletion, the offline backup and the
// restart, and the restored cluster serves the same diff with the same
// rejected merge.
#[test]
#[ignore = "requires local PostgreSQL executables, Git, git-lfs and curl"]
fn fork_review_recovery_survives_rotation_revocation_and_restore() {
    let root = tempfile::Builder::new()
        .prefix("forge-cross-recover-")
        .tempdir()
        .unwrap();
    let root = root.path();
    let live = root.join("live");
    let restored = root.join("restored");
    fs::create_dir(&live).unwrap();
    fs::create_dir(&restored).unwrap();
    // The git shim pauses the staging copy of the proposal branch and fails
    // the first publication transfer into the target's proposal ref.
    let shim = root.join("bin");
    fs::create_dir(&shim).unwrap();
    let pause = root.join("pause");
    let started = root.join("copy-started");
    let go = root.join("go");
    let fail = root.join("fail-first-publication");
    let real_git = String::from_utf8(checked(Command::new("sh").args(["-c", "command -v git"])))
        .unwrap()
        .trim()
        .to_owned();
    fs::write(
        shim.join("git"),
        format!(
            "#!/bin/sh\ncase \"$*\" in\n  *\".forge-fork-staging/review-\"*\" fetch \"*)\n    if [ -e '{pause}' ]; then\n      touch '{started}'\n      for n in $(seq 1 500); do [ -e '{go}' ] && break; sleep .02; done\n    fi ;;\n  *\" fetch \"*\":refs/forge/proposals/\"*)\n    if [ -e '{fail}' ]; then exit 1; fi ;;\nesac\nexec '{real}' \"$@\"\n",
            pause = pause.display(),
            started = started.display(),
            go = go.display(),
            fail = fail.display(),
            real = real_git,
        ),
    )
    .unwrap();
    fs::set_permissions(shim.join("git"), fs::Permissions::from_mode(0o700)).unwrap();
    let shim_path = format!("{}:{}", shim.display(), std::env::var("PATH").unwrap());
    let postgres = Postgres::start(&live);
    let owner_token = String::from_utf8(checked(postgres.forge().args(["create-user", "owner"])))
        .unwrap()
        .trim()
        .to_owned();
    let author_token = String::from_utf8(checked(postgres.forge().args(["create-user", "author"])))
        .unwrap()
        .trim()
        .to_owned();
    let server = |pg: &Postgres| {
        let mut command = pg.forge();
        command.env("PATH", shim_path.clone());
        command
    };
    let (app, base) = serve(server(&postgres), &live);
    let owner = GitAccount::with_token(&live, &base, "owner", &owner_token);
    let mut author = GitAccount::with_token(&live, &base, "author", &author_token);
    checked(author.git(&live).args(["lfs", "install", "--skip-repo"]));
    let (status, body) = request(
        &base,
        "/api/v4/projects",
        &[
            "--header",
            &owner.private,
            "--json",
            r#"{"name":"original","initialize_with_readme":true,"merge_method":"ff"}"#,
        ],
    );
    assert_eq!(status, 201, "{body}");
    let target: Value = serde_json::from_str(&body).unwrap();
    let target_api = target["id"].as_i64().unwrap();
    let (status, body) = request(&base, "/api/v4/user", &["--header", &author.private]);
    assert_eq!(status, 200, "{body}");
    let author_user: Value = serde_json::from_str(&body).unwrap();
    let author_id = author_user["id"].as_i64().unwrap();
    let members = format!("/api/v4/projects/{target_api}/members");
    let add_reader = || {
        request(
            &base,
            &members,
            &[
                "--header",
                &owner.private,
                "--json",
                &json!({"user_id": author_id, "access_level": 20}).to_string(),
            ],
        )
    };
    assert_eq!(add_reader().0, 201);
    let (status, body) = request(
        &base,
        &format!("/api/v4/projects/{target_api}/fork"),
        &["--header", &author.private, "--json", "{}"],
    );
    assert_eq!(status, 201, "{body}");
    let forked: Value = serde_json::from_str(&body).unwrap();
    let fork_id = forked["id"].as_i64().unwrap();
    let clone = root.join("client");
    checked(author.git(&live).args([
        "clone",
        forked["http_url_to_repo"].as_str().unwrap(),
        clone.to_str().unwrap(),
    ]));
    checked(author.git(&clone).args(["switch", "-c", "proposal"]));
    checked(author.git(&clone).args(["lfs", "install", "--local"]));
    checked(author.git(&clone).args(["lfs", "track", "*.bin"]));
    let mut contents = Vec::new();
    for _ in 0..3200 {
        contents.extend_from_slice(b"Pending initial review content\0");
    }
    fs::write(clone.join("new.bin"), &contents).unwrap();
    checked(author.git(&clone).args(["add", "."]));
    checked(author.git(&clone).args(["commit", "-m", "New proposal"]));
    checked(author.git(&clone).args(["push", "origin", "proposal"]));
    let head = String::from_utf8(checked(author.git(&clone).args(["rev-parse", "HEAD"])))
        .unwrap()
        .trim()
        .to_owned();
    let route = format!("/api/v4/projects/{fork_id}/merge_requests");
    let payload = json!({
        "source_branch": "proposal",
        "target_branch": "main",
        "target_project_id": target_api,
        "title": "Keep this exact initial snapshot",
    })
    .to_string();
    // A rotated token or a revoked reader grant must reject the submission
    // before any review row is allocated.
    for (action, expected) in [("rotate", 401), ("revoke", 409)] {
        fs::write(&pause, b"").unwrap();
        let _ = fs::remove_file(&started);
        let _ = fs::remove_file(&go);
        let (rx, call) = post_mr(
            format!("{base}{route}"),
            payload.clone(),
            author.private.clone(),
        );
        wait_for(
            5,
            "the submission to start copying the source branch",
            || {
                if let Ok(outcome) = rx.try_recv() {
                    panic!("submission returned before the staging copy: {outcome:?}");
                }
                started.exists().then_some(())
            },
        );
        if action == "rotate" {
            let rotated =
                String::from_utf8(checked(postgres.forge().args(["rotate-token", "author"])))
                    .unwrap()
                    .trim()
                    .to_owned();
            author = GitAccount::with_token(&live, &base, "author", &rotated);
        } else {
            request(
                &base,
                &format!("{members}/{author_id}"),
                &["--header", &owner.private, "--request", "DELETE"],
            );
        }
        fs::write(&go, b"").unwrap();
        let output = rx
            .recv_timeout(Duration::from_secs(10))
            .expect("the parked submission never returns");
        let output = output.expect("curl runs");
        assert_eq!(http_status(&output), expected);
        call.join().unwrap();
        assert_eq!(sql(&postgres, "SELECT count(*) FROM reviews"), "0");
        if action == "revoke" {
            assert_eq!(add_reader().0, 201);
        }
        fs::remove_file(&pause).unwrap();
    }
    // The publication transfer fails, and the repeated submission cannot
    // allocate a second IID.
    fs::write(&fail, b"").unwrap();
    assert_eq!(
        request(
            &base,
            &route,
            &["--header", &author.private, "--json", &payload]
        )
        .0,
        500
    );
    assert_eq!(
        request(
            &base,
            &route,
            &["--header", &author.private, "--json", &payload]
        )
        .0,
        409
    );
    let (pending, recorded, iid) = {
        let row = sql(
            &postgres,
            "SELECT s.review_id,s.initial_sha,r.iid FROM review_sources s JOIN reviews r ON s.review_id=r.id",
        );
        let mut fields = row.split('|');
        (
            fields.next().unwrap().to_owned(),
            fields.next().unwrap().to_owned(),
            fields.next().unwrap().to_owned(),
        )
    };
    assert_eq!(recorded, head);
    assert_eq!(iid, "1");
    let park = live
        .join("repos")
        .join(".forge-fork-staging")
        .join(format!("pending-review-{pending}"));
    assert!(park.is_dir());
    let target_uuid = sql(
        &postgres,
        &format!("SELECT id FROM public.forge_projects WHERE api_id={target_api}"),
    );
    let target_repo = live.join("repos").join(format!("{target_uuid}.git"));
    let refs = String::from_utf8(checked(
        Command::new("git")
            .args(["--git-dir", target_repo.to_str().unwrap()])
            .env("GIT_CONFIG_NOSYSTEM", "1")
            .env("GIT_CONFIG_GLOBAL", "/dev/null")
            .args(["for-each-ref", "refs/forge/proposals"]),
    ))
    .unwrap();
    assert!(refs.trim().is_empty(), "{refs}");
    // The source branch goes away; the parked snapshot must keep the proposal.
    checked(author.git(&clone).args(["push", "origin", ":proposal"]));
    // The deletion receipt must finish processing while the review is still
    // pending: a pending review survives the deletion, and the offline backup
    // below snapshots that settled state.
    let fork_uuid = sql(
        &postgres,
        &format!("SELECT id FROM public.forge_projects WHERE api_id={fork_id}"),
    );
    let receipt_dir = live
        .join("repos")
        .join(format!("{fork_uuid}.git"))
        .join("forge-pending-pushes");
    wait_for(10, "the deletion receipt to be processed", || {
        let pending = fs::read_dir(&receipt_dir)
            .map(|entries| {
                entries
                    .filter_map(Result::ok)
                    .filter(|entry| {
                        entry
                            .file_type()
                            .map(|kind| kind.is_file())
                            .unwrap_or(false)
                    })
                    .count()
            })
            .unwrap_or(0);
        (pending == 0).then_some(())
    });
    drop(app);
    checked(postgres.forge().args([
        "backup",
        "--repos",
        live.join("repos").to_str().unwrap(),
        "--destination",
        root.join("backup").to_str().unwrap(),
    ]));
    let mut verify = postgres.forge();
    verify
        .args(["verify-backup", "--source"])
        .arg(root.join("backup").to_str().unwrap())
        .arg("--git-fsck");
    let report: Value = serde_json::from_slice(&checked(&mut verify)).unwrap();
    assert_eq!(report["version"], json!(2));
    assert_eq!(report["pending_reviews"], json!(1));
    assert_eq!(report["git_fsck"], json!(true));
    let manifest: Value = serde_json::from_str(
        &fs::read_to_string(root.join("backup").join("manifest.json")).unwrap(),
    )
    .unwrap();
    assert_eq!(manifest["version"], json!(2));
    let manifest_ids: Vec<&str> = manifest["pending_reviews"]
        .as_array()
        .unwrap()
        .iter()
        .map(|entry| entry["id"].as_str().unwrap())
        .collect();
    assert_eq!(manifest_ids, vec![pending.as_str()]);
    fs::remove_file(&fail).unwrap();
    let expected_oid = format!("{:x}", Sha256::digest(&contents));
    let check = |base: &str, account: &GitAccount| {
        let (status, body) = request(
            base,
            &format!("/api/v4/projects/{target_api}/merge_requests/1"),
            &["--header", &account.private],
        );
        assert_eq!(status, 200, "{body}");
        let shown: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(shown["sha"], json!(head));
        assert_eq!(shown["source_project_id"], json!(fork_id));
        assert_eq!(shown["state"], json!("opened"));
        let (status, body) = request(
            base,
            &format!("/api/v4/projects/{target_api}/merge_requests/1/diffs?unidiff=true"),
            &["--header", &account.private],
        );
        assert_eq!(status, 200, "{body}");
        let diffs: Vec<Value> = serde_json::from_str(&body).unwrap();
        assert!(
            diffs.iter().any(|item| item["diff"]
                .as_str()
                .is_some_and(|diff| diff.contains(&expected_oid))),
            "{body}"
        );
        let (status, body) = request(
            base,
            &format!("/api/v4/projects/{target_api}/merge_requests/1/merge"),
            &[
                "--header",
                &account.private,
                "--request",
                "PUT",
                "--json",
                &json!({"sha": head}).to_string(),
            ],
        );
        assert_eq!(status, 409, "{body}");
    };
    let (app, base) = serve(server(&postgres), &live);
    let owner = GitAccount::with_token(&live, &base, "owner", &owner_token);
    check(&base, &owner);
    assert!(!park.exists());
    assert_eq!(
        sql(
            &postgres,
            "SELECT count(*) FROM review_sources WHERE initial_sha IS NOT NULL"
        ),
        "0"
    );
    drop(app);
    // The offline backup restores into a fresh cluster: a role without CREATE
    // cannot load the dump, and a resumed snapshot whose HEAD was altered is
    // rejected until the operator repairs it.
    let restore_pg = Postgres::start(&restored);
    sql(
        &restore_pg,
        "CREATE ROLE loader LOGIN; REVOKE CREATE ON SCHEMA public FROM PUBLIC",
    );
    let (_, rest) = restore_pg.dsn.as_str().split_once('@').unwrap();
    let loader_url = format!("postgresql://loader@{rest}");
    let restore_command = |resume: bool| {
        let mut command = restore_pg.forge();
        command.args([
            "restore",
            "--repos",
            restored.join("repos").to_str().unwrap(),
            "--source",
            root.join("backup").to_str().unwrap(),
        ]);
        if resume {
            command.arg("--resume");
        }
        command
    };
    let mut denied = restore_command(false);
    denied.env("DATABASE_URL", loader_url.as_str());
    let denied = denied.output().unwrap();
    assert!(!denied.status.success());
    assert!(
        String::from_utf8_lossy(&denied.stderr).contains("permission denied"),
        "{}",
        String::from_utf8_lossy(&denied.stderr)
    );
    let published = restored
        .join("repos")
        .join(".forge-fork-staging")
        .join(format!("pending-review-{pending}"))
        .join("HEAD");
    let original_head = fs::read(&published).unwrap();
    fs::write(&published, [&original_head[..], b"changed"].concat()).unwrap();
    let mut altered = restore_command(true);
    let altered = altered.output().unwrap();
    assert!(!altered.status.success());
    assert!(
        String::from_utf8_lossy(&altered.stderr).contains("pending review"),
        "{}",
        String::from_utf8_lossy(&altered.stderr)
    );
    fs::write(&published, &original_head).unwrap();
    let mut repaired = restore_command(true);
    checked(&mut repaired);
    let (_restored_app, base) = serve(server(&restore_pg), &restored);
    let owner = GitAccount::with_token(&restored, &base, "owner", &owner_token);
    check(&base, &owner);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn purge_removes_target_after_fork_review_is_detached() -> anyhow::Result<()> {
    use super::Api;

    let dir = tempfile::tempdir()?;
    let root = dir.path();
    let db = Postgres::start(root);
    let (_app, base) = serve(db.forge(), root);
    let owner = GitAccount::create(&db, root, &base, "owner");
    let author = GitAccount::create(&db, root, &base, "author");
    let owner = Api::new(&base, &owner);
    let author = Api::new(&base, &author);
    let project = |name: &str| {
        let project = owner.post(
            "/api/v4/projects",
            json!({"name":name,"initialize_with_readme":true,"default_branch":"main"}),
        );
        let path = format!("/api/v4/projects/{}", project["id"]);
        (project, path)
    };
    let (target, target_path) = project("target");
    let (control, control_path) = project("control");
    owner.post(
        &format!("{target_path}/members"),
        json!({"user_id":author.get("/api/v4/user")["id"],"access_level":20}),
    );
    let fork = author.post(&format!("{target_path}/fork"), json!({"path":"copy"}));
    let source_path = format!("/api/v4/projects/{}", fork["id"]);
    let proposal = |api: Api, path: &str, content: &str| {
        api.post(
            &format!("{path}/repository/commits"),
            json!({
                "branch":"proposal","start_branch":"main","commit_message":"Add work",
                "actions":[{"action":"create","file_path":"work","content":content}]
            }),
        )
    };
    let fork_head = proposal(author, &source_path, "sample");
    let target_head = proposal(owner, &target_path, "unrelated");
    assert_ne!(fork_head["id"], target_head["id"]);
    let mr = author.post(
        &format!("{source_path}/merge_requests"),
        json!({
            "title":"Review","target_project_id":target["id"],
            "source_branch":"proposal","target_branch":"main"
        }),
    );
    assert_eq!(mr["source_project_id"], fork["id"]);
    assert_eq!(mr["target_project_id"], target["id"]);
    assert_eq!(
        sql(
            &db,
            "SELECT detached, initial_sha IS NULL FROM review_sources"
        ),
        "f|t"
    );

    let control_head = proposal(owner, &control_path, "control");
    let control_mr = owner.post(
        &format!("{control_path}/merge_requests"),
        json!({"title":"Control","source_branch":"proposal","target_branch":"main"}),
    );
    let check_control = || {
        let saved = owner.get(&format!(
            "{control_path}/merge_requests/{}",
            control_mr["iid"]
        ));
        assert_eq!(saved["id"], control_mr["id"]);
        assert_eq!(saved["state"], "opened");
        assert_eq!(saved["sha"], control_head["id"]);
    };

    let purge = |api: Api, path: &str, project: &Value| {
        let id = &project["id"];
        let storage = sql(
            &db,
            &format!("SELECT storage_id FROM projects WHERE id={id}"),
        );
        let repo = root.join("repos").join(format!("{storage}.git"));
        assert!(repo.is_dir());
        api.expect("DELETE", path, None, 202);
        let marked = api.get(path);
        let confirm = json!({"permanently_remove":true,"full_path":marked["path_with_namespace"]});
        api.expect("DELETE", path, Some(confirm), 202);

        let query = format!("SELECT purge_requested FROM projects WHERE id={id}");
        let start = std::time::Instant::now();
        loop {
            let pending = sql(&db, &query);
            if pending.is_empty() && !repo.exists() {
                break;
            }
            assert!(
                start.elapsed() < Duration::from_secs(18),
                "accepted purge of project {id} stalled, purge_requested={pending}, repo_exists={}",
                repo.exists()
            );
            thread::sleep(Duration::from_millis(100));
        }
        api.expect("GET", path, None, 404);
    };
    purge(author, &source_path, &fork);
    assert_eq!(
        sql(
            &db,
            "SELECT p.id FROM review_sources s JOIN projects p ON p.storage_id=s.source_project_id
             WHERE s.detached"
        ),
        target["id"].to_string()
    );

    let detached = owner.get(&format!("{target_path}/merge_requests/{}", mr["iid"]));
    assert_eq!(detached["id"], mr["id"]);
    assert_eq!(detached["state"], "closed");
    assert_eq!(detached["sha"], fork_head["id"]);
    check_control();

    purge(owner, &target_path, &target);
    assert_eq!(sql(&db, "SELECT count(*) FROM review_sources"), "0");
    assert_eq!(
        sql(&db, "SELECT api_id FROM reviews"),
        control_mr["id"].to_string()
    );
    check_control();
    purge(owner, &control_path, &control);
    assert_eq!(sql(&db, "SELECT count(*) FROM reviews"), "0");
    Ok(())
}
