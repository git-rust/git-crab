use super::{
    Postgres, TestProcess, checked, expect_failure, fs, json, post, request, serve, sql, wait_for,
    worker_phase,
};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use serde_json::Value;
use std::{path::Path, process::Command};

const ORIGIN: &str = "https://rehearsal.example.invalid";

fn account(db: &Postgres, root: &Path, username: &str) -> String {
    let token = String::from_utf8(checked(db.forge().args(["create-user", username]))).unwrap();
    let basic = STANDARD.encode(format!("{username}:{}", token.trim()));
    let header = root.join(username);
    fs::write(&header, format!("Authorization: Basic {basic}\n")).unwrap();
    format!("@{}", header.display())
}

fn cutover(db: &Postgres, root: &Path) -> Command {
    let mut command = db.forge();
    command.args(["cutover", "--repos"]).arg(root.join("repos"));
    command
}

fn validation_listener(db: &Postgres, root: &Path, id: &str) -> (TestProcess, String) {
    let log = root.join("validate.log");
    let mut listener = TestProcess::start(
        cutover(db, root).args(["validate", "--checkpoint", id, "--listen", "127.0.0.1:0"]),
        &log,
    );
    let base = wait_for(20, "the isolated validation listener", || {
        assert!(
            listener.0.try_wait().unwrap().is_none(),
            "{}",
            fs::read_to_string(&log).unwrap()
        );
        let text = fs::read_to_string(&log).unwrap();
        let address = crate::listener_address(&text, "Listening on ")?;
        Some(format!("http://{address}"))
    });
    (listener, base)
}

