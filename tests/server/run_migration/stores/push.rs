//! One push to the imported project. Only the coordinator protocol is simulated.
//! No executor runs the YAML, and the sole receiver is a disposable loopback socket.
use super::*;
use crate::{
    request_bytes,
    webhook_queue::{Receipt, queue_state},
};
use std::{
    io::{Cursor, Write},
    net::{TcpListener, TcpStream},
};
use zip::{ZipWriter, write::SimpleFileOptions};

const PROJECT: &str = "/api/v4/projects/42";
const CONFIG: &str = r#"
include:
  - local: /jobs.yml
workflow:
  rules:
    - if: '$CI_PIPELINE_SOURCE == "push"'
stages: [build, test, deploy]
"#;
const JOBS: &str = r#"
producer:
  stage: build
  tags: [rehearsal]
  script: echo synthetic > proof.txt
  artifacts:
    paths: [proof.txt]
consumer:
  stage: test
  tags: [rehearsal]
  needs:
    - job: producer
      artifacts: true
  script: cat proof.txt
stop:
  stage: deploy
  tags: [rehearsal]
  script: echo stop
untagged:
  stage: deploy
  script: echo untagged
scheduled:
  rules:
    - if: '$CI_PIPELINE_SOURCE == "schedule"'
  script: echo scheduled
"#;

fn push(alice: &GitAccount, root: &Path, base: &str) -> String {
    let remote = format!("{base}/alice/demo.git");
    checked(
        alice
            .git(root)
            .args(["clone", "-q", "-b", "main", &remote, "author"]),
    );
    let work = root.join("author");
    fs::write(work.join(".gitlab-ci.yml"), CONFIG).unwrap();
    fs::write(work.join("jobs.yml"), JOBS).unwrap();
    checked(alice.git(&work).args(["add", ".gitlab-ci.yml", "jobs.yml"]));
    checked(
        alice
            .git(&work)
            .args(["commit", "-qm", "Post-migration proof"]),
    );
    let sha = checked(alice.git(&work).args(["rev-parse", "HEAD"]));
    checked(
        alice
            .git(&work)
            .args(["push", "origin", "HEAD:refs/heads/main"]),
    );
    String::from_utf8(sha).unwrap().trim().to_owned()
}

fn register(api: Api<'_>, project: &Value, tag: &str) -> Value {
    let runner = api.post(
        "/api/v4/user/runners",
        json!({
            "runner_type":"project_type", "project_id":project, "tag_list":[tag],
            "run_untagged":false, "access_level":"ref_protected"
        }),
    );
    let details = api.get(&format!("/api/v4/runners/{}", runner["id"]));
    assert_eq!(details["tag_list"], json!([tag]));
    assert_eq!(details["run_untagged"], false);
    assert_eq!(details["access_level"], "ref_protected");
    runner
}

// Keep credentials in the disposable directory, out of curl's arguments and diagnostics.
fn coordinator(
    base: &str,
    root: &Path,
    method: &str,
    path: &str,
    data: Value,
    expected: u16,
) -> Value {
    let path_body = root.join("coordinator.json");
    fs::write(&path_body, data.to_string()).unwrap();
    let (status, body) = request(
        base,
        path,
        &["-X", method, "--json", &format!("@{}", path_body.display())],
    );
    assert_eq!(status, expected, "{method} {path}");
    if expected == 201 {
        serde_json::from_str(&body).unwrap()
    } else {
        Value::Null
    }
}

fn claim(base: &str, root: &Path, runner: &Value, expected: u16) -> Value {
    coordinator(
        base,
        root,
        "POST",
        "/api/v4/jobs/request",
        json!({
            "token":runner["token"], "system_id":format!("s_lab_{}", runner["id"]),
            "info":{"name":"gitlab-runner","version":"19.6.0","executor":"shell",
                "architecture":"amd64","platform":"linux"}
        }),
        expected,
    )
}

fn finish(base: &str, root: &Path, job: &Value) {
    coordinator(
        base,
        root,
        "PUT",
        &format!("/api/v4/jobs/{}", job["id"]),
        json!({"token":job["token"],"state":"success"}),
        200,
    );
}

