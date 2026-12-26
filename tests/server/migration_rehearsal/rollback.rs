//! Replay an isolated project from a killed Forge process into a disposable CE project.
use crate::{
    Postgres, checked,
    deploy_keys::{api, auth_for},
    request, serve, wait_for,
    webhook_queue::{Receipt, queue_state},
};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    env, fs,
    io::Write,
    net::{TcpListener, TcpStream},
    path::Path,
    process::Command,
    time::Instant,
};
use tempfile::NamedTempFile;

const PACKAGE: &str = "/packages/generic/rollback/1.0/proof.txt";

struct Account {
    header: NamedTempFile,
    git_config: NamedTempFile,
    basic: NamedTempFile,
}

impl Account {
    fn new(username: &str, token: &str) -> Self {
        assert!(!token.is_empty() && !token.contains(['\n', '\r']));
        let mut header = NamedTempFile::new().unwrap();
        writeln!(header, "PRIVATE-TOKEN: {token}").unwrap();
        let mut git_config = NamedTempFile::new().unwrap();
        let auth = STANDARD.encode(format!("{username}:{token}"));
        writeln!(
            git_config,
            "[http]\n  extraHeader = Authorization: Basic {auth}"
        )
        .unwrap();
        let mut basic = NamedTempFile::new().unwrap();
        writeln!(basic, "Authorization: Basic {auth}").unwrap();
        Self {
            header,
            git_config,
            basic,
        }
    }

    fn git_client(&self, dir: &Path) -> Command {
        let mut command = Command::new("git");
        command
            .current_dir(dir)
            .env("GIT_CONFIG_GLOBAL", self.git_config.path())
            .env("GIT_CONFIG_NOSYSTEM", "1")
            .env("GIT_TERMINAL_PROMPT", "0")
            .env("NO_PROXY", "127.0.0.1")
            .env("no_proxy", "127.0.0.1");
        command
    }

    fn git(&self, dir: &Path, args: &[&str]) -> String {
        String::from_utf8(checked(self.git_client(dir).args(args))).unwrap()
    }
}

struct Project<'a> {
    base: String,
    account: &'a Account,
    path: String,
    full_name: String,
}

impl<'a> Project<'a> {
    fn create_ce(base: String, account: &'a Account, name: &str) -> Self {
        let options = json!({
            "name":name, "visibility":"private","shared_runners_enabled":false,"auto_devops_enabled":false
        });
        let project = api(
            &base,
            "/api/v4/projects",
            &account.header,
            "POST",
            Some(options),
            201,
        );
        assert_eq!(project["visibility"], "private");
        Self {
            base,
            account,
            path: format!("/api/v4/projects/{}", project["id"].as_i64().unwrap()),
            full_name: project["path_with_namespace"].as_str().unwrap().to_owned(),
        }
    }

    fn freeze(&self, client: &Path) {
        assert_eq!(self.post("/archive", json!({}), 201)["archived"], true);
        self.post("/issues", json!({"title":"late write"}), 403);
        self.post("/pipeline", json!({"ref":"main"}), 403);
        self.package(Some("late write"), 403);
        let push = self
            .account
            .git_client(client)
            .args(["push", &self.git_url(), "HEAD:refs/heads/late"])
            .output()
            .unwrap();
        assert!(!push.status.success(), "archived project accepted a push");
        assert!(!self.refs(client).contains("refs/heads/late"));
    }

    fn checkpoint(&self, root: &Path) -> String {
        assert_eq!(self.get("")["archived"], true);
        for route in [
            "/issues",
            "/merge_requests",
            "/pipelines",
            "/packages",
            "/hooks",
        ] {
            assert_eq!(
                self.get(route),
                json!([]),
                "unexpected destination state at {route}"
            );
        }
        self.refs(root)
    }

    fn git_url(&self) -> String {
        format!("{}/{}.git", self.base, self.full_name)
    }

    fn get(&self, path: &str) -> Value {
        api(
            &self.base,
            &format!("{}{path}", self.path),
            &self.account.header,
            "GET",
            None,
            200,
        )
    }

    fn post(&self, path: &str, data: Value, status: u16) -> Value {
        api(
            &self.base,
            &format!("{}{path}", self.path),
            &self.account.header,
            "POST",
            Some(data),
            status,
        )
    }

    fn package(&self, data: Option<&str>, status: u16) -> String {
        let header = format!("@{}", self.account.header.path().display());
        let mut args = vec!["-H", &header];
        if let Some(data) = data {
            args.extend([
                "-X",
                "PUT",
                "-H",
                "Content-Type: application/octet-stream",
                "--data-binary",
                data,
            ]);
        }
        let (actual, body) = request(&self.base, &format!("{}{PACKAGE}", self.path), &args);
        assert_eq!(actual, status);
        body
    }

