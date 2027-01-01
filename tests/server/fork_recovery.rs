use super::{GitAccount, Postgres, checked, request, serve, wait_for};
use serde_json::{Value, json};
use std::{
    fs,
    io::{BufRead, BufReader, Write},
    os::unix::fs::PermissionsExt,
    process::{Child, ChildStdin, ChildStdout, Command, Output, Stdio},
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

// A psql session that takes one advisory lock and stays until its stdin closes.
fn advisory_gate(db: &Postgres, lock: &str) -> (Child, ChildStdin, BufReader<ChildStdout>) {
    let mut child = Command::new("psql")
        .args(["-XAtq", db.dsn.as_str()])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let mut stdin = child.stdin.take().unwrap();
    let stdout = BufReader::new(child.stdout.take().unwrap());
    writeln!(stdin, "SELECT pg_advisory_lock({lock});").unwrap();
    writeln!(stdin, "\\echo READY").unwrap();
    stdin.flush().unwrap();
    (child, stdin, stdout)
}

fn wait_ready(stdout: &mut BufReader<ChildStdout>) {
    for _ in 0..200 {
        let mut line = String::new();
        if stdout.read_line(&mut line).unwrap() == 0 || line.trim() == "READY" {
            assert_eq!(line.trim(), "READY", "the advisory lock gate died");
            return;
        }
    }
    panic!("the advisory lock gate never reported READY");
}

// A fork creation in its own process so the test can act while the staging
// copy waits and kill the server while the final update is parked. The
// trailing write-out keeps the HTTP status for the assertions that expect one.
fn post_fork(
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

// Hold every staging copy and interrupt a private fork's publication: a lost
// source membership, a tightened namespace policy and a rotated token each
// fail the recheck after the copy, and a process killed on the final ready
// update leaves an invisible row and repository that a same-recipe replay
// resumes with the original snapshot even after the upstream advances.
#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn fork_recovery_rechecks_access_and_replays_published_copy() {
    let root = tempfile::Builder::new()
        .prefix("forge-fork-resume-")
        .tempdir()
        .unwrap();
    let root = root.path();
    // The git shim holds every staging copy until the test removes the gate.
    let shim = root.join("bin");
    fs::create_dir(&shim).unwrap();
    let gate = root.join("pause-copy");
    let reached = root.join("copy-started");
    let real_git = String::from_utf8(checked(Command::new("sh").args(["-c", "command -v git"])))
        .unwrap()
        .trim()
        .to_owned();
    fs::write(
        shim.join("git"),
        format!(
            "#!/bin/sh\ncase \"$*\" in\n  *\".forge-fork-staging/\"*\" fetch \"*)\n    if [ -e '{gate}' ]; then touch '{reached}'; while [ -e '{gate}' ]; do sleep .02; done; fi;;\nesac\nexec '{real}' \"$@\"\n",
            gate = gate.display(),
            reached = reached.display(),
            real = real_git,
        ),
    )
    .unwrap();
    fs::set_permissions(shim.join("git"), fs::Permissions::from_mode(0o700)).unwrap();
    let shim_path = format!("{}:{}", shim.display(), std::env::var("PATH").unwrap());
    let postgres = Postgres::start(root);
    let owner_token = String::from_utf8(checked(postgres.forge().args(["create-user", "owner"])))
        .unwrap()
        .trim()
        .to_owned();
    let mut reader_token =
        String::from_utf8(checked(postgres.forge().args(["create-user", "reader"])))
            .unwrap()
            .trim()
            .to_owned();
    let server = |pg: &Postgres| {
        let mut command = pg.forge();
        command.env("PATH", shim_path.clone());
        command
    };
    let (mut app, base) = serve(server(&postgres), root);
    let owner = GitAccount::with_token(root, &base, "owner", &owner_token);
    let mut reader = GitAccount::with_token(root, &base, "reader", &reader_token);
    let (status, body) = request(&base, "/api/v4/user", &["--header", &reader.private]);
    assert_eq!(status, 200, "{body}");
    let reader_user: Value = serde_json::from_str(&body).unwrap();
    let reader_id = reader_user["id"].as_i64().unwrap();
    let (status, body) = request(
        &base,
        "/api/v4/projects",
        &[
            "--header",
            &owner.private,
            "--json",
            r#"{"name":"origin","initialize_with_readme":true}"#,
        ],
    );
    assert_eq!(status, 201, "{body}");
    let parent: Value = serde_json::from_str(&body).unwrap();
    let parent_id = parent["id"].as_i64().unwrap();
    let parent_url = parent["http_url_to_repo"].as_str().unwrap().to_owned();
    let members = format!("/api/v4/projects/{parent_id}/members");
    let add_reader = || {
        request(
            &base,
            &members,
            &[
                "--header",
                &owner.private,
                "--json",
                &json!({"user_id": reader_id, "access_level": 20}).to_string(),
            ],
        )
    };
    assert_eq!(add_reader().0, 201);
    let (status, body) = request(
        &base,
        "/api/v4/groups",
        &[
            "--header",
            &owner.private,
            "--json",
            r#"{"name":"Team","path":"team","project_creation_level":"developer"}"#,
        ],
    );
    assert_eq!(status, 201, "{body}");
    let group: Value = serde_json::from_str(&body).unwrap();
    let group_id = group["id"].as_i64().unwrap();
    let (status, body) = request(
        &base,
        &format!("/api/v4/groups/{group_id}/members"),
        &[
            "--header",
            &owner.private,
            "--json",
            &json!({"user_id": reader_id, "access_level": 30}).to_string(),
        ],
    );
    assert_eq!(status, 201, "{body}");
    let set_creation_level = |level: &str| {
        request(
            &base,
            &format!("/api/v4/groups/{group_id}"),
            &[
                "--header",
                &owner.private,
                "--request",
                "PUT",
                "--json",
                &json!({"project_creation_level": level}).to_string(),
            ],
        )
    };
    let fork_route = format!("/api/v4/projects/{parent_id}/fork");
    let original = String::from_utf8(checked(owner.git(root).args([
        "ls-remote",
        &parent_url,
        "HEAD",
    ])))
    .unwrap();
    // Each permission change lands while the staging copy waits, so the
    // publication recheck must reject it before any project row is written.
    for (mode, expected) in [("source", 404), ("namespace", 403), ("token", 401)] {
        let _ = fs::remove_file(&reached);
        fs::write(&gate, b"").unwrap();
        let (rx, call) = post_fork(
            format!("{base}{fork_route}"),
            json!({"path": format!("during-{mode}"), "namespace_path": "team"}).to_string(),
            reader.private.clone(),
        );
        wait_for(5, "the fork to reach the isolated Git copy", || {
            if let Ok(outcome) = rx.try_recv() {
                panic!("fork returned before the isolated Git copy: {outcome:?}");
            }
            reached.exists().then_some(())
        });
        if mode == "source" {
            let (status, body) = request(
                &base,
                &format!("{members}/{reader_id}"),
                &["--header", &owner.private, "--request", "DELETE"],
            );
            assert_eq!(status, 204, "{body}");
        } else if mode == "namespace" {
            assert_eq!(set_creation_level("maintainer").0, 200);
        } else {
            reader_token =
                String::from_utf8(checked(postgres.forge().args(["rotate-token", "reader"])))
                    .unwrap()
                    .trim()
                    .to_owned();
            reader = GitAccount::with_token(root, &base, "reader", &reader_token);
        }
        fs::remove_file(&gate).unwrap();
        let output = rx
            .recv_timeout(Duration::from_secs(10))
            .expect("the parked fork never returns");
        let output = output.expect("curl runs");
        assert_eq!(http_status(&output), expected, "{mode}");
        call.join().unwrap();
        assert_eq!(
            sql(
                &postgres,
                "SELECT count(*) FROM public.forge_projects WHERE name LIKE 'during-%'"
            ),
            "0"
        );
        if mode == "source" {
            assert_eq!(add_reader().0, 201);
        } else if mode == "namespace" {
            assert_eq!(set_creation_level("developer").0, 200);
        }
    }
    // The trigger parks the final ready update on the advisory lock while the
    // test kills the server: the row and the renamed repository survive, and
    // the fork stays invisible until the same recipe is replayed.
    sql(
        &postgres,
        "CREATE FUNCTION hold_fork_publication() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN IF NEW.ready AND NEW.path='recovered' THEN PERFORM pg_advisory_xact_lock(25486218); END IF; RETURN NEW; END $$; CREATE TRIGGER hold_fork BEFORE UPDATE OF ready ON public.projects FOR EACH ROW EXECUTE FUNCTION hold_fork_publication()",
    );
    let (mut blocker, blocker_stdin, mut blocker_stdout) = advisory_gate(&postgres, "25486218");
    wait_ready(&mut blocker_stdout);
    let (rx, call) = post_fork(
        format!("{base}{fork_route}"),
        json!({"path": "recovered"}).to_string(),
        reader.private.clone(),
    );
    wait_for(5, "the fork to reach the final PostgreSQL update", || {
        if let Ok(outcome) = rx.try_recv() {
            panic!("fork returned before the final PostgreSQL update: {outcome:?}");
        }
        (sql(
            &postgres,
            "SELECT EXISTS(SELECT FROM pg_locks WHERE locktype='advisory' AND objid=25486218 AND NOT granted)",
        ) == "t")
            .then_some(())
    });
    let row = sql(
        &postgres,
        "SELECT id,api_id FROM public.forge_projects WHERE name='recovered' AND NOT ready",
    );
    let (project_uuid, public_id) = row.split_once('|').expect("the unpublished fork row");
    assert!(
        root.join("repos")
            .join(format!("{project_uuid}.git"))
            .join("HEAD")
            .is_file()
    );
    assert_eq!(
        request(
            &base,
            &format!("/api/v4/projects/{public_id}"),
            &["--header", &reader.private]
        )
        .0,
        404
    );
    app.0.kill().unwrap();
    app.0.wait().unwrap();
    drop(blocker_stdin);
    blocker.wait().unwrap();
    let output = rx
        .recv_timeout(Duration::from_secs(10))
        .expect("the interrupted fork never returns");
    let output = output.expect("curl runs");
    assert!(
        !output.status.success(),
        "a killed process returned an HTTP reply: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    call.join().unwrap();
    sql(
        &postgres,
        "DROP TRIGGER hold_fork ON public.projects; DROP FUNCTION hold_fork_publication()",
    );
    drop(app);
    // A crash during copying may also leave an isolated pre-reservation
    // directory, which the next startup clears.
    let leftover = root
        .join("repos")
        .join(".forge-fork-staging")
        .join("copy-interrupted");
    fs::create_dir(&leftover).unwrap();
    let (app, base) = serve(server(&postgres), root);
    // The restarted server owns a new address, so the Git credentials are
    // re-bound to it.
    let owner = GitAccount::with_token(root, &base, "owner", &owner_token);
    let reader = GitAccount::with_token(root, &base, "reader", &reader_token);
    assert!(!leftover.exists(), "startup must clear the orphan copy");
    let (status, body) = request(
        &base,
        "/api/projects",
        &[
            "--header",
            &reader.basic,
            "--json",
            r#"{"name":"recovered"}"#,
        ],
    );
    assert_eq!(status, 409, "{body}");
    assert_eq!(
        request(
            &base,
            &fork_route,
            &[
                "--header",
                &reader.private,
                "--json",
                r#"{"path":"recovered","branches":"main"}"#
            ]
        )
        .0,
        409
    );
    assert_eq!(
        request(
            &base,
            &format!("/api/v4/projects/{public_id}"),
            &["--header", &reader.private]
        )
        .0,
        404
    );
    // Now the upstream advances. Retrying the published-on-disk fork with the
    // original recipe must keep its original copy. The restarted server owns
    // a new address, so the project URL is read from it again.
    let (status, body) = request(
        &base,
        &format!("/api/v4/projects/{parent_id}"),
        &["--header", &owner.private],
    );
    assert_eq!(status, 200, "{body}");
    let current: Value = serde_json::from_str(&body).unwrap();
    let parent_url = current["http_url_to_repo"].as_str().unwrap().to_owned();
    let work = root.join("advance");
    checked(
        owner
            .git(root)
            .args(["clone", &parent_url, work.to_str().unwrap()]),
    );
    checked(owner.git(&work).args([
        "-c",
        "user.name=Owner",
        "-c",
        "user.email=owner@local.invalid",
        "commit",
        "--allow-empty",
        "-m",
        "Advance upstream",
    ]));
    checked(owner.git(&work).args(["push", "origin", "HEAD"]));
    fs::write(&gate, b"").unwrap();
    let _ = fs::remove_file(&reached);
    let (status, body) = request(
        &base,
        &fork_route,
        &[
            "--header",
            &reader.private,
            "--json",
            r#"{"path":"recovered"}"#,
        ],
    );
    assert_eq!(status, 201, "{body}");
    let replayed: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(replayed["id"], json!(public_id.parse::<i64>().unwrap()));
    assert!(!reached.exists(), "the replay copied the fork again");
    fs::remove_file(&gate).unwrap();
    let (status, body) = request(
        &base,
        &format!("/api/v4/projects/{public_id}"),
        &["--header", &reader.private],
    );
    assert_eq!(status, 200, "{body}");
    let fork: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(fork["forked_from_project"]["id"], json!(parent_id));
    assert_eq!(
        String::from_utf8(checked(reader.git(root).args([
            "ls-remote",
            fork["http_url_to_repo"].as_str().unwrap(),
            "HEAD",
        ])))
        .unwrap(),
        original
    );
    assert_ne!(
        String::from_utf8(checked(owner.git(root).args([
            "ls-remote",
            &parent_url,
            "HEAD"
        ])))
        .unwrap(),
        original
    );
    assert_eq!(
        sql(
            &postgres,
            "SELECT count(*) FROM public.forge_projects WHERE name='recovered' AND ready"
        ),
        "1"
    );
    drop(app);
}