fn job_header(root: &Path, job: &Value) -> String {
    let path = root.join(format!("{}.header", job["id"]));
    fs::write(
        &path,
        format!("JOB-TOKEN: {}\n", job["token"].as_str().unwrap()),
    )
    .unwrap();
    format!("@{}", path.display())
}

fn checkout(root: &Path, base: &str, job: &Value, sha: &str) {
    let info = &job["git_info"];
    assert_eq!(info["sha"], sha);
    assert_eq!(info["ref"], "main");
    let url = url::Url::parse(info["repo_url"].as_str().unwrap()).unwrap();
    assert_eq!(url.origin().ascii_serialization(), base);
    assert_eq!(url.path(), "/alice/demo.git");
    assert_eq!(url.username(), "gitlab-ci-token");
    assert!(url.password() == job["token"].as_str());
    let account = GitAccount::with_token(root, base, url.username(), url.password().unwrap());
    // The local clone config must not persist the credential from the advertised URL.
    checked(account.git(root).args([
        "clone",
        "-q",
        "--no-checkout",
        &format!("{base}{}", url.path()),
        "checkout",
    ]));
    let work = root.join("checkout");
    checked(account.git(&work).args(["checkout", "-q", "--detach", sha]));
    assert_eq!(fs::read_to_string(work.join("jobs.yml")).unwrap(), JOBS);
    let variable = job["variables"]
        .as_array()
        .unwrap()
        .iter()
        .find(|v| v["key"] == "MIGRATION_LAB")
        .unwrap();
    assert_eq!(variable["masked"], true);
    assert!(variable["value"] == "synthetic-only");
}

fn resume_trace(api: Api<'_>, job: &Value, auth: &str) {
    let path = format!("/api/v4/jobs/{}/trace", job["id"]);
    let read = || {
        api.expect(
            "GET",
            &format!("{PROJECT}/jobs/{}/trace", job["id"]),
            None,
            200,
        )
    };
    let patch = |range: &str, text: &str| {
        request(
            api.base,
            &path,
            &[
                "-X",
                "PATCH",
                "--header",
                auth,
                "--header",
                range,
                "--data-binary",
                text,
            ],
        )
        .0
    };
    assert_eq!(patch("Content-Range: 0-5", "start\n"), 202);
    // Drop a partially sent request, then retry from the last acknowledged byte.
    let address = api.base.strip_prefix("http://").unwrap();
    let mut socket = TcpStream::connect(address).unwrap();
    write!(socket, "PATCH {path} HTTP/1.1\r\nHost: {address}\r\nJOB-TOKEN: {}\r\nContent-Range: 6-14\r\nContent-Length: 9\r\n\r\n[MA", job["token"].as_str().unwrap()).unwrap();
    drop(socket);
    assert_eq!(read(), "start\n");
    assert_eq!(patch("Content-Range: 6-14", "[MASKED]\n"), 202);
    assert_eq!(read(), "start\n[MASKED]\n");
}

