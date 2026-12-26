//! Two projects share every local IID, branch name, package path and actor.
//! Only private, isolated synthetic fixtures are supported by this replay.
use super::{
    Account, Digest, Instant, Path, Postgres, Project, Receipt, Sha256, TcpListener, TcpStream,
    Value, api, checked, client_endpoint, env, fs, import_checkpoint, json, queue_state, request,
    serve, wait_for,
};
use std::path::PathBuf;

#[path = "ledger.rs"]
mod ledger;
#[path = "operations.rs"]
mod operations;
use ledger::{Kind, Ledger, ORDER, Scope};

struct Fixture {
    scope: Scope,
    name: String,
    seed: PathBuf,
    base_sha: String,
    asset: String,
    sink: PathBuf,
}

struct Client<'a> {
    fixture: &'a Fixture,
    project: Project<'a>,
    backend: &'a str,
    peer: &'a Value,
}

impl Fixture {
    fn seed(root: &Path, db: &Postgres, project: &Project, actor: &str, peer: &Value) -> Self {
        let name = project.full_name.split_once('/').unwrap().1.to_owned();
        let seed = root.join(&name);
        fs::create_dir(&seed).unwrap();
        let git = |args: &[&str]| project.account.git(&seed, args);
        let commit = |subject: &str| {
            git(&["add", "."]);
            git(&[
                "-c",
                "user.name=Replay",
                "-c",
                "user.email=replay@example.invalid",
                "commit",
                "-m",
                subject,
            ]);
        };
        git(&["init", "-b", "main"]);
        fs::write(seed.join("baseline.txt"), &name).unwrap();
        commit("Initial checkpoint");
        let base_sha = git(&["rev-parse", "HEAD"]).trim().to_owned();
        git(&[
            "push",
            "--atomic",
            &project.git_url(),
            "main",
            "HEAD:refs/heads/obsolete",
        ]);
        project.post(
            "/members",
            json!({"user_id":peer["id"],"access_level":20}),
            201,
        );
        project.post("/archive", json!({}), 201);
        project
            .account
            .git(root, &["clone", "--bare", &project.git_url(), "ce.git"]);
        let identity = project.get("");
        import_checkpoint(db, root, &identity, &name);
        fs::rename(root.join("ce.git"), seed.join("checkpoint.git")).unwrap();
        git(&["checkout", "-b", "topic"]);
        let asset = format!("Large fixture {name}\n").repeat(2048);
        let oid = format!("{:x}", Sha256::digest(&asset));
        fs::write(
            seed.join("asset.bin"),
            format!(
                "version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {}\n",
                asset.len()
            ),
        )
        .unwrap();
        fs::write(
            seed.join(".gitattributes"),
            "asset.bin filter=lfs diff=lfs merge=lfs -text\n",
        )
        .unwrap();
        // Keep the transfer under test separate from the Git pointer push.
        git(&["add", "--", "asset.bin", ".gitattributes"]);
        git(&[
            "-c",
            "user.name=Replay",
            "-c",
            "user.email=replay@example.invalid",
            "commit",
            "-m",
            "Fixture asset",
        ]);
        let scope = Scope {
            id: identity["id"].as_i64().unwrap(),
            path: project.full_name.clone(),
            actor: actor.to_owned(),
        };
        Self {
            scope,
            name,
            sink: seed.join("receipt.json"),
            seed,
            base_sha,
            asset,
        }
    }

    fn client<'a>(
        &'a self,
        base: &str,
        backend: &'a str,
        account: &'a Account,
        peer: &'a Value,
    ) -> Client<'a> {
        let project = Project {
            base: base.to_owned(),
            account,
            path: format!("/api/v4/projects/{}", self.scope.id),
            full_name: self.scope.path.clone(),
        };
        let identity = project.get("");
        assert_eq!(identity["id"], self.scope.id);
        assert_eq!(identity["path_with_namespace"], self.scope.path);
        assert_eq!(identity["visibility"], "private");
        assert_eq!(user(base, account)["username"], self.scope.actor);
        Client {
            fixture: self,
            project,
            backend,
            peer,
        }
    }
}

fn user(base: &str, account: &Account) -> Value {
    api(base, "/api/v4/user", &account.header, "GET", None, 200)
}