    fn refs(&self, dir: &Path) -> String {
        self.account.git(
            dir,
            &[
                "ls-remote",
                "--refs",
                &self.git_url(),
                "refs/heads/*",
                "refs/tags/*",
            ],
        )
    }

    fn cancel_pipeline(&self, marker: &str) -> Value {
        let run = self.post(
            "/pipeline",
            json!({
                "ref":"main",
                "variables":[{"key":"QA_REPLAY_ID","value":marker,"variable_type":"env_var"}]
            }),
            201,
        );
        let id = &run["id"];
        let operation = format!("/pipelines/{id}");
        assert_eq!(
            self.post(&format!("{operation}/cancel"), json!({}), 200)["id"],
            *id
        );
        wait_for(30, "CI cancellation", || {
            let jobs = self.get(&format!("{operation}/jobs"));
            (self.get(&operation)["status"] == "canceled"
                && jobs.as_array().unwrap().len() == 1
                && jobs[0]["status"] == "canceled")
                .then_some(())
        });
        // The variables endpoint requires write access. Verify the journal before the fence.
        let vars = self.get(&format!("/pipelines/{id}/variables"));
        assert_eq!(vars.as_array().unwrap().len(), 1);
        assert_eq!(vars[0]["key"], "QA_REPLAY_ID");
        assert_eq!(vars[0]["value"], marker);
        run["id"].clone()
    }

    fn snapshot(&self, dir: &Path, marker: &str) -> (Value, Value, Value) {
        let mut anonymous = json!({});
        for route in ["", "/issues", "/merge_requests", "/pipelines", PACKAGE] {
            let status = request(&self.base, &format!("{}{route}", self.path), &[]).0;
            anonymous[if route.is_empty() { "/" } else { route }] = json!(status);
            assert!(
                matches!(status, 401 | 403 | 404),
                "anonymous {route} returned {status}"
            );
        }
        for route in ["/issues", "/merge_requests", "/pipelines", "/packages"] {
            assert_eq!(self.get(route).as_array().unwrap().len(), 1, "{route}");
        }
        let issue = self.get("/issues/1");
        let mr = self.get("/merge_requests/1");
        let id = self.get("/pipelines")[0]["id"].clone();
        let pipeline = self.get(&format!("/pipelines/{id}"));
        let jobs = self.get(&format!("/pipelines/{id}/jobs"));
        assert_eq!(jobs.as_array().unwrap().len(), 1);
        let packages = self.get("/packages");
        let files = self.get(&format!("/packages/{}/package_files", packages[0]["id"]));
        assert_eq!(files.as_array().unwrap().len(), 1);
        let data = self.package(None, 200);
        assert_eq!(data, marker);
        let refs = self.refs(dir);
        assert_eq!(refs.lines().count(), 3);
        assert_eq!(
            mr["sha"],
            self.get("/repository/branches/topic")["commit"]["id"]
        );
        assert_eq!(
            pipeline["sha"],
            self.get("/repository/branches/main")["commit"]["id"]
        );
        assert_eq!(pipeline["source"], "api");
        assert_eq!(pipeline["status"], "canceled");
        assert_eq!(jobs[0]["status"], "canceled");
        assert_eq!(issue["title"], marker);
        assert_eq!(mr["title"], marker);
        let ids = json!({
            "project":self.get("")["id"], "issue":issue["id"], "mr":mr["id"],"pipeline":id,
            "job":jobs[0]["id"],"package":packages[0]["id"],"file":files[0]["id"]
        });
        let content = json!({
            "project":self.full_name,"refs":refs,
            "issue":{"iid":issue["iid"],"title":issue["title"],"author":issue["author"]["username"],"state":issue["state"]},
            "mr":{"iid":mr["iid"],"title":mr["title"],"author":mr["author"]["username"],"state":mr["state"],
                "sha":mr["sha"],"source":mr["source_branch"],"target":mr["target_branch"]},
            "pipeline":{"ref":pipeline["ref"],"sha":pipeline["sha"],"actor":pipeline["user"]["username"],
                "status":pipeline["status"],"source":pipeline["source"],
                "job":{"name":jobs[0]["name"],"stage":jobs[0]["stage"],"status":jobs[0]["status"]}},
            "package":{"name":packages[0]["name"],"version":packages[0]["version"],"file":files[0]["file_name"],
                "sha256":format!("{:x}",Sha256::digest(data.as_bytes()))}
        });
        (content, ids, anonymous)
    }
}

