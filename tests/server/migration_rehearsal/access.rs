//! Exercise the same private resources before and after independent restore.
//! Only fixed aliases and normalized observations reach the comparator.
use super::{Postgres, checked, project_command, request, sql};
use crate::{
    Api, GitAccount,
    deploy_keys::{git_ssh, keypair, ssh_config_for},
    integration_commands::login,
    request_bytes, serve, serve_with_args, wait_for,
};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeMap,
    fs,
    io::{Cursor, Write},
    path::{Path, PathBuf},
    process::Command,
};

const PROJECT: &str = "/api/v4/projects/93";
const ROUTE: &str = "migration/nested/archive";
const PACKAGE: &str = "/api/v4/projects/93/packages/generic/probe/1.0.0/proof.txt";
const ASSET: &[u8] = b"Private access fixture\n";

fn comparator() -> Command {
    let mut command = Command::new("python3");
    command
        .arg("-B")
        .arg(Path::new(env!("CARGO_MANIFEST_DIR")).join("scripts/compare-effective-access.py"));
    command
}

fn compare(root: &Path, local: bool, pass: bool) -> Value {
    let mut cmd = comparator();
    if local {
        cmd.arg("--local");
    }
    for phase in ["source", "converted", "restored"] {
        let path = root.join(format!("{phase}.json"));
        if path.exists() {
            cmd.arg(format!("--{phase}")).arg(path);
        }
    }
    let output = cmd.output().unwrap();
    let result: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(output.status.success(), pass, "{result}");
    result
}

#[test]
fn rejects_missing_or_increased_access_and_separates_status_drift() {
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();
    let plan: Vec<Value> = serde_json::from_slice(&checked(comparator().arg("--plan"))).unwrap();
    // This is a comparator unit test. No row is used as live CE evidence.
    for phase in ["source", "converted", "restored"] {
        let mut rows: Vec<_> = plan
            .iter()
            .filter(|r| r["phase"] == phase)
            .cloned()
            .collect();
        for row in &mut rows {
            let yes = row["expected"] == "allow";
            let git = matches!(row["transport"].as_str(), Some("ssh" | "git_http"));
            let write = matches!(
                row["action"].as_str(),
                Some(
                    "write"
                        | "protected_tag"
                        | "protected_branch"
                        | "removed_write"
                        | "scoped_write"
                )
            );
            row["status"] = json!(match (yes, git) {
                (true, true) => 0,
                (false, true) => 128,
                (true, false) if row["action"] == "protected_tag" => 201,
                (false, false) if row["action"] == "protected_tag" => 403,
                (true, false) => 200,
                (false, false) => 404,
            });
            row["actual"] = row["expected"].clone();
            let form = match row["transport"].as_str().unwrap() {
                "git_http" | "ssh" => "refs",
                "artifact" | "package" | "lfs" => "bytes",
                "browser" => "dom",
                "web" => "html",
                "graphql" | "rest" => "object",
                _ => panic!("unknown transport"),
            };
            row["representation"] = json!(if yes { form } else { "denied" });
            row["effect"] = json!(match (yes, write) {
                (true, true) => "persisted",
                (false, true) => "unchanged",
                (true, false) => "visible",
                (false, false) => "hidden",
            });
            row["observer"] = if write { json!("owner") } else { Value::Null };
        }
        let doc = json!({"provider":if phase=="source" {"gitlab-foss-19.6.2"} else {"gitcrab"},"observations":rows});
        fs::write(root.join(format!("{phase}.json")), doc.to_string()).unwrap();
    }
    assert_eq!(compare(root, false, true)["candidate_passed"], true);
    let path = root.join("restored.json");
    let pristine: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    let change = |doc: &Value, pass| {
        fs::write(&path, doc.to_string()).unwrap();
        compare(root, false, pass)
    };
    let mut doc = pristine.clone();
    doc["observations"].as_array_mut().unwrap().pop();
    assert_eq!(change(&doc, false)["blockers"][0][4], "missing");
    for (actor, actual, reason) in [
        ("reporter", "deny", "lost_permission"),
        ("outsider", "allow", "extra_permission"),
    ] {
        let mut doc = pristine.clone();
        let row = doc["observations"]
            .as_array_mut()
            .unwrap()
            .iter_mut()
            .find(|r| r["actor"] == actor && r["action"] == "project" && r["transport"] == "rest")
            .unwrap();
        row["actual"] = json!(actual);
        assert_eq!(change(&doc, false)["blockers"][0][4], reason);
    }
    // Only a creation response or a verified protection refusal proves this operation.
    for (actor, status, form, pass) in [
        ("developer", 400, "denied", true),
        ("developer", 401, "denied", false),
        ("developer", 404, "denied", false),
        ("maintainer", 200, "object", false),
        ("maintainer", 204, "empty", false),
    ] {
        let mut doc = pristine.clone();
        let row = doc["observations"]
            .as_array_mut()
            .unwrap()
            .iter_mut()
            .find(|r| r["actor"] == actor && r["action"] == "protected_tag")
            .unwrap();
        row["status"] = json!(status);
        row["representation"] = json!(form);
        let report = change(&doc, pass);
        if pass {
            assert_eq!(report["status_differences"].as_array().unwrap().len(), 1);
        } else {
            assert_eq!(report["blockers"][0][4], "inconclusive_response");
        }
    }
    // A cookie request cannot be reused as a rendered navigation, and
    // empty replies cannot prove visibility of the private object.
    for (transport, form) in [("browser", "html"), ("rest", "empty"), ("lfs", "object")] {
        let mut doc = pristine.clone();
        let row = doc["observations"]
            .as_array_mut()
            .unwrap()
            .iter_mut()
            .find(|r| r["actor"] == "reporter" && r["transport"] == transport)
            .unwrap();
        row["representation"] = json!(form);
        assert_eq!(
            change(&doc, false)["blockers"][0][4],
            "inconclusive_response"
        );
    }
    let mut doc = pristine.clone();
    doc["observations"][0]["status"] = json!(403);
    assert_eq!(
        change(&doc, true)["status_differences"]
            .as_array()
            .unwrap()
            .len(),
        1
    );
    doc["observations"][0]["status"] = json!(500);
    assert_eq!(
        change(&doc, false)["blockers"][0][4],
        "inconclusive_response"
    );
    doc["observations"][0]["secret"] = json!("do-not-echo");
    assert!(!change(&doc, false).to_string().contains("do-not-echo"));
}