fn create_user(db: &Postgres, actor: &str) -> Account {
    let output = checked(db.forge().args(["create-user", actor]));
    Account::new(actor, std::str::from_utf8(&output).unwrap().trim())
}

pub(super) fn local() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = create_user(&db, "rollbackowner");
    let peer = create_user(&db, "rollbackpeer");
    let (_app, base) = serve(db.forge(), root.path());
    run(&base, &owner, &peer, false);
}

pub(super) fn paired() {
    let address = env::var("FORGE_TEST_CE_URL").unwrap();
    let url = url::Url::parse(&address).unwrap();
    assert_eq!(url.origin().ascii_serialization(), address);
    assert_eq!(url.host_str(), Some("127.0.0.1"));
    assert_eq!(url.scheme(), "http");
    let owner = Account::new("oauth2", &env::var("QA_TOKEN").unwrap());
    let peer = Account::new("oauth2", &env::var("QA_PEER_TOKEN").unwrap());
    let version = api(&address, "/api/v4/version", &owner.header, "GET", None, 200);
    assert_eq!(version["version"], "19.6.2");
    assert_eq!(version["revision"], "1d622aeef06");
    run(&address, &owner, &peer, true);
}

struct Cleanup<'a>(Vec<Project<'a>>);
impl Drop for Cleanup<'_> {
    fn drop(&mut self) {
        for project in &self.0 {
            let code = request(
                &project.base,
                &project.path,
                &[
                    "-X",
                    "DELETE",
                    "-H",
                    &format!("@{}", project.account.header.path().display()),
                ],
            )
            .0;
            if !std::thread::panicking() {
                assert_eq!(code, 202);
            }
        }
    }
}