fn restore_frozen(db: &Postgres, root: &Path) -> (tempfile::TempDir, Postgres) {
    let backup = root.join("snapshot");
    checked(
        db.forge()
            .args(["backup", "--repos"])
            .arg(root.join("repos"))
            .arg("--destination")
            .arg(&backup),
    );
    let restored = tempfile::tempdir().unwrap();
    let target = Postgres::start(restored.path());
    checked(
        target
            .forge()
            .args(["restore", "--source"])
            .arg(backup)
            .arg("--repos")
            .arg(restored.path().join("repos")),
    );
    (restored, target)
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git, curl, Python and OpenSSL"]
fn cutover_survives_restart_and_opens_only_the_approved_copy() {
    let live = tempfile::tempdir().unwrap();
    let root = live.path();
    let db = Postgres::start(root);
    assert_eq!(worker_phase(&db)["phase"], "stopped");
    assert_eq!(
        sql(
            &db,
            "SELECT count(*) FROM pg_tables WHERE schemaname='public'"
        ),
        "0"
    );
    sql(&db, "CREATE ROLE observer LOGIN");
    let mut unprivileged = db.dsn.clone();
    unprivileged.set_username("observer").unwrap();
    expect_failure(
        db.forge()
            .env("DATABASE_URL", unprivileged.as_str())
            .arg("worker-status"),
        "operator access",
    );
    let owner = account(&db, root, "owner");
    let revoked = account(&db, root, "revoked");
    let outsider = account(&db, root, "outsider");
    checked(db.forge().args(["grant-instance-admin", "owner"]));
    checked(db.forge().args(["rotate-token", "revoked"]));
    let (app, base) = serve(db.forge(), root);
    let project = post(
        &base,
        "/api/v4/projects",
        &owner,
        json!({"name":"hold","initialize_with_readme":true}),
    );
    let project_path = format!("/api/v4/projects/{}", project["id"]);
    let callback = "https://client.example.invalid/oauth/callback";
    post(
        &base,
        "/api/v4/applications",
        &owner,
        json!({"name":"Rehearsal","redirect_uri":callback,"scopes":"read_user","confidential":true}),
    );
    let redirects = |db: &Postgres| {
        sql(
            db,
            "SELECT unnest(redirect_uris) FROM oauth_applications WHERE name='Rehearsal'",
        )
    };
    assert_eq!(redirects(&db), callback);
    let freeze = || {
        let mut command = cutover(&db, root);
        command.args([
            "freeze",
            "--public-url",
            ORIGIN,
            "--external-fences-confirmed",
        ]);
        command
    };
    assert_eq!(worker_phase(&db)["phase"], "serving");
    expect_failure(&mut freeze(), "database is busy");
    drop(app);
    expect_failure(
        cutover(&db, root).args(["freeze", "--public-url", ORIGIN]),
        "external fences",
    );
    sql(&db, "WITH project AS (SELECT id FROM public.forge_projects WHERE name='hold'),
        pipeline AS (INSERT INTO ci_pipelines (iid,project_id,sha,branch,actor,status,source,checkout_id)
            SELECT 99,id,repeat('a',40),'main','owner','running','api',gen_random_uuid() FROM project RETURNING id),
        job AS (INSERT INTO ci_jobs(pipeline_id,name,stage,stage_index,script,after_script,tags,status,started_at)
            SELECT id,'probe','test',0,ARRAY['echo fixture'],'{}','{}','running',now() FROM pipeline)
        INSERT INTO ci_pipeline_schedules(project_id,owner,description,reference,cron,next_run_at)
            SELECT id,'owner','due','main','0 0 * * *',now()-interval '1 minute' FROM project;
        WITH hook AS (INSERT INTO system_webhooks(url) VALUES ('http://127.0.0.1:1/test') RETURNING id)
        INSERT INTO system_webhook_deliveries(hook_id,payload,available_at)
        SELECT id,'{}',now()+interval '1 day' FROM hook");
    let hold: Value = serde_json::from_slice(&checked(&mut freeze())).unwrap();
    let id = hold["checkpoint"].as_str().unwrap();
    assert_eq!(hold["queues"]["running_jobs"], 1);
    assert_eq!(hold["queues"]["system_hooks"], 1);
    assert_eq!(hold["queues"]["due_schedules"], 1);
    let check_frozen = |db: &Postgres| {
        let phase = worker_phase(db);
        assert_eq!(phase["phase"], "frozen");
        assert_eq!(phase["checkpoint"], id);
        assert_eq!(phase["workers_paused"], true);
        assert!(!phase.to_string().contains(ORIGIN));
    };
    check_frozen(&db);
    let verify = || {
        let mut command = cutover(&db, root);
        command.args(["verify", "--checkpoint", id]);
        command
    };
    let stopped = || {
        expect_failure(
            db.forge()
                .args(["serve", "--repos"])
                .arg(root.join("repos")),
            "cutover is frozen",
        );
        expect_failure(
            db.forge().args(["create-user", "intruder"]),
            "cutover is frozen",
        );
    };
    stopped();
    let file = root.join("repos").join("unexpected");
    fs::write(&file, b"drift").unwrap();
    expect_failure(&mut verify(), "watermarks changed");
    fs::remove_file(file).unwrap();
    for _ in 0..2 {
        let (listener, base) = validation_listener(&db, root, id);
        assert_eq!(worker_phase(&db)["phase"], "validate");
        let monitor = "/api/v4/admin/worker_status";
        assert_eq!(request(&base, monitor, &[]).0, 401);
        assert_eq!(request(&base, monitor, &["-H", &outsider]).0, 403);
        assert_eq!(request(&base, monitor, &["-H", &revoked]).0, 401);
        assert_eq!(
            request(&base, monitor, &["-H", &owner, "--json", "{}"]).0,
            405
        );
        let (code, body) = request(&base, monitor, &["-H", &owner]);
        assert_eq!(code, 200);
        let held: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(held["phase"], "validate");
        assert_eq!(held["workers_paused"], true);
        assert_eq!(held["checkpoint"], id);
        assert_eq!(held["active_transfers"], 0);
        assert_eq!(held["queues"]["system_webhook"]["depth"], 1);
        assert_eq!(held["queues"]["schedule"]["depth"], 1);
        assert_eq!(held["queues"]["ci"]["running"], 1);
        assert!(
            held["queues"]
                .as_object()
                .unwrap()
                .values()
                .all(|q| q["state"] == "paused" && q["last_success_unix_seconds"].is_null())
        );
        assert!(!body.contains("http") && !body.contains("owner"));
        let (status, body) = request(&base, &project_path, &["-H", &owner]);
        assert_eq!(status, 200);
        assert!(body.contains("https://rehearsal.example.invalid/owner/hold.git"));
        assert_eq!(request(&base, &project_path, &["-H", &outsider]).0, 404);
        assert_eq!(request(&base, "/api/v4/user", &["-H", &revoked]).0, 401);
        std::thread::scope(|scope| {
            for path in [
                "/users/sign_in",
                "/api/v4/projects",
                "/api/graphql",
                "/owner/hold.git/git-receive-pack",
                "/owner/hold.git/info/lfs/objects/batch",
                "/api/v4/jobs/request",
                "/api/v4/jobs/1",
                "/v2/hold/blobs/uploads/",
                "/api/v4/projects/1/uploads",
                "/api/v4/projects/1/export",
                "/api/v4/projects/1/packages/generic/demo/1/file",
            ] {
                let base = &base;
                let owner = &owner;
                scope.spawn(move || {
                    assert!(request(base, path, &["-H", owner, "--json", "{}"]).0 >= 400)
                });
            }
        });
        let write = Command::new("psql")
            .args([
                "-Xq",
                "-v",
                "ON_ERROR_STOP=1",
                db.dsn.as_str(),
                "-c",
                "UPDATE public.projects SET path='changed'",
            ])
            .output()
            .unwrap();
        assert!(!write.status.success());
        assert!(String::from_utf8_lossy(&write.stderr).contains("cutover is frozen"));
        drop(listener);
        let check: Value = serde_json::from_slice(&checked(&mut verify())).unwrap();
        assert_eq!(check["watermarks"], hold["watermarks"]);
    }
    let (restored, target) = restore_frozen(&db, root);
    assert_eq!(redirects(&target), callback);
    {
        let (_listener, base) = validation_listener(&target, restored.path(), id);
        let (_proxy, tls) = super::https(restored.path(), &base);
        let cert = restored.path().join("cert.pem");
        let port = tls.strip_prefix("https://127.0.0.1:").unwrap();
        // Pin both the address and certificate without changing public DNS.
        let route = format!("rehearsal.example.invalid:443:127.0.0.1:{port}");
        let read = |header: &str| {
            request(
                ORIGIN,
                &project_path,
                &[
                    "--connect-to",
                    &route,
                    "--cacert",
                    cert.to_str().unwrap(),
                    "-H",
                    header,
                ],
            )
        };
        let (status, body) = read(&owner);
        assert_eq!(status, 200);
        let project: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(project["web_url"], format!("{ORIGIN}/owner/hold"));
        assert_eq!(
            project["http_url_to_repo"],
            format!("{ORIGIN}/owner/hold.git")
        );
        assert_eq!(read(&outsider).0, 404);
        assert_eq!(read(&revoked).0, 401);
    }
    let verified: Value =
        serde_json::from_slice(&checked(cutover(&target, restored.path()).args([
            "verify",
            "--checkpoint",
            id,
        ])))
        .unwrap();
    assert_eq!(verified["watermarks"], hold["watermarks"]);
    check_frozen(&target);
    let resume = |user: &str, origin: &str| {
        let mut command = cutover(&target, restored.path());
        command.args([
            "resume",
            "--checkpoint",
            id,
            "--owner",
            user,
            "--public-url",
            origin,
            "--edge-verified",
        ]);
        command
    };
    // PostgreSQL may still hold this command's lease after the CLI exits.
    // Observe its release before issuing the next exclusive command.
    let wait_for_resume = |checkpoint: Option<&str>| {
        wait_for(10, "resume to release its lease", || {
            let status = worker_phase(&target);
            assert_eq!(status.get("checkpoint"), Some(&json!(checkpoint)));
            if status["phase"] == "resume" {
                assert_eq!(status["workers_paused"], true);
                return None;
            }
            assert_eq!(
                status["phase"],
                if checkpoint.is_some() {
                    "frozen"
                } else {
                    "stopped"
                }
            );
            assert_eq!(status["workers_paused"], checkpoint.is_some());
            Some(())
        });
    };
    let reject_resume = |command: &mut Command, reason: &str| {
        expect_failure(command, reason);
        wait_for_resume(Some(id));
    };
    reject_resume(&mut resume("owner", ORIGIN), "source isolation");
    reject_resume(
        resume("outsider", ORIGIN).arg("--source-isolated"),
        "active instance administrator",
    );
    reject_resume(
        resume("owner", ORIGIN).arg("--source-isolated"),
        "require --receipts",
    );
    reject_resume(
        resume("owner", "https://different.example.invalid").arg("--source-isolated"),
        "public origin differs",
    );
    let report = effects(&target, restored.path(), id);
    let receipts = root.join("receipts.json");
    fs::write(&receipts, serde_json::to_vec(&report).unwrap()).unwrap();
    checked(
        resume("owner", ORIGIN)
            .args(["--source-isolated", "--receipts"])
            .arg(receipts),
    );
    wait_for_resume(None);
    expect_failure(
        resume("owner", ORIGIN).arg("--source-isolated"),
        "no frozen checkpoint",
    );
    wait_for_resume(None);
    check_frozen(&db);
    checked(target.forge().args(["create-user", "target-only"]));
    stopped();
    assert_eq!(
        sql(
            &db,
            "SELECT count(*) FROM accounts WHERE username='target-only'"
        ),
        "0"
    );
    checked(&mut verify());
}

fn effects(db: &Postgres, root: &Path, id: &str) -> Value {
    let output = checked(cutover(db, root).args(["effects", "--checkpoint", id]));
    let mut report: Value = serde_json::from_slice(&output).unwrap();
    for effect in report["effects"].as_array_mut().unwrap() {
        let outcome = match effect["state"].as_str().unwrap() {
            "scheduled" | "retry" => "release",
            "in_flight" => "accounted",
            "uncertain" => "accepted",
            "delivered" | "failed" => continue,
            unknown => panic!("unexpected state {unknown}"),
        };
        effect["receiver"] = serde_json::json!({
            "source_id":effect["source_id"],"queue_id":effect["queue_id"],"destination":effect["destination"],
            "part":effect["part"],"payload_sha256":effect["payload_sha256"],"outcome":outcome,
        });
    }
    report
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn equal_count_receipt_swap_blocks_resume_and_lost_ack_does_not_repeat() {
    use super::super::webhook_queue::{Receipt, queue_state};
    use sha2::{Digest, Sha256};
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();
    let db = Postgres::start(root);
    let owner = account(&db, root, "owner");
    checked(db.forge().args(["grant-instance-admin", "owner"]));
    let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    listener.set_nonblocking(true).unwrap();
    let local = format!("http://{}", listener.local_addr().unwrap());
    let start = |db: &Postgres, root: &Path| {
        let mut command = db.forge();
        command
            .env("FORGE_WEBHOOK_LOCAL_ORIGINS", &local)
            .env("FORGE_PUBLIC_URL", ORIGIN)
            .env("FORGE_SENDMAIL", "/bin/false");
        serve(command, root)
    };
    let (app, base) = start(&db, root);
    let project = post(
        &base,
        "/api/v4/projects",
        &owner,
        json!({"name":"hold","initialize_with_readme":true}),
    );
    let path = format!("/api/v4/projects/{}", project["id"]);
    post(
        &base,
        &format!("{path}/hooks"),
        &owner,
        json!({
            "url":format!("{local}/hooks"),"issues_events":true,"push_events":false,
        }),
    );
    let send = |base: &str, title: &str| {
        post(
            base,
            &format!("{path}/issues"),
            &owner,
            json!({"title":title}),
        );
        Receipt::receive(&listener)
    };
    let mut failed = send(&base, "First private title");
    failed.respond("503 Service Unavailable");
    wait_for(15, "the rejected effect", || {
        (queue_state(&db) == "0|1").then_some(())
    });
    let accepted = send(&base, "Second private title");
    let key = accepted.headers["webhook-id"].clone();
    let digest = format!("{:x}", Sha256::digest(&accepted.body));
    drop(app);
    drop(accepted);
    assert_eq!(queue_state(&db), "1|1");
    let pending=sql(&db,"INSERT INTO pipeline_webhook_deliveries(hook_id,event_id,payload,event_type)
       SELECT hook_id,gen_random_uuid(),jsonb_set(payload,'{object_attributes,title}','\"Pending private title\"'),event_type
       FROM pipeline_webhook_deliveries RETURNING event_id");
    sql(&db,"INSERT INTO notification_deliveries(project_id,issue_iid,author,username,event,mentioned,revision,next_attempt)
       SELECT id,1,'owner','owner','new_issue',false,now(),now()+interval '1 day' FROM public.forge_projects WHERE name='hold'");
    let freeze = |db: &Postgres, root: &Path| {
        let result = checked(cutover(db, root).args([
            "freeze",
            "--public-url",
            ORIGIN,
            "--external-fences-confirmed",
        ]));
        serde_json::from_slice::<Value>(&result).unwrap()["checkpoint"]
            .as_str()
            .unwrap()
            .to_owned()
    };
    // Take the receiver observation on the source, then recover into a
    // different cluster. Only this copy may release confirmed pending work.
    let id = freeze(&db, root);
    let report = effects(&db, root, &id);
    let source = db;
    let (restored, db) = restore_frozen(&source, root);
    let root = restored.path();
    assert_eq!(effects(&db, root, &id), report);
    let file = root.join("receipts.json");
    let resume = |id: &str, report: &Value, denied: bool| {
        fs::write(&file, serde_json::to_vec(report).unwrap()).unwrap();
        let mut command = cutover(&db, root);
        command
            .args([
                "resume",
                "--checkpoint",
                id,
                "--owner",
                "owner",
                "--public-url",
                ORIGIN,
                "--source-isolated",
                "--edge-verified",
                "--receipts",
            ])
            .arg(&file);
        if denied {
            expect_failure(&mut command, "receiver receipt identity or digest mismatch");
        } else {
            checked(&mut command);
        }
    };

    let raw = report.to_string();
    for private in [&local[..], "private title", "owner", "/hooks"] {
        assert!(!raw.contains(private));
    }
    let records = report["effects"].as_array().unwrap();
    let index = |event: &str| {
        records
            .iter()
            .position(|e| e["source_id"] == event)
            .unwrap()
    };
    let a = index(&key);
    let b = index(&pending);
    assert_eq!(records[a]["state"], "uncertain");
    assert_eq!(records[a]["payload_sha256"], digest);
    assert_eq!(records[b]["state"], "scheduled");
    assert!(
        records
            .iter()
            .any(|e| e["state"] == "failed" && e["receipt"] == "503")
    );
    assert!(
        records
            .iter()
            .any(|e| e["destination"] == "mail" && e["state"] == "scheduled")
    );
    let mut swapped = report.clone();
    swapped["effects"][a]["receiver"]["payload_sha256"] = records[b]["payload_sha256"].clone();
    swapped["effects"][b]["receiver"]["payload_sha256"] = records[a]["payload_sha256"].clone();
    resume(&id, &swapped, true);
    assert_eq!(queue_state(&db), "2|1");
    resume(&id, &report, false);
    assert_eq!(queue_state(&db), "1|1");
    let (app, base) = start(&db, root);
    let mut sent = Receipt::receive(&listener);
    assert_eq!(sent.headers["webhook-id"], pending);
    assert!(String::from_utf8_lossy(&sent.body).contains("Pending private title"));
    sent.respond("200 OK");
    wait_for(15, "the remaining accepted effect", || {
        (queue_state(&db) == "0|2").then_some(())
    });
    let (code, body) = request(&base, "/api/v4/admin/worker_status", &["-H", &owner]);
    assert_eq!(code, 200);
    let status: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(status["workers_paused"], false);
    assert_eq!(status["queues"]["webhook"]["uncertain"], 0);
    assert_eq!(status["queues"]["webhook"]["depth"], 0);
    assert_eq!(status["queues"]["webhook"]["terminal_failures"], 1);
    assert_eq!(status["queues"]["mail"]["depth"], 1);
    assert_eq!(status["queues"]["mail"]["uncertain"], 0);
    assert!(!body.contains("private title") && !body.contains(&key) && !body.contains(&pending));
    drop(app);
    let next_id = freeze(&db, root);
    let second_report = effects(&db, root, &next_id);
    let delivered = second_report["effects"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|e| e["state"] == "delivered")
        .collect::<Vec<_>>();
    assert_eq!(delivered.len(), 2);
    assert!(delivered.iter().any(|e| e["source_id"] == pending
        && e["payload_sha256"] == format!("{:x}", Sha256::digest(&sent.body))));
    assert!(
        delivered
            .iter()
            .any(|e| e["source_id"] == key && e["receipt"] == "accepted")
    );
    resume(&next_id, &second_report, false);
    let (_app, base) = start(&db, root);
    let mut fresh = send(&base, "A new request");
    assert_ne!(fresh.headers["webhook-id"], key);
    assert_ne!(fresh.headers["webhook-id"], pending);
    assert!(String::from_utf8_lossy(&fresh.body).contains("A new request"));
    fresh.respond("200 OK");
    assert_eq!(worker_phase(&source)["phase"], "frozen");
    assert_eq!(queue_state(&source), "2|1");
    assert_eq!(effects(&source, temp.path(), &id), report);
}