struct Fixture {
    accounts: BTreeMap<&'static str, GitAccount>,
    sha: String,
    oid: String,
    archive: Vec<u8>,
    source: PathBuf,
    root: PathBuf,
}

fn replay_members(db: &Postgres, root: &Path) {
    checked(
        project_command(db, "import-project-members")
            .args(["--source-project", "93", "--users"])
            .arg(root.join("users.tsv"))
            .arg("--source")
            .arg(root.join("members.ndjson")),
    );
}

fn setup(db: &Postgres, root: &Path) -> Fixture {
    let source = root.join("source");
    let repos = root.join("repos");
    let (app, base) = serve(db.forge(), root);
    let accounts: BTreeMap<_, _> = [
        "owner",
        "maintainer",
        "developer",
        "reporter",
        "guest",
        "outsider",
        "blocked",
        "operator",
    ]
    .into_iter()
    .map(|name| (name, GitAccount::create(db, root, &base, name)))
    .collect();
    checked(db.forge().args(["grant-instance-admin", "operator"]));
    let api = Api::new(&base, &accounts["owner"]);
    let parent = api.post(
        "/api/v4/groups",
        json!({"name":"Migration","path":"migration"}),
    );
    api.post(
        "/api/v4/groups",
        json!({"name":"Nested","path":"nested","parent_id":parent["id"]}),
    );
    api.post("/api/v4/groups", json!({"name":"Landing","path":"landing"}));
    api.post(
        &format!("/api/v4/groups/{}/members", parent["id"]),
        json!({"username":"reporter","access_level":20}),
    );
    drop(app);
    let oid = format!("{:x}", Sha256::digest(ASSET));
    let cache = root.join("objects");
    let dir = cache.join(&oid[..2]).join(&oid[2..4]);
    fs::create_dir_all(&dir).unwrap();
    fs::write(dir.join(&oid), ASSET).unwrap();
    let git = |path: &Path| accounts["owner"].git(path);
    checked(git(root).args(["init", "-b", "main"]).arg(&source));
    fs::write(
        source.join("asset.bin"),
        format!(
            "version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {}\n",
            ASSET.len()
        ),
    )
    .unwrap();
    checked(git(&source).args(["add", "asset.bin"]));
    checked(git(&source).args(["commit", "-m", "Synthetic access fixture"]));
    let sha = String::from_utf8(checked(git(&source).args(["rev-parse", "HEAD"])))
        .unwrap()
        .trim()
        .to_owned();
    let bundle = root.join("project.bundle");
    checked(
        git(&source)
            .args(["bundle", "create"])
            .arg(&bundle)
            .arg("--all"),
    );
    let import = || {
        let mut cmd = project_command(db, "import-repository");
        cmd.args([
            "--preserve-source-instance",
            "access",
            "--preserve-source-project-id",
            "93",
            "--repos",
        ])
        .arg(&repos)
        .arg("--source")
        .arg(&bundle);
        cmd
    };
    let preview: Value = serde_json::from_slice(&checked(import().arg("--dry-run"))).unwrap();
    checked(import().args([
        "--expect-snapshot",
        preview["snapshot_sha256"].as_str().unwrap(),
    ]));
    checked(
        project_command(db, "import-lfs")
            .arg("--repos")
            .arg(&repos)
            .arg("--source")
            .arg(cache),
    );
    let identities = root.join("users.tsv");
    fs::write(
        &identities,
        "1\towner\n2\tdeveloper\n3\tmaintainer\n4\tguest\n5\toutsider\n",
    )
    .unwrap();
    let member = |id: i64, level: i64| json!({"id":id,"source_id":93,"source_type":"Project","user_id":id,"access_level":level});
    let mut guest = member(4, 10);
    guest["expires_at"] = json!("2099-12-31");
    let mut expired = member(5, 10);
    expired["expires_at"] = json!("2000-01-01");
    fs::write(
        root.join("members.ndjson"),
        format!("{}\n{}\n{guest}\n{expired}\n", member(2, 30), member(3, 40)),
    )
    .unwrap();
    replay_members(db, root);
    let date = "2026-01-02T03:04:05Z";
    let public = json!({"id":41,"iid":1,"project_id":93,"author_id":1,"title":"Public fixture","state":"opened",
        "confidential":false,"created_at":date,"updated_at":date,
        "notes":[{"id":21,"project_id":93,"noteable_id":41,"noteable_type":"Issue","note":"Internal fixture",
            "system":false,"internal":true,"author_id":1,"created_at":date,"updated_at":date}]});
    let private = json!({"id":42,"iid":2,"project_id":93,"author_id":1,"title":"Private fixture","state":"opened",
        "confidential":true,"created_at":date,"updated_at":date});
    let source_file = root.join("issues.ndjson");
    fs::write(&source_file, format!("{public}\n{private}\n")).unwrap();
    checked(
        project_command(db, "import-issues")
            .args([
                "--source-project",
                "93",
                "--include-confidential",
                "--source",
            ])
            .arg(source_file)
            .arg("--users")
            .arg(identities),
    );
    let actor = root.join("accounts.ndjson");
    fs::write(
        &actor,
        json!({"id":1,"username":"old-owner","name":"Source owner","state":"active",
        "user_type":0,"external":false,"verified_primary_email":null})
        .to_string(),
    )
    .unwrap();
    fs::write(root.join("owner.tsv"), "1\towner\n").unwrap();
    checked(
        db.forge()
            .args(["import-accounts", "--source-instance", "access", "--source"])
            .arg(actor)
            .arg("--existing")
            .arg(root.join("owner.tsv")),
    );
    let mut zip = zip::ZipWriter::new(Cursor::new(Vec::new()));
    zip.start_file("proof.txt", zip::write::SimpleFileOptions::default())
        .unwrap();
    zip.write_all(ASSET).unwrap();
    let archive = zip.finish().unwrap().into_inner();
    fs::write(root.join("5.bin"), &archive).unwrap();
    fs::write(root.join("6.bin"), ASSET).unwrap();
    let trace = json!({"id":6,"type":3,"store":1,"filename":"job.log","size":ASSET.len(),
        "sha256":format!("{:x}",Sha256::digest(ASSET)),"accessibility":0,"created_at":date});
    let job = json!({
        "id":7,"ref":"main","tag":false,"name":"access","type":"Ci::Build","when":"on_success",
        "stage":"test","status":"success","retried":false,"user_id":1,"created_at":date,"finished_at":date,
        "stage_index":2,"allow_failure":false,"artifacts":[{"id":5,"type":1,"format":2,"store":1,
            "filename":"proof.zip","size":archive.len(),"sha256":format!("{:x}",Sha256::digest(&archive)),
            "accessibility":0,"created_at":date},trace]});
    let run = json!({"project_id":93,"partition_id":100,"id":5,"iid":17,"source":5,"user_id":1,
        "status":"success","sha":sha,"ref":"main","tag":false,"protected":false,
        "created_at":date,"updated_at":date,"finished_at":date,"jobs":[job]});
    let history = root.join("jobs.ndjson");
    fs::write(&history, run.to_string()).unwrap();
    checked(
        project_command(db, "import-ci-history")
            .args([
                "--source-instance",
                "access",
                "--source-project",
                "93",
                "--preserve-source-ids",
                "--files",
            ])
            .arg(root)
            .arg("--source")
            .arg(history)
            .arg("--repos")
            .arg(&repos),
    );
    let (app, base) = serve(db.forge(), root);
    let owner = Api::new(&base, &accounts["owner"]);
    let id = Api::new(&base, &accounts["blocked"]).get("/api/v4/user")["id"].clone();
    owner.post(
        &format!("{PROJECT}/members"),
        json!({"user_id":id,"access_level":10,"expires_at":"2099-12-31"}),
    );
    Api::new(&base, &accounts["operator"]).expect(
        "POST",
        &format!("/api/v4/users/{id}/block"),
        None,
        201,
    );
    owner.post(
        &format!("{PROJECT}/protected_branches"),
        json!({"name":"locked-*","push_access_level":40,"merge_access_level":40}),
    );
    owner.post(
        &format!("{PROJECT}/protected_tags"),
        json!({"name":"locked-*","create_access_level":40}),
    );
    assert_eq!(
        request(
            &base,
            PACKAGE,
            &[
                "-H",
                &accounts["owner"].private,
                "-X",
                "PUT",
                "--data-binary",
                "package fixture"
            ]
        )
        .0,
        201
    );
    drop(app);
    Fixture {
        accounts,
        sha,
        oid,
        archive,
        source,
        root: root.to_owned(),
    }
}