fn run(origin: &str, operator: &Account, peer: &Account, ce: bool) {
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();
    let db = Postgres::start(root);
    let username = user(origin, operator)["username"]
        .as_str()
        .unwrap()
        .to_owned();
    let member = user(origin, peer);
    assert_ne!(member["username"], username);
    let owner = create_user(&db, &username);
    let viewer = create_user(&db, member["username"].as_str().unwrap());
    let mut cleanup = Cleanup(vec![]);
    let mut fixtures = vec![];
    for _ in 0..2 {
        let name = format!("rollback-{}", uuid::Uuid::new_v4().simple());
        let project = if ce {
            Project::create_ce(origin.to_owned(), operator, &name)
        } else {
            let row = api(
                origin,
                "/api/v4/projects",
                &operator.header,
                "POST",
                Some(json!({"name":name,"visibility":"private"})),
                201,
            );
            Project {
                account: operator,
                base: origin.to_owned(),
                path: format!("/api/v4/projects/{}", row["id"]),
                full_name: row["path_with_namespace"].as_str().unwrap().to_owned(),
            }
        };
        cleanup.0.push(project);
        fixtures.push(Fixture::seed(
            root,
            &db,
            cleanup.0.last().unwrap(),
            &username,
            &member,
        ));
    }
    let scopes = fixtures
        .iter()
        .map(|fixture| fixture.scope.clone())
        .collect::<Vec<_>>();
    let (endpoint, mut route) = client_endpoint();
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.set_nonblocking(true).unwrap();
    let receiver = format!("http://{}", listener.local_addr().unwrap());
    let start = || {
        let mut command = db.forge();
        command
            .env("FORGE_WEBHOOK_LOCAL_ORIGINS", &receiver)
            .env("FORGE_SENDMAIL", "/bin/false");
        serve(command, root)
    };
    let (canary, base) = start();
    let source_member = user(&base, &viewer);
    for fixture in &fixtures {
        let client = fixture.client(&base, &base, &owner, &source_member);
        client.project.post(
            "/members",
            json!({"user_id":source_member["id"],"access_level":20}),
            201,
        );
        client.project.post(
            "/hooks",
            json!({"url":format!("{receiver}/hooks"),"issues_events":true,"push_events":false}),
            201,
        );
        client.project.post("/archive", json!({}), 201);
    }
    route(&base);
    for fixture in &fixtures {
        let canary = fixture.client(&endpoint, &base, &owner, &source_member);
        assert_eq!(canary.project.get("")["archived"], true);
        assert_eq!(canary.read(Kind::DeleteBranch), fixture.base_sha);
        assert_eq!(canary.read(Kind::Grant)["level"], 20);
    }
    let before = Instant::now();
    drop(canary);
    route(origin);
    for fixture in &fixtures {
        let restored = fixture.client(&endpoint, origin, operator, &member);
        assert_eq!(restored.read(Kind::DeleteBranch), fixture.base_sha);
        assert_eq!(restored.read(Kind::Grant)["level"], 20);
        assert_eq!(
            restored.project.post("/unarchive", json!({}), 201)["archived"],
            false
        );
        restored.project.post("/archive", json!({}), 201);
    }
    let before_ms = before.elapsed().as_millis();
    let (writer, base) = start();
    route(&base);
    let mut ledger = Ledger::new();
    let mut lost = None;
    for (index, fixture) in fixtures.iter().enumerate() {
        let client = fixture.client(&endpoint, &base, &owner, &source_member);
        client.project.post("/unarchive", json!({}), 201);
        for kind in ORDER {
            let prior = client.read(kind);
            let lose = index == 1 && kind == Kind::Issue;
            if kind == Kind::Delivery {
                let mut receipt = Receipt::receive(&listener);
                let body: Value = serde_json::from_slice(&receipt.body).unwrap();
                assert_eq!(body["project"]["id"], fixture.scope.id);
                assert_eq!(body["object_attributes"]["title"], fixture.name);
                assert_eq!(body["user"]["username"], username);
                assert_eq!(
                    receipt.headers["idempotency-key"],
                    receipt.headers["webhook-id"]
                );
                let saved = json!({"id":receipt.headers["webhook-id"],"digest":format!("{:x}",Sha256::digest(&receipt.body))});
                fs::write(&fixture.sink, saved.to_string()).unwrap();
                if index == 0 {
                    receipt.respond("200 OK");
                    wait_for(15, "the first webhook acknowledgement", || {
                        (queue_state(&db) == "0|1").then_some(())
                    });
                } else {
                    lost = Some(receipt);
                }
            } else {
                client.write(kind, lose);
            }
            ledger.record(&fixture.scope, kind, prior, client.read(kind), lose);
        }
    }
    let freeze = Instant::now();
    drop(writer);
    drop(lost);
    assert!(TcpStream::connect(base.trim_start_matches("http://")).is_err());
    assert_eq!(queue_state(&db), "1|1");
    let records = ledger.read(&scopes).unwrap();
    route(origin);
    let clients = fixtures
        .iter()
        .map(|fixture| fixture.client(&endpoint, origin, operator, &member))
        .collect::<Vec<_>>();
    let preflight = || {
        records
            .iter()
            .map(|record| {
                let client = &clients[record.ordinal / ORDER.len()];
                record.missing(&client.read(record.kind)).unwrap()
            })
            .collect::<Vec<_>>()
    };
    let missing = preflight();
    for client in &clients {
        assert_eq!(client.project.get("")["archived"], true);
        client.project.post("/unarchive", json!({}), 201);
    }
    for (record, apply) in records.iter().zip(missing) {
        let client = &clients[record.ordinal / ORDER.len()];
        if apply {
            assert!(record.missing(&client.read(record.kind)).unwrap());
            client.write(record.kind, false);
        }
        assert_eq!(client.read(record.kind), record.after);
    }
    // A second pass must produce an empty plan, including both sink receipts.
    assert!(!preflight().contains(&true));
    assert!(matches!(listener.accept(),Err(e) if e.kind()==std::io::ErrorKind::WouldBlock));
    for client in &clients {
        api(
            &endpoint,
            &client.project.path,
            &peer.header,
            "GET",
            None,
            200,
        );
        let issue = client
            .project
            .post("/issues", json!({"title":"After recovery"}), 201);
        assert_eq!(issue["iid"], 2);
        assert_eq!(client.project.get("/issues/2")["title"], "After recovery");
    }
    let report = json!({"ce":if ce{"19.6.2"}else{"local"},"ce_revision":if ce{"1d622aeef06"}else{"local"},
        "before_write_ms":before_ms,"freeze_to_verified_ce_ms":freeze.elapsed().as_millis(),
        "lost_logical_writes":0,"effects":records.len(),"ledger_sha256":ledger.digest()});
    println!("rollback report {report}");
}