#[test]
#[ignore = "requires isolated loopback CE 19.6.2, FORGE_TEST_CE_URL, QA_TOKEN, PostgreSQL, curl and git"]
fn replay_confirmed_writes_after_a_crash() {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path();
    let db = Postgres::start(root);
    let base = url::Url::parse(&env::var("FORGE_TEST_CE_URL").unwrap()).unwrap();
    assert_eq!(base.host_str(), Some("127.0.0.1"));
    assert_eq!(base.scheme(), "http");
    let base = base.origin().ascii_serialization();
    let operator = Account::new("oauth2", &env::var("QA_TOKEN").unwrap());
    let version = api(&base, "/api/v4/version", &operator.header, "GET", None, 200);
    assert_eq!(version["version"], "19.6.2");
    assert_eq!(version["revision"], "1d622aeef06");
    let user = api(&base, "/api/v4/user", &operator.header, "GET", None, 200);
    let username = user["username"].as_str().unwrap();
    let token = checked(db.forge().args(["create-user", username]));
    let owner = Account::new(username, std::str::from_utf8(&token).unwrap().trim());
    let marker = format!("replay-{}", uuid::Uuid::new_v4().simple());
    let ce = Project::create_ce(base, &operator, &marker);
    let result = std::panic::catch_unwind(|| exercise(root, &db, &ce, &owner, &marker));
    let cleanup = request(
        &ce.base,
        &ce.path,
        &[
            "-X",
            "DELETE",
            "-H",
            &format!("@{}", operator.header.path().display()),
        ],
    );
    assert_eq!(cleanup.0, 202, "failed to schedule cleanup of {}", ce.path);
    if let Err(failure) = result {
        std::panic::resume_unwind(failure)
    }
}

// Each switch drops the previous runtime, including any open forwarding connections.
fn client_endpoint() -> (String, impl FnMut(&str)) {
    let edge = TcpListener::bind("127.0.0.1:0").unwrap();
    edge.set_nonblocking(true).unwrap();
    let url = format!("http://{}", edge.local_addr().unwrap());
    let mut active = None;
    (url, move |backend| {
        let target: std::net::SocketAddr =
            backend.strip_prefix("http://").unwrap().parse().unwrap();
        assert!(target.ip().is_loopback());
        drop(active.take());
        let rt = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(1)
            .enable_io()
            .build()
            .unwrap();
        let listener = edge.try_clone().unwrap();
        rt.spawn(async move {
            use tokio::net::{TcpListener, TcpStream};
            let listener = TcpListener::from_std(listener).unwrap();
            while let Ok((mut client, _)) = listener.accept().await {
                tokio::spawn(async move {
                    if let Ok(mut server) = TcpStream::connect(target).await {
                        let _ = tokio::io::copy_bidirectional(&mut client, &mut server).await;
                    }
                });
            }
        });
        active = Some(rt);
    })
}

fn import_checkpoint(db: &Postgres, root: &Path, project: &Value, marker: &str) -> String {
    let command = || {
        let mut command = db.forge();
        command
            .args([
                "import-repository",
                "--owner",
                project["namespace"]["path"].as_str().unwrap(),
                "--name",
                marker,
                "--preserve-source-instance",
                "rollback-ce",
                "--preserve-source-project-id",
                &project["id"].to_string(),
            ])
            .arg("--repos")
            .arg(root.join("repos"));
        command
    };
    let import = || {
        let mut cmd = command();
        cmd.arg("--source").arg(root.join("ce.git"));
        cmd
    };
    let plan: Value = serde_json::from_slice(&checked(import().arg("--dry-run"))).unwrap();
    let snapshot = plan["snapshot_sha256"].as_str().unwrap();
    checked(import().args(["--expect-snapshot", snapshot]));
    checked(command().args(["--verify-target", "--expect-snapshot", snapshot]));
    snapshot.to_owned()
}

