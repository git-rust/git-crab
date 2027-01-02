use crate::{
    Api, GitAccount, Postgres, TestProcess, checked, request_bytes, serve, serve_with_args,
    transport::{
        denied,
        git_ssh::{SshKey, listen_info, ssh_port},
        revision,
    },
    wait_for,
};
use serde_json::{Value, json};
use std::{
    fs::{self, File},
    path::Path,
    process::Command,
    thread,
    time::Duration,
};

const PROJECT: &str = "/api/v4/projects/alice%2Fdemo";
const MEMBER: &str = "/api/projects/alice/demo/members/reader";
const POLICIES: &str = "/api/projects/alice/demo/protected-branches";
const TAG_RULE: &str = "/api/v4/projects/alice%2Fdemo/protected_tags/backup-tags%2F%2A";

fn captures(api: Api<'_>, paths: &[(&str, &[&str])]) -> Vec<Vec<Value>> {
    paths
        .iter()
        .map(|(path, fields)| {
            let resource = api.get(path);
            fields
                .iter()
                .map(|field| {
                    resource
                        .pointer(field)
                        .unwrap_or_else(|| panic!("{path} did not return {field}"))
                        .clone()
                })
                .collect()
        })
        .collect()
}

fn review_views(base: &str, reader: &GitAccount, review: &str) -> [Vec<u8>; 5] {
    [
        "commits",
        "diffs",
        "diffs?unidiff=true",
        "raw_diffs",
        "notes",
    ]
    .map(|view| {
        let path = format!("{review}/{view}");
        let (status, data) = request_bytes(base, &path, &["--header", &reader.private]);
        assert_eq!(status, 200, "{path}");
        if view == "commits" || view == "notes" {
            // The restored instance can bind a different port: check that every link
            // uses its current origin, then keep the relative path in the digest.
            let mut rows: Vec<Value> = serde_json::from_slice(&data).unwrap();
            for row in &mut rows {
                let target = if view == "commits" {
                    row
                } else {
                    row.get_mut("author").unwrap()
                };
                let keys: &[&str] = if view == "commits" {
                    &["web_url"]
                } else {
                    &["web_url", "avatar_url"]
                };
                for key in keys {
                    let url = target[key].as_str().unwrap();
                    assert!(url.starts_with(&format!("{base}/")), "{view}: {url}");
                    target[key] = json!(url[base.len()..]);
                }
            }
            serde_json::to_vec(&rows).unwrap()
        } else {
            data
        }
    })
}

fn backup_command(postgres: &Postgres, repos: &Path, destination: &Path) -> Command {
    let mut command = postgres.forge();
    command
        .args(["backup", "--repos"])
        .arg(repos)
        .arg("--destination")
        .arg(destination);
    command
}

fn ls_remote(mut git: Command, remote: &str) -> Vec<u8> {
    checked(git.args(["ls-remote", remote]))
}