struct Observations(Vec<Value>);

impl Observations {
    fn record(
        &mut self,
        case: (&str, &str, &str),
        status: i32,
        visible: bool,
        representation: &str,
        persisted: Option<bool>,
    ) {
        let (actor, transport, action) = case;
        let row = self
            .0
            .iter_mut()
            .find(|row| {
                row["actor"] == actor && row["transport"] == transport && row["action"] == action
            })
            .expect("case in the fixed comparison plan");
        assert!(row.get("actual").is_none());
        row["status"] = json!(status);
        row["actual"] = json!(if visible { "allow" } else { "deny" });
        row["representation"] = json!(if visible {
            representation
        } else if status == 200 && transport == "graphql" {
            "masked"
        } else if transport == "web" && matches!(status, 302 | 303) {
            "login"
        } else {
            "denied"
        });
        row["effect"] = json!(match persisted {
            Some(true) => "persisted",
            Some(false) => "unchanged",
            None if visible => "visible",
            None => "hidden",
        });
        row["observer"] = if persisted.is_some() {
            json!("owner")
        } else {
            Value::Null
        };
    }

    fn git(
        &mut self,
        case: (&str, &str, &str),
        cmd: &mut Command,
        sha: &str,
        persisted: impl FnOnce() -> Option<bool>,
    ) {
        let result = cmd.output().unwrap();
        let change = persisted();
        if result.status.success() && change.is_none() {
            assert!(String::from_utf8_lossy(&result.stdout).starts_with(sha));
        } else if !result.status.success() {
            let message = String::from_utf8_lossy(&result.stderr).to_ascii_lowercase();
            assert!(
                [
                    "authentication failed",
                    "403",
                    "not found",
                    "could not read username",
                    "permission denied",
                    "remote rejected",
                    "rejected",
                    "not allowed",
                    "could not read from remote repository"
                ]
                .iter()
                .any(|needle| message.contains(needle)),
                "unexpected Git failure {case:?}"
            );
        }
        self.record(
            case,
            result.status.code().unwrap(),
            result.status.success(),
            "refs",
            change,
        );
    }
}