fn exercise(root: &Path, db: &Postgres, ce: &Project, owner: &Account, marker: &str) {
    // Only the test controls this disposable project. Client URLs stay fixed across both rollbacks.
    let (endpoint, mut route) = client_endpoint();
    let origin = &ce.base;
    route(origin);
    let ce = Project {
        base: endpoint.clone(),
        account: ce.account,
        path: ce.path.clone(),
        full_name: ce.full_name.clone(),
    };
    let seed = root.join("client");
    fs::create_dir(&seed).unwrap();
    let git = |args: &[&str]| owner.git(&seed, args);
    git(&["init", "-b", "main"]);
    let commit = |message: &str| {
        git(&["add", "."]);
        git(&[
            "-c",
            "user.name=Rollback",
            "-c",
            "user.email=rollback@example.invalid",
            "commit",
            "-m",
            message,
        ]);
    };
    let config = format!(
        r#"workflow:
  rules:
    - if: '$CI_PIPELINE_SOURCE == "api"'
verify:
  tags: [{marker}]
  script: echo verified
"#
    );
    fs::write(seed.join(".gitlab-ci.yml"), config).unwrap();
    commit("API jobs only");
    ce.account.git(&seed, &["push", &ce.git_url(), "main"]);
    ce.freeze(&seed);
    let baseline = ce.checkpoint(root);
    assert_eq!(baseline.lines().count(), 1);
    ce.account
        .git(root, &["clone", "--bare", &ce.git_url(), "ce.git"]);
    let project = ce.get("");
    let snapshot = import_checkpoint(db, root, &project, marker);
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.set_nonblocking(true).unwrap();
    let receiver = format!("http://{}", listener.local_addr().unwrap());
    let start = || {
        let mut command = db.forge();
        command.env("FORGE_WEBHOOK_LOCAL_ORIGINS", &receiver);
        serve(command, root)
    };

    let (canary, canary_base) = start();
    let mut source = Project {
        base: canary_base.clone(),
        account: owner,
        path: ce.path.clone(),
        full_name: ce.full_name.clone(),
    };
    source.freeze(&seed);
    route(&canary_base);
    source.base = endpoint;
    assert_eq!(source.git_url(), ce.git_url());
    let imported = source.get("");
    assert_eq!(imported["id"], project["id"]);
    assert_eq!(
        imported["path_with_namespace"],
        project["path_with_namespace"]
    );
    assert_eq!(imported["visibility"], "private");
    assert_eq!(source.refs(root), baseline);
    let before = Instant::now();
    drop(canary);
    assert!(TcpStream::connect(canary_base.trim_start_matches("http://")).is_err());
    route(origin);
    assert_eq!(ce.get("")["id"], project["id"]);
    assert_eq!(ce.checkpoint(root), baseline);
    assert_eq!(ce.post("/unarchive", json!({}), 201)["archived"], false);
    assert_eq!(ce.refs(root), baseline);
    let before_write = before.elapsed();

    ce.freeze(&seed);
    let (writer, base) = start();
    route(&base);
    assert_eq!(source.get("")["archived"], true);
    assert_eq!(source.post("/unarchive", json!({}), 201)["archived"], false);
    fs::write(seed.join("baseline.txt"), "after cutover").unwrap();
    commit("Advance imported main");
    git(&["push", &source.git_url(), "main"]);
    git(&["checkout", "-b", "topic"]);
    fs::write(seed.join("proof.txt"), marker).unwrap();
    commit("Confirmed change");
    git(&["tag", "proof"]);
    git(&[
        "push",
        "--atomic",
        &source.git_url(),
        "topic",
        "refs/tags/proof",
    ]);
    let confirmed = source.refs(root);
    source.package(Some(marker), 201);
    let pipeline = source.cancel_pipeline(marker);
    let mr = json!({"title":marker,"source_branch":"topic","target_branch":"main"});
    assert_eq!(source.post("/merge_requests", mr.clone(), 201)["iid"], 1);
    source.post(
        "/hooks",
        json!({
            "url":format!("{receiver}/hooks"),"issues_events":true,"push_events":false
        }),
        201,
    );
    let issue = json!({"title":marker});
    assert_eq!(source.post("/issues", issue.clone(), 201)["iid"], 1);
    let first = Receipt::receive(&listener);
    let event: Value = serde_json::from_slice(&first.body).unwrap();
    assert_eq!(event["object_attributes"]["title"], marker);
    assert_eq!(queue_state(db), "1|0");

    // Lose the HTTP acknowledgement after the sink receives the event. Deduplicate by event ID.
    let freeze = Instant::now();
    source.freeze(&seed);
    let stop = Instant::now();
    drop(writer);
    assert!(TcpStream::connect(base.trim_start_matches("http://")).is_err());
    let (reader, base) = start();
    route(&base);
    let mut retry = Receipt::receive(&listener);
    assert_eq!(first.headers["webhook-id"], retry.headers["webhook-id"]);
    assert_eq!(first.body, retry.body);
    retry.respond("200 OK");
    wait_for(15, "the final webhook receipt", || {
        (queue_state(db) == "0|1").then_some(())
    });
    assert_eq!(source.get("")["archived"], true);
    let (expected, source_ids, source_denied) = source.snapshot(root, marker);
    assert_eq!(source_ids["pipeline"], pipeline);
    assert_eq!(expected["refs"], confirmed);
    let data = source.package(None, 200);
    owner.git(root, &["clone", "--bare", &source.git_url(), "replay.git"]);
    let mirror = root.join("replay.git");
    owner.git(&mirror, &["fsck", "--strict"]);
    drop(reader);
    assert!(TcpStream::connect(base.trim_start_matches("http://")).is_err());
    assert_eq!(queue_state(db), "0|1");
    let drain = stop.elapsed();

    route(origin);
    assert_eq!(ce.checkpoint(root), baseline);
    assert_eq!(ce.post("/unarchive", json!({}), 201)["archived"], false);
    ce.account.git(
        &mirror,
        &[
            "push",
            "--atomic",
            &ce.git_url(),
            "refs/heads/main",
            "refs/heads/topic",
            "refs/tags/proof",
        ],
    );
    assert_eq!(ce.refs(root), confirmed);
    ce.package(Some(&data), 201);
    let destination_pipeline = ce.cancel_pipeline(marker);
    assert_eq!(ce.post("/merge_requests", mr, 201)["iid"], 1);
    assert_eq!(ce.post("/issues", issue, 201)["iid"], 1);
    let (observed, target_ids, target_denied) = ce.snapshot(root, marker);
    assert_eq!(target_ids["pipeline"], destination_pipeline);
    assert_eq!(target_ids["project"], source_ids["project"]);
    assert_eq!(observed, expected);
    assert!(matches!(listener.accept(),Err(e) if e.kind()==std::io::ErrorKind::WouldBlock));
    let rto = freeze.elapsed();
    let webhook_id = &first.headers["webhook-id"];
    assert_eq!(first.headers["idempotency-key"], *webhook_id);
    assert_eq!(retry.headers["idempotency-key"], *webhook_id);
    let report = json!({
        "ce":"19.6.2","ce_revision":"1d622aeef06","forge":source_ids,"replayed":target_ids,
        "origin":ce.base,"before_write_ms":before_write.as_millis(),
        "baseline":baseline,"snapshot_sha256":snapshot,"content":observed,
        "freeze_to_verified_ce_ms":rto.as_millis(),"stop_to_export_ms":drain.as_millis(),
        "anonymous_get":{"forge":source_denied,"ce":target_denied},
        "webhook_attempts":2,"webhook_ids":1,"webhook_body_sha256":format!("{:x}",Sha256::digest(&first.body)),
        "queued_after_drain":0,"lost_logical_writes":0
    });
    let digest = format!("{:x}", Sha256::digest(report.to_string()));
    println!(
        "rollback report {}",
        json!({
            "ce":"19.6.2","ce_revision":"1d622aeef06","before_write_ms":before_write.as_millis(),
            "freeze_to_verified_ce_ms":rto.as_millis(),"lost_logical_writes":0,"evidence_sha256":digest
        })
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn runner_pause_and_timeout_can_be_updated_independently() {
    let dir = tempfile::tempdir().unwrap();
    let db = Postgres::start(dir.path());
    let owner = auth_for(&db, "owner");
    let (_app, base) = serve(db.forge(), dir.path());
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"drain"})),
        201,
    );
    let runner = api(
        &base,
        "/api/v4/user/runners",
        &owner,
        "POST",
        Some(json!({
            "runner_type":"project_type","project_id":project["id"],"maximum_timeout":900
        })),
        201,
    );
    let path = format!("/api/v4/runners/{}", runner["id"]);
    let update = |input, status| api(&base, &path, &owner, "PUT", Some(input), status);
    let paused = update(json!({"paused":true}), 200);
    assert_eq!(paused["paused"], true);
    assert_eq!(paused["maximum_timeout"], 900);
    update(json!({"paused":false,"maximum_timeout":599}), 400);
    let unchanged = api(&base, &path, &owner, "GET", None, 200);
    assert_eq!(unchanged["paused"], true);
    assert_eq!(unchanged["maximum_timeout"], 900);
    let timeout = update(json!({"maximum_timeout":null}), 200);
    assert_eq!(timeout["paused"], true);
    assert!(timeout["maximum_timeout"].is_null());
    let resumed = update(json!({"paused":false,"maximum_timeout":1200}), 200);
    assert_eq!(resumed["paused"], false);
    assert_eq!(resumed["maximum_timeout"], 1200);
}

#[path = "rollback/expanded.rs"]
mod expanded;

#[test]
#[ignore = "requires an isolated loopback CE 19.6.2 with two disposable users"]
fn replay_confirmed_writes_after_a_crash_two_projects() {
    expanded::paired();
}

#[test]
#[ignore = "requires PostgreSQL executables, Git and curl"]
fn replay_two_projects_between_disposable_databases() {
    expanded::local();
}