fn upload(root: &Path, base: &str, path: &str, auth: &str) -> String {
    let mut writer = ZipWriter::new(Cursor::new(Vec::new()));
    writer
        .start_file("proof.txt", SimpleFileOptions::default())
        .unwrap();
    writer.write_all(b"synthetic\n").unwrap();
    let contents = writer.finish().unwrap().into_inner();
    let archive = root.join("artifacts.zip");
    fs::write(&archive, &contents).unwrap();
    let file = format!("file=@{}", archive.display());
    assert_eq!(
        request(
            base,
            &format!("{path}?artifact_type=archive&artifact_format=zip"),
            &["--header", auth, "--form", &file]
        )
        .0,
        201
    );
    sha256(contents)
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn one_push_after_import_survives_restart_without_delivery_or_job_replay() {
    check_imported_push(false);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn unacknowledged_push_after_import_retries_without_recreating_jobs() {
    check_imported_push(true);
}

fn check_imported_push(interrupt_delivery: bool) {
    let root = tempfile::tempdir().unwrap();
    let source = fixture(root.path());
    let target = Target::with_bob(&source, root.path(), "converted");
    checked(target.command("run.json").args(REVIEW));
    checked(
        target
            .command("verified.json")
            .arg("--verify-only")
            .args(REVIEW),
    );
    assert_eq!(target.report("verified.json")["ready_for_rehearsal"], true);
    let db = &target.db;
    let work = &target.root;
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.set_nonblocking(true).unwrap();
    let origin = format!("http://{}", listener.local_addr().unwrap());
    let start = || {
        let mut command = db.forge();
        command.env("FORGE_WEBHOOK_LOCAL_ORIGINS", &origin);
        serve(command, work)
    };
    let (app, base) = start();
    let token = checked(db.forge().args(["rotate-token", "alice"]));
    let alice =
        GitAccount::with_token(work, &base, "alice", str::from_utf8(&token).unwrap().trim());
    let outsider = GitAccount::create(db, work, &base, "outsider");
    let api = Api::new(&base, &alice);
    assert_eq!(api.get(PROJECT)["visibility"], "private");
    let other = api.post(
        "/api/v4/projects",
        json!({"name":"unrelated","visibility":"private"}),
    );
    let hook = api.post(
        &format!("{PROJECT}/hooks"),
        json!({"url":format!("{origin}/hooks"),"push_events":true}),
    );
    let old = register(api, &json!(42), "rehearsal");
    claim(&base, work, &old, 204);
    let old_url = format!("/api/v4/runners/{}", old["id"]);
    assert_eq!(api.put(&old_url, json!({"paused":true}))["paused"], true);

    let sha = push(&alice, work, &base);
    let first = Receipt::receive(&listener);
    let key = first.headers["webhook-id"].clone();
    assert_eq!(first.headers["idempotency-key"], key);
    let job_ids = || sql(db, "SELECT array_agg(id ORDER BY id) FROM ci_jobs");
    let original_jobs = job_ids();
    let (app, base, mut receipt) = if interrupt_delivery {
        // The receiver saw the full push. Stop the sender before acknowledging it.
        assert_eq!(queue_state(db), "1|0");
        drop(app);
        let (app, base) = start();
        let retry = Receipt::receive(&listener);
        assert_eq!(first.body, retry.body);
        assert_eq!(retry.headers["webhook-id"], key);
        assert_eq!(retry.headers["idempotency-key"], key);
        assert_ne!(
            first.headers["x-gitlab-webhook-uuid"],
            retry.headers["x-gitlab-webhook-uuid"]
        );
        (app, base, retry)
    } else {
        (app, base, first)
    };
    receipt.respond("200 OK");
    assert_eq!(receipt.headers["x-gitlab-event"], "Push Hook");
    let event: Value = serde_json::from_slice(&receipt.body).unwrap();
    assert_eq!(event["ref"], "refs/heads/main");
    assert_eq!(event["project_id"], 42);
    assert_eq!(event["ref_protected"], true);
    assert_eq!(event["after"], sha);
    assert!(!event.to_string().contains("synthetic-only"));
    wait_for(15, "the push delivery", || {
        (queue_state(db) == "0|1").then_some(())
    });
    let api = Api::new(&base, &alice);
    let list = format!("{PROJECT}/pipelines?sha={sha}");
    let pipeline = wait_for(15, "the push pipeline", || {
        let pipelines = api.get(&list);
        pipelines.as_array().unwrap().first().cloned()
    });
    assert_eq!(pipeline["source"], "push");
    assert_eq!(pipeline["sha"], sha);
    let jobs = format!("{PROJECT}/pipelines/{}/jobs", pipeline["id"]);
    assert_eq!(api.get(&jobs).as_array().unwrap().len(), 4);
    claim(&base, work, &old, 204);
    api.expect("DELETE", &old_url, None, 204);
    claim(&base, work, &old, 403);
    let other_runner = register(api, &other["id"], "rehearsal");
    claim(&base, work, &other_runner, 204);
    let wrong = register(api, &json!(42), "wrong");
    claim(&base, work, &wrong, 204);
    let runner = register(api, &json!(42), "rehearsal");
    let producer = claim(&base, work, &runner, 201);
    assert_eq!(producer["job_info"]["name"], "producer");
    assert_eq!(producer["job_info"]["pipeline_id"], pipeline["id"]);
    assert_eq!(producer["job_info"]["project_id"], 42);
    assert_eq!(producer["dependencies"], json!([]));
    claim(&base, work, &runner, 204);
    checkout(work, &base, &producer, &sha);
    let producer_auth = job_header(work, &producer);
    resume_trace(api, &producer, &producer_auth);
    let archive = format!("/api/v4/jobs/{}/artifacts", producer["id"]);
    let digest = upload(work, &base, &archive, &producer_auth);
    finish(&base, work, &producer);

    let consumer = claim(&base, work, &runner, 201);
    assert_eq!(consumer["job_info"]["name"], "consumer");
    assert_eq!(consumer["git_info"]["sha"], sha);
    let dependencies = consumer["dependencies"].as_array().unwrap();
    assert_eq!(dependencies.len(), 1);
    assert_eq!(dependencies[0]["id"], producer["id"]);
    assert!(dependencies[0]["token"] == consumer["token"]);
    let auth = job_header(work, &consumer);
    let download = || request_bytes(&base, &archive, &["--header", &auth]);
    let (code, contents) = download();
    assert_eq!(code, 200);
    assert_eq!(sha256(contents), digest);
    finish(&base, work, &consumer);
    assert_eq!(download().0, 403);

    let stop = claim(&base, work, &runner, 201);
    assert_eq!(stop["job_info"]["name"], "stop");
    claim(&base, work, &runner, 204);
    let pending = api.get(&jobs);
    let untagged = pending
        .as_array()
        .unwrap()
        .iter()
        .find(|j| j["name"] == "untagged")
        .unwrap();
    assert_eq!(untagged["status"], "pending");
    for job in [&stop, untagged] {
        api.expect(
            "POST",
            &format!("{PROJECT}/jobs/{}/cancel", job["id"]),
            None,
            201,
        );
    }
    let trace = format!("{PROJECT}/jobs/{}/trace", producer["id"]);
    let artifact = format!("{PROJECT}/jobs/{}/artifacts", producer["id"]);
    let verify = |base: &str| {
        let api = Api::new(base, &alice);
        let events = api.get(&format!("{PROJECT}/hooks/{}/events", hook["id"]));
        assert_eq!(events.as_array().unwrap().len(), 1);
        assert_eq!(events[0]["response_status"], "200");
        assert_eq!(events[0]["request_headers"]["Idempotency-Key"], key);
        assert_eq!(job_ids(), original_jobs);
        assert_eq!(api.get(&list).as_array().unwrap().len(), 1);
        let all = api.get(&jobs);
        let all = all.as_array().unwrap();
        assert_eq!(all.len(), 4);
        for (name, status) in [
            ("producer", "success"),
            ("consumer", "success"),
            ("stop", "canceled"),
            ("untagged", "canceled"),
        ] {
            assert!(
                all.iter()
                    .any(|j| j["name"] == name && j["status"] == status),
                "{name} {status}"
            );
        }
        assert_eq!(api.expect("GET", &trace, None, 200), "start\n[MASKED]\n");
        let (code, bytes) = request_bytes(base, &artifact, &["--header", &alice.private]);
        assert_eq!(code, 200);
        assert_eq!(sha256(bytes), digest);
        for path in [&jobs, &trace, &artifact] {
            assert_eq!(
                request_bytes(base, path, &["--header", &outsider.private]).0,
                404
            );
        }
        claim(base, work, &runner, 204);
        claim(base, work, &old, 403);
        assert_eq!(
            sql(
                db,
                "SELECT count(*) FROM push_events WHERE actor='alice' AND branch='main'"
            ),
            "1"
        );
        assert_eq!(sql(db, "SELECT count(*) FROM ci_pipelines"), "2");
        assert_eq!(sql(db, "SELECT count(*) FROM ci_jobs"), "5");
        assert_eq!(
            sql(
                db,
                "SELECT status,convert_from(trace,'UTF8') FROM ci_jobs WHERE id=7 AND pipeline_id=5"
            ),
            "success|snapshot"
        );
        assert_eq!(queue_state(db), "0|1");
        assert_eq!(
            listener.accept().unwrap_err().kind(),
            std::io::ErrorKind::WouldBlock
        );
    };
    verify(&base);
    drop(app);
    let (_restarted, new_base) = start();
    verify(&new_base);
}