impl Fixture {
    fn observe(&self, db: &Postgres, dir: &Path, phase: &str) {
        let (app, base) = serve_with_args(db.forge(), dir, &["--ssh-listen", "127.0.0.1:0"]);
        let users = &self.accounts;
        for account in users.values() {
            account.bind_git(&base);
        }
        let owner = Api::new(&base, &users["owner"]);
        let admin = Api::new(&base, &users["operator"]);
        let rows: Vec<Value> =
            serde_json::from_slice(&checked(comparator().args(["--local", "--plan"]))).unwrap();
        let mut observed = Observations(
            rows.into_iter()
                .filter(|row| row["phase"] == phase)
                .collect(),
        );
        let guest = Api::new(&base, &users["guest"]).get("/api/v4/user");
        let grant = owner.get(&format!("{PROJECT}/members/{}", guest["id"]));
        assert_eq!(grant["access_level"], 10);
        assert_eq!(grant["expires_at"], "2099-12-31");
        let expired = "SELECT count(*) FROM gitlab_member_imports WHERE username='outsider'";
        assert_eq!(sql(db, expired), "0");
        let project = owner.get(PROJECT);
        let remote = project["http_url_to_repo"].as_str().unwrap();
        let lfs = format!("/{ROUTE}.git/info/lfs/objects/{}", self.oid);
        let note = owner.get(&format!("{PROJECT}/issues/1/notes"))[0]["id"].clone();
        let note = format!("{PROJECT}/issues/1/notes/{note}");
        let query = json!({"query":format!(r#"{{ project(fullPath:"{ROUTE}") {{ fullPath }} }}"#)})
            .to_string();
        let confidential = format!("{PROJECT}/issues/2");
        for name in [
            "anonymous",
            "outsider",
            "guest",
            "reporter",
            "developer",
            "maintainer",
            "owner",
            "blocked",
        ] {
            let user = users.get(name);
            let auth = user.map_or(Vec::new(), |user| vec!["-H", user.private.as_str()]);
            for (action, path, key, value) in [
                ("project", PROJECT, "id", json!(93)),
                (
                    "confidential_issue",
                    confidential.as_str(),
                    "title",
                    json!("Private fixture"),
                ),
                (
                    "internal_note",
                    note.as_str(),
                    "body",
                    json!("Internal fixture"),
                ),
            ] {
                let (status, body) = request(&base, path, &auth);
                if status == 200 {
                    assert_eq!(serde_json::from_str::<Value>(&body).unwrap()[key], value);
                }
                observed.record(
                    (name, "rest", action),
                    status.into(),
                    status == 200,
                    "object",
                    None,
                );
            }
            let mut graph = auth.clone();
            graph.extend(["--json", &query]);
            let (status, body) = request(&base, "/api/graphql", &graph);
            let visible = if status == 200 {
                let data: Value = serde_json::from_str(&body).unwrap();
                assert!(data["errors"].is_null() && data["data"].get("project").is_some());
                let project = &data["data"]["project"];
                assert!(project.is_null() || project["fullPath"] == ROUTE);
                !project.is_null()
            } else {
                false
            };
            observed.record(
                (name, "graphql", "project"),
                status.into(),
                visible,
                "object",
                None,
            );
            let mut git = user.map_or_else(
                || {
                    let mut cmd = Command::new("git");
                    cmd.current_dir(&self.source)
                        .env("GIT_CONFIG_GLOBAL", "/dev/null")
                        .env("GIT_CONFIG_NOSYSTEM", "1")
                        .env("GIT_TERMINAL_PROMPT", "0");
                    cmd
                },
                |user| user.git(&self.source),
            );
            observed.git(
                (name, "git_http", "repository"),
                git.args(["ls-remote", remote, "refs/heads/main"]),
                &self.sha,
                || None,
            );
            for (transport, path, expected) in [
                ("lfs", lfs.as_str(), ASSET),
                ("package", PACKAGE, b"package fixture".as_slice()),
                (
                    "artifact",
                    "/api/v4/projects/93/jobs/7/artifacts",
                    self.archive.as_slice(),
                ),
            ] {
                let basic = user.map_or(Vec::new(), |user| vec!["-H", user.basic.as_str()]);
                let (status, body) =
                    request_bytes(&base, path, if transport == "lfs" { &basic } else { &auth });
                assert_eq!(body == expected, status == 200, "{transport} {name}");
                observed.record(
                    (name, transport, "download"),
                    status.into(),
                    status == 200,
                    "bytes",
                    None,
                );
            }
        }

        let exists = |path: &str| {
            let (status, _) = owner.send("GET", path, None);
            assert!(matches!(status, 200 | 404));
            status == 200
        };
        for actor in ["developer", "maintainer"] {
            let name = format!("locked-{actor}");
            let branch = format!("HEAD:refs/heads/{name}");
            let mut git = users[actor].git(&self.source);
            observed.git(
                (actor, "git_http", "protected_branch"),
                git.args(["push", remote, &branch]),
                &self.sha,
                || Some(exists(&format!("{PROJECT}/repository/branches/{name}"))),
            );
            let (status, body) = Api::new(&base, &users[actor]).send(
                "POST",
                &format!("{PROJECT}/repository/tags"),
                Some(json!({"tag_name":name,"ref":"main"})),
            );
            if status == 400 {
                assert!(body.contains("protected"));
            }
            let stored = exists(&format!("{PROJECT}/repository/tags/{name}"));
            observed.record(
                (actor, "rest", "protected_tag"),
                status.into(),
                status == 201,
                "object",
                Some(stored),
            );
        }

        let ssh = wait_for(10, "SSH listener", || {
            let log = fs::read_to_string(dir.join("app.log")).unwrap();
            let address = crate::listener_address(&log, "SSH listening on ")?;
            Some(address.to_string())
        });
        let (private, public) = keypair(dir, "readonly");
        let deploy_keys = format!("{PROJECT}/deploy_keys");
        let deploy = Api::new(&base, &users["maintainer"]).post(
            &deploy_keys,
            json!({"key":public,"title":"Read-only fixture","can_push":false}),
        );
        let known = dir.join("known_hosts");
        let host = checked(
            Command::new("ssh-keygen")
                .args(["-y", "-f"])
                .arg(dir.join("repos/.forge-ssh-host-key")),
        );
        fs::write(&known, [b"forge-deploy-test ".as_slice(), &host].concat()).unwrap();
        let config = ssh_config_for(&known, &private);
        let url = format!("ssh://git@{ssh}/{ROUTE}.git");
        let command = || git_ssh(&self.source, &config);
        observed.git(
            ("maintainer", "ssh", "deploy_read"),
            command().args(["ls-remote", &url, "refs/heads/main"]),
            &self.sha,
            || None,
        );
        observed.git(
            ("maintainer", "ssh", "write"),
            command().args(["push", &url, "HEAD:refs/heads/deploy-should-fail"]),
            &self.sha,
            || {
                Some(exists(&format!(
                    "{PROJECT}/repository/branches/deploy-should-fail"
                )))
            },
        );
        owner.expect(
            "DELETE",
            &format!("{deploy_keys}/{}", deploy["id"]),
            None,
            204,
        );
        observed.git(
            ("maintainer", "ssh", "revoked_key"),
            command().args(["ls-remote", &url, "refs/heads/main"]),
            &self.sha,
            || None,
        );

        let dev = &users["developer"];
        let dev_id = Api::new(&base, dev).get("/api/v4/user")["id"].clone();
        let pat = admin.post(
            &format!("/api/v4/users/{dev_id}/personal_access_tokens"),
            json!({"name":"Read-only fixture","scopes":["read_api"]}),
        );
        let mut header = tempfile::NamedTempFile::new().unwrap();
        writeln!(header, "PRIVATE-TOKEN: {}", pat["token"].as_str().unwrap()).unwrap();
        let pat_file = format!("@{}", header.path().display());
        let pat_user = || request(&base, "/api/v4/user", &["-H", &pat_file]);
        let (status, profile) = pat_user();
        assert_eq!(status, 200);
        assert!(serde_json::from_str::<Value>(&profile).unwrap()["id"] == dev_id);
        let check_revocation = || {
            assert!(Api::new(&base, dev).get("/api/v4/user")["id"] == dev_id);
            assert_eq!(pat_user().0, 401);
        };
        let write = |observed: &mut Observations, auth: &str, action: &str| {
            let (status, _) = request(
                &base,
                &format!("{PROJECT}/issues"),
                &["-H", auth, "--json", &json!({"title":action}).to_string()],
            );
            let issues = owner.get(&format!("{PROJECT}/issues"));
            let stored = issues
                .as_array()
                .unwrap()
                .iter()
                .any(|issue| issue["title"] == action);
            observed.record(
                ("developer", "rest", action),
                status.into(),
                status == 201,
                "object",
                Some(stored),
            );
        };
        let status = request(&base, PROJECT, &["-H", &pat_file]).0;
        observed.record(
            ("developer", "rest", "scoped_read"),
            status.into(),
            status == 200,
            "object",
            None,
        );
        write(&mut observed, &pat_file, "scoped_write");
        admin.expect(
            "DELETE",
            &format!("/api/v4/personal_access_tokens/{}", pat["id"]),
            None,
            204,
        );
        let status = request(&base, PROJECT, &["-H", &pat_file]).0;
        observed.record(
            ("developer", "rest", "revoked_token"),
            status.into(),
            status == 200,
            "object",
            None,
        );

        check_revocation();
        let jar = dir.join("developer.cookies");
        let jar = jar.to_str().unwrap();
        login(db, &base, "developer", jar);
        let session = || request(&base, &format!("/{ROUTE}/-/tree/main"), &["--cookie", jar]).0;
        let status = session();
        observed.record(
            ("developer", "web", "session"),
            status.into(),
            status == 200,
            "html",
            None,
        );
        write(&mut observed, &dev.private, "write");
        owner.expect("DELETE", &format!("{PROJECT}/members/{dev_id}"), None, 204);
        write(&mut observed, &dev.private, "removed_write");
        replay_members(db, &self.root);
        check_revocation();
        let status = request(&base, PROJECT, &["-H", &dev.private]).0;
        observed.record(
            ("developer", "rest", "membership_replay"),
            status.into(),
            status == 200,
            "object",
            None,
        );
        let status = session();
        observed.record(
            ("developer", "web", "old_session"),
            status.into(),
            status == 200,
            "html",
            None,
        );
        let status = request(&base, &lfs, &["-H", &dev.basic]).0;
        observed.record(
            ("developer", "lfs", "old_url"),
            status.into(),
            status == 200,
            "bytes",
            None,
        );
        // Advance the one synthetic grant past expiry, without changing the clock.
        sql(
            db,
            "UPDATE members SET expires_at=current_date-1 WHERE username='guest'",
        );
        replay_members(db, &self.root);
        check_revocation();
        let status = request(&base, PROJECT, &["-H", &users["guest"].private]).0;
        observed.record(
            ("guest", "rest", "expired_grant"),
            status.into(),
            status == 200,
            "object",
            None,
        );
        let moved = owner.put(
            &format!("{PROJECT}/transfer"),
            json!({"namespace":"landing"}),
        );
        assert_eq!(moved["path_with_namespace"], "landing/archive");
        for actor in ["reporter", "maintainer"] {
            let status = request(&base, PROJECT, &["-H", &users[actor].private]).0;
            observed.record(
                (actor, "rest", "transferred_project"),
                status.into(),
                status == 200,
                "object",
                None,
            );
        }
        drop(app);
        let doc = json!({"provider":"gitcrab","observations":observed.0});
        fs::write(self.root.join(format!("{phase}.json")), doc.to_string()).unwrap();
    }
}

#[test]
#[ignore = "requires PostgreSQL, Git, OpenSSH, Python and curl"]
fn compares_converted_and_independently_restored_access() {
    let scratch = tempfile::tempdir().unwrap();
    let root = scratch.path();
    let db = Postgres::start(root);
    let fixture = setup(&db, root);
    let snapshot = root.join("snapshot");
    checked(
        db.forge()
            .args(["backup", "--repos"])
            .arg(root.join("repos"))
            .arg("--destination")
            .arg(&snapshot),
    );
    fixture.observe(&db, root, "converted");
    let fresh = root.join("fresh");
    fs::create_dir(&fresh).unwrap();
    let fresh_db = Postgres::start(&fresh);
    checked(
        fresh_db
            .forge()
            .args(["restore", "--source"])
            .arg(&snapshot)
            .arg("--repos")
            .arg(fresh.join("repos")),
    );
    fixture.observe(&fresh_db, &fresh, "restored");
    let report = compare(root, true, true);
    assert_eq!(report["candidate_passed"], false);
    eprintln!("{report}");
    if let Some(output) = std::env::var_os("FORGE_ACCESS_EVIDENCE_DIR") {
        use std::os::unix::fs::DirBuilderExt;
        let output = PathBuf::from(output);
        fs::DirBuilder::new().mode(0o700).create(&output).unwrap();
        for phase in ["converted.json", "restored.json"] {
            let mut destination = fs::File::create_new(output.join(phase)).unwrap();
            destination
                .write_all(&fs::read(root.join(phase)).unwrap())
                .unwrap();
        }
    }
    // The full gate must not infer the missing CE observations from a local pass.
    assert_eq!(compare(root, false, false)["candidate_passed"], false);
}