fn backup_after_git_write(
    postgres: &Postgres,
    root: &Path,
    snapshot: &Path,
    work: &Path,
    owner: &GitAccount,
) {
    let repos = root.join("repos");
    let bare = fs::read_dir(&repos)
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .filter(|path| path.extension().is_some_and(|ext| ext == "git"))
        .min()
        .unwrap();
    let copied = snapshot
        .join("repositories")
        .join(bare.file_name().unwrap());
    let log = root.join("backup.log");
    let lock = File::open(&bare).unwrap();
    lock.lock_shared().unwrap();
    let mut backup = TestProcess::start(&mut backup_command(postgres, &repos, snapshot), &log);
    wait_for(15, "backup to start copying repositories", || {
        snapshot.join("repositories").is_dir().then_some(())
    });
    // The global process has stopped, and a Git child still owns a repository write lock.
    thread::sleep(Duration::from_millis(250));
    assert!(
        backup.0.try_wait().unwrap().is_none() && !copied.exists(),
        "{}",
        fs::read_to_string(&log).unwrap()
    );
    let late_ref = "refs/forge/backup-checkpoint";
    let git =
        |repo: &Path, args: &[&str]| checked(owner.git(work).arg("--git-dir").arg(repo).args(args));
    let oid = git(&bare, &["hash-object", "-w", "README.md"]);
    git(
        &bare,
        &["update-ref", late_ref, str::from_utf8(&oid).unwrap().trim()],
    );
    drop(lock);
    let status = wait_for(30, "backup to finish", || backup.0.try_wait().unwrap());
    assert!(status.success(), "{}", fs::read_to_string(log).unwrap());
    assert!(snapshot.join("manifest.json").is_file());
    assert_eq!(git(&copied, &["rev-parse", late_ref]), oid);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git, curl and OpenSSH"]
fn restores_a_published_backup_to_a_fresh_database_and_repository_store() {
    let temp = tempfile::Builder::new()
        .prefix("forge-restore-")
        .tempdir()
        .unwrap();
    let root = temp.path();
    let repos = root.join("repos");
    let postgres = Postgres::start(root);
    let (app, base) = serve_with_args(postgres.forge(), root, &["--ssh-listen", "127.0.0.1:0"]);
    let [owner, reader] =
        ["alice", "reader"].map(|name| GitAccount::create(&postgres, root, &base, name));
    let alice = Api::new(&base, &owner);
    let member = Api::new(&base, &reader);
    for project in ["demo", "recovery"] {
        alice.post("/api/projects", json!({"name": project}));
    }
    alice.expect("PUT", MEMBER, Some(json!({"role":"writer"})), 204);
    let project_id = alice.get(PROJECT)["id"].as_i64().unwrap();

    let remote = format!("{base}/alice/demo.git");
    let work = root.join("source");
    checked(owner.git(root).args(["init", "-b", "main"]).arg(&work));
    let git = |args: &[&str]| checked(owner.git(&work).args(args));
    fs::write(work.join("README.md"), "before backup\n").unwrap();
    fs::write(work.join("binary"), b"\0old").unwrap();
    git(&["add", "."]);
    git(&["commit", "-m", "Original"]);
    git(&["tag", "-a", "v1", "-m", "Release"]);
    git(&["branch", "topic"]);
    git(&["branch", "review-base"]);
    fs::write(work.join("binary"), b"\0new").unwrap();
    git(&["commit", "-am", "Work after migration"]);
    git(&["branch", "review-feature"]);
    let tip = revision(&owner, &work, "HEAD");
    git(&[
        "push",
        "--atomic",
        &remote,
        "main",
        "topic",
        "review-base",
        "review-feature",
        "v1",
    ]);

    let source = root.join("archived.git");
    checked(
        owner
            .git(root)
            .args(["init", "--bare", "-b", "trunk"])
            .arg(&source),
    );
    git(&["push", source.to_str().unwrap(), "topic:refs/heads/trunk"]);
    checked(
        postgres
            .forge()
            .args([
                "import-repository",
                "--owner",
                "alice",
                "--name",
                "archived",
                "--source",
            ])
            .arg(&source)
            .arg("--repos")
            .arg(&repos),
    );
    let import_id = alice.get("/api/v4/projects/alice%2Farchived")["id"]
        .as_i64()
        .unwrap();
    git(&[
        "push",
        &format!("{base}/alice/archived.git"),
        "main:refs/heads/trunk",
    ]);

    let assignee = alice.get("/api/v4/user")["id"].as_i64().unwrap();
    let milestone = alice.post(
        &format!("{PROJECT}/milestones"),
        json!({"title":"Winter release","description":"Ready for packaging"}),
    );
    let milestone_id = milestone["id"].as_i64().unwrap();
    let milestone_path = format!("{PROJECT}/milestones/{milestone_id}");
    let label = alice.post(
        &format!("{PROJECT}/labels"),
        json!({"name":"Ready","color":"#663399"}),
    );
    let label_path = format!("{PROJECT}/labels/{}", label["id"]);
    let issue = member.post(
        &format!("{PROJECT}/issues"),
        json!({"title":"Support request","labels":"Ready","assignee_ids":[assignee],"milestone_id":milestone_id}),
    );
    let issue_iid = issue["iid"].as_i64().unwrap();
    let issue_path = format!("{PROJECT}/issues/{issue_iid}");
    let note = alice.post(
        &format!("{issue_path}/notes"),
        json!({"body":"Updated note"}),
    );
    let note_path = format!("{issue_path}/notes/{}", note["id"]);
    let related = format!("{issue_path}/related_merge_requests");

    for name in ["review-base", "release/*"] {
        alice.expect("PUT", POLICIES, Some(json!({"pattern": name})), 204);
    }
    alice.post(
        &format!("{PROJECT}/protected_tags"),
        json!({"name":"backup-tags/*","create_access_level":0}),
    );
    let reviews = format!("{PROJECT}/merge_requests");
    let review = member.post(
        &reviews,
        json!({
            "title":"Fix packaging","description":format!("Details for #{issue_iid}"),
            "source_branch":"review-feature","target_branch":"review-base",
            "labels":"Ready","assignee_ids":[assignee],"milestone_id":milestone_id,
        }),
    );
    let review_path = format!("{reviews}/{}", review["iid"]);
    alice.post(
        &format!("{review_path}/notes"),
        json!({"body":"Owner comment"}),
    );
    let merged = alice.put(
        &format!("{review_path}/merge"),
        json!({"sha":&tip,"strategy":"merge_commit"}),
    );
    assert_eq!(merged["state"], "merged");
    git(&["push", &remote, "--delete", "review-feature"]);
    let closed = member.post(
        &reviews,
        json!({"title":"Diverged","source_branch":"main","target_branch":"topic"}),
    );
    let closed_path = format!("{reviews}/{}", closed["iid"]);
    let closed = member.put(&closed_path, json!({"state_event":"close"}));
    assert_eq!(closed["state"], "closed");
    assert!(closed["closed_at"].is_string());
    assert_eq!(member.get(&closed_path)["closed_at"], closed["closed_at"]);

    assert_eq!(milestone["state"], "active");
    assert_eq!(member.get(&related)[0]["iid"], review["iid"]);
    assert_eq!(issue["labels"], json!(["Ready"]));
    assert_eq!(review["labels"], json!(["Ready"]));
    assert_eq!(review["assignees"], json!([review["assignee"]]));
    let legacy = "/api/projects/alice/demo/reviews";
    let items = member.get(legacy);
    let legacy_closed = format!("{legacy}/{}", items["items"][0]["id"].as_str().unwrap());
    let legacy_merged = format!("{legacy}/{}", items["items"][1]["id"].as_str().unwrap());
    assert_eq!(
        member.get(&legacy_merged)["merge_sha"],
        merged["merge_commit_sha"]
    );
    let captures_to_check: [(&str, &[&str]); 9] = [
        (
            &issue_path,
            &[
                "/id",
                "/iid",
                "/title",
                "/labels",
                "/assignee/username",
                "/milestone/id",
            ],
        ),
        (&note_path, &["/id", "/body"]),
        (&label_path, &["/id", "/name"]),
        (
            &milestone_path,
            &["/id", "/title", "/description", "/state"],
        ),
        (&related, &["/0/iid", "/0/state"]),
        (
            &review_path,
            &[
                "/id",
                "/iid",
                "/state",
                "/merge_commit_sha",
                "/labels",
                "/assignees/0/username",
                "/milestone/id",
            ],
        ),
        (&closed_path, &["/id", "/iid", "/state", "/closed_at"]),
        (&legacy_closed, &["/state"]),
        (&legacy_merged, &["/state", "/merge_sha", "/strategy"]),
    ];
    let records = captures(member, &captures_to_check);
    let views = review_views(&base, &reader, &review_path);

    let (port, known_hosts) = listen_info(root);
    let key = SshKey::register(root, "alice", alice);
    let ssh = format!("ssh://git@127.0.0.1:{port}/alice/demo.git");
    checked(
        key.git(&owner, &work, &known_hosts)
            .args(["push", &ssh, "HEAD:refs/heads/from-ssh"]),
    );
    let refs = ls_remote(owner.git(root), &remote);
    let names = str::from_utf8(&refs).unwrap();
    for reference in ["refs/tags/v1^{}", "refs/heads/topic", "refs/heads/from-ssh"] {
        assert!(
            names.lines().any(|line| line.ends_with(reference)),
            "{reference}"
        );
    }
    alice.expect("DELETE", MEMBER, None, 204);
    let replacement_token = checked(postgres.forge().args(["rotate-token", "alice"]));
    let credentials = root.join("rotated");
    fs::create_dir(&credentials).unwrap();
    let replacement = GitAccount::with_token(
        &credentials,
        &base,
        "alice",
        str::from_utf8(&replacement_token).unwrap().trim(),
    );
    for path in ["/api/projects", "/api/v4/projects"] {
        alice.expect("GET", path, None, 401);
    }
    drop(app);
    let (app, again) = serve(postgres.forge(), root);
    replacement.bind_git(&again);
    let remote = format!("{again}/alice/demo.git");
    assert_eq!(ls_remote(replacement.git(root), &remote), refs);
    Api::new(&again, &replacement).expect("PUT", MEMBER, Some(json!({"role":"reader"})), 204);
    let member = Api::new(&again, &reader);
    let grant = format!("{PROJECT}/members/{}", member.get("/api/v4/user")["id"]);
    let grantor = member.get(&grant)["created_by"]["id"].clone();
    assert_eq!(grantor, assignee);
    let api = Api::new(&again, &replacement);
    let parent = api.post(
        "/api/v4/groups",
        json!({"name":"Recovery root","path":"recovery-root","description":"Recovery notes"}),
    );
    api.post(
        "/api/v4/groups",
        json!({"name":"Child","path":"child","parent_id":parent["id"]}),
    );
    let snapshot = root.join("backup");
    denied(
        &mut backup_command(&postgres, &repos, &snapshot),
        "database is busy",
    );
    assert!(!snapshot.exists());
    drop(app);
    let nested = repos.join("inside");
    denied(&mut backup_command(&postgres, &repos, &nested), "");
    assert!(!nested.exists());
    let sql = |db: &Postgres, query: &str| {
        checked(Command::new("psql").args([
            "-XqAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-d",
            db.dsn.as_str(),
            "-c",
            query,
        ]))
    };
    sql(&postgres, "WITH framework AS (
        INSERT INTO compliance_management_frameworks(namespace_id,name,description,color)
        SELECT id,'Release','Review releases','#123abc' FROM namespaces WHERE full_path='recovery-root'
        RETURNING id,namespace_id
    )
    UPDATE namespace_settings s SET archived=true,default_branch_name='stable',
        default_compliance_framework_id=f.id
    FROM framework f WHERE s.namespace_id=f.namespace_id;
    UPDATE namespace_details d SET state_metadata=jsonb_build_object('recovery',true)
    FROM namespaces n WHERE n.id=d.namespace_id AND n.full_path='recovery-root'");
    sql(
        &postgres,
        "ALTER SEQUENCE features_id_seq RESTART WITH 5000000001;
         ALTER SEQUENCE feature_gates_id_seq RESTART WITH 6000000001;
         INSERT INTO features(key,created_at,updated_at)
             VALUES ('recovery','2025-01-02 03:04:05.123456','2025-02-03 04:05:06.234567');
         INSERT INTO feature_gates(feature_key,key,value,created_at,updated_at)
             VALUES ('recovery','boolean','true','2025-03-04 05:06:07.345678','2025-04-05 06:07:08.456789')",
    );
    let check_features = |db: &Postgres| {
        assert_eq!(
            sql(
                db,
                "SET DateStyle TO ISO;
                 SELECT id,key,created_at,updated_at FROM features ORDER BY id;
                 SELECT id,feature_key,key,value,created_at,updated_at FROM feature_gates ORDER BY id",
            ),
            b"5000000001|recovery|2025-01-02 03:04:05.123456|2025-02-03 04:05:06.234567\n\
              6000000001|recovery|boolean|true|2025-03-04 05:06:07.345678|2025-04-05 06:07:08.456789\n"
        );
    };
    check_features(&postgres);
    let check_settings = |db: &Postgres| {
        assert_eq!(
            sql(db, "SELECT s.default_branch_name,f.name,s.archived,c.archived,forge_group_archived(n.id),
                EXISTS(SELECT FROM pg_extension WHERE extname='pg_trgm' AND extnamespace='public'::regnamespace)
             FROM namespaces n JOIN namespace_settings c ON c.namespace_id=n.id
             JOIN namespace_settings s ON s.namespace_id=n.parent_id
             JOIN compliance_management_frameworks f ON f.id=s.default_compliance_framework_id
                AND f.namespace_id=s.namespace_id
             WHERE n.full_path='recovery-root/child'"),
            b"stable|Release|t|f|t|t\n"
        );
        assert_eq!(
            sql(db, "SELECT d.namespace_id,d.description,d.state_metadata=jsonb_build_object('recovery',true)
             FROM namespace_details d JOIN namespaces n ON n.id=d.namespace_id
             WHERE n.full_path='recovery-root'"),
            format!("{}|Recovery notes|t\n", parent["id"]).as_bytes()
        );
    };
    check_settings(&postgres);
    backup_after_git_write(&postgres, root, &snapshot, &work, &replacement);
    let restore = |db: &Postgres, storage: &Path| {
        let mut command = db.forge();
        command
            .args(["restore", "--source"])
            .arg(&snapshot)
            .arg("--repos")
            .arg(storage);
        command
    };
    let used = root.join("used");
    denied(&mut restore(&postgres, &used), "empty database");
    assert!(!used.exists());
    let project_namespace_and_next_id = |db: &Postgres| {
        sql(db, &format!(
            "SELECT p.namespace_id,p.project_namespace_id,to_jsonb(d),nextval('namespaces_id_seq')
             FROM projects p JOIN namespaces n ON n.id=p.project_namespace_id AND n.parent_id=p.namespace_id
             JOIN namespace_details d ON d.namespace_id=n.id
             WHERE p.id={project_id} AND n.kind='project' AND n.full_path='alice/demo'"
        ))
    };
    let expected_namespace = project_namespace_and_next_id(&postgres);
    assert!(!expected_namespace.is_empty());
    drop(postgres);

    let fresh = root.join("fresh");
    fs::create_dir(&fresh).unwrap();
    let fresh_db = Postgres::start(&fresh);
    let dump = snapshot.join("database.dump");
    let original = fs::read(&dump).unwrap();
    fs::write(&dump, &original[..original.len() - 1]).unwrap();
    let restored_repos = fresh.join("repos");
    denied(&mut restore(&fresh_db, &restored_repos), "");
    assert!(!restored_repos.exists());
    fs::write(&dump, original).unwrap();
    checked(&mut restore(&fresh_db, &restored_repos));
    check_settings(&fresh_db);
    check_features(&fresh_db);
    let next_feature_ids = || {
        sql(
            &fresh_db,
            "SELECT nextval('features_id_seq'),nextval('feature_gates_id_seq')",
        )
    };
    assert_eq!(next_feature_ids(), b"5000000002|6000000002\n");
    assert_eq!(project_namespace_and_next_id(&fresh_db), expected_namespace);

    let (restored_app, restored) =
        serve_with_args(fresh_db.forge(), &fresh, &["--ssh-listen", "127.0.0.1:0"]);
    replacement.bind_git(&restored);
    reader.bind_git(&restored);
    let owner_api = Api::new(&restored, &replacement);
    let read = Api::new(&restored, &reader);
    let remote = format!("{restored}/alice/demo.git");
    for account in [&reader, &replacement] {
        assert_eq!(ls_remote(account.git(root), &remote), refs);
    }
    let empty = format!("{restored}/alice/recovery.git");
    assert!(ls_remote(replacement.git(root), &empty).is_empty());
    let port = ssh_port(&fresh);
    let ssh = format!("ssh://git@127.0.0.1:{port}/alice/demo.git");
    let ssh_git = key.git(&replacement, root, &known_hosts);
    assert_eq!(ls_remote(ssh_git, &ssh), refs);
    Api::new(&restored, &owner).expect("GET", "/api/projects", None, 401);
    read.expect(
        "GET",
        "/alice/demo.git/info/refs?service=git-receive-pack",
        None,
        403,
    );
    assert_eq!(
        read.get(&format!("/api/v4/projects/{project_id}"))["path_with_namespace"],
        "alice/demo"
    );
    let imported = owner_api.get(&format!("/api/v4/projects/{import_id}"));
    assert_eq!(imported["path"], "archived");
    assert_eq!(imported["default_branch"], "trunk");
    let imported_remote = format!("{restored}/alice/archived.git");
    assert_eq!(
        checked(
            replacement
                .git(root)
                .args(["ls-remote", &imported_remote, "refs/heads/trunk"])
        ),
        format!("{tip}\trefs/heads/trunk\n").as_bytes(),
    );
    assert_eq!(read.get(&grant)["created_by"]["id"], grantor);
    assert_eq!(captures(read, &captures_to_check), records);
    assert_eq!(review_views(&restored, &reader, &review_path), views);

    assert_eq!(
        owner_api.get(TAG_RULE)["create_access_levels"][0]["access_level"],
        0
    );
    owner_api.expect(
        "POST",
        &format!("{PROJECT}/repository/tags"),
        Some(json!({"tag_name":"backup-tags/probe","ref":"main"})),
        400,
    );
    assert_eq!(
        read.get(POLICIES)["patterns"],
        json!(["release/*", "review-base"])
    );
    let branch = owner_api.get(&format!("{PROJECT}/repository/branches/review-base"));
    assert_eq!(branch["protected"], true);
    assert_eq!(branch["commit"]["id"], merged["merge_commit_sha"]);
    let clone = fresh.join("clone");
    checked(reader.git(root).args(["clone", &remote]).arg(&clone));
    checked(reader.git(&clone).args(["fsck", "--full"]));
    let push_release = || {
        let mut git = replacement.git(&clone);
        git.args(["push", &remote, "HEAD:refs/heads/release/stable"]);
        git
    };
    denied(&mut push_release(), "protected branch");
    owner_api.expect(
        "DELETE",
        POLICIES,
        Some(json!({"pattern":"release/*"})),
        204,
    );
    checked(&mut push_release());

    drop(restored_app);
    let (_restarted, _) = serve(fresh_db.forge(), &fresh);
    check_features(&fresh_db);
    assert_eq!(next_feature_ids(), b"5000000003|6000000003\n");
}
