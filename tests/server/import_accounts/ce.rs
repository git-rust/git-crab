// The separate import workflow captures these relations from a fresh, isolated CE.
// No CE URL or token is needed on the target.
use crate::{Api, GitAccount, Postgres, checked, serve};
use serde_json::{Value, json};
use std::{env, fs, path::Path};

const PEER: &str = "rollbackpeer";
const PACKAGE: &str = "/packages/generic/migration-drain/1.0.0/proof.txt";

fn date(value: &Value) -> i64 {
    chrono::DateTime::parse_from_rfc3339(value.as_str().unwrap())
        .unwrap()
        .timestamp_micros()
}

fn check_planning(owner: Api<'_>, scope: &str, saved: &Value, source: &Value) -> Value {
    let labels = owner.get(&format!("{scope}/labels"));
    let [label] = labels.as_array().unwrap().as_slice() else {
        panic!("expected exactly one project label")
    };
    let expected = &source["label_links"][0]["label"];
    assert_eq!(saved["labels"], json!([expected["title"]]));
    assert_eq!(label["name"], expected["title"]);
    assert_eq!(label["is_project_label"], true);
    for field in ["color", "description", "archived"] {
        assert_eq!(label[field], expected[field]);
    }
    let milestone = &saved["milestone"];
    assert_eq!(milestone["project_id"], saved["project_id"]);
    assert_eq!(
        owner.get(&format!("{scope}/milestones/{}", milestone["id"])),
        *milestone
    );
    for field in [
        "iid",
        "title",
        "description",
        "state",
        "start_date",
        "due_date",
    ] {
        assert_eq!(milestone[field], source["milestone"][field]);
    }
    for field in ["created_at", "updated_at"] {
        assert_eq!(date(&milestone[field]), date(&source["milestone"][field]));
    }
    label.clone()
}

fn check_discussion(api: Api<'_>, path: &str, address: &str, note: &Value) {
    let discussion = api.get(&format!("{path}/{address}"));
    assert_eq!(api.get(path), json!([discussion]));
    assert_eq!(discussion["id"], address);
    assert_eq!(discussion["individual_note"], true);
    assert_eq!(discussion["resolvable"], false);
    assert!(discussion.get("resolved").is_none());
    let [item] = discussion["notes"].as_array().unwrap().as_slice() else {
        panic!("expected one note at the original discussion address")
    };
    for key in [
        "id",
        "project_id",
        "noteable_id",
        "noteable_iid",
        "noteable_type",
        "internal",
        "system",
        "body",
        "created_at",
        "updated_at",
    ] {
        assert_eq!(item[key], note[key]);
    }
    assert_eq!(item["author"]["id"], note["author"]["id"]);
}

// Database IDs can change. Match each API resource to the original CE record
// through the private audit details, including after replay and restore.
fn verify_receipts(
    db: &Postgres,
    users: &Path,
    name: &str,
    tree: &Path,
    source: &Value,
    observed: [&Value; 5],
) {
    let rows = [
        ("issues", &source["id"]),
        ("issue_notes", &source["notes"][0]["id"]),
        (
            "issue_state_events",
            &source["resource_state_events"][0]["id"],
        ),
        ("labels", &source["label_links"][0]["label_id"]),
        ("milestones", &source["milestone_id"]),
    ];
    let mut relations = json!({});
    for (kind, id) in rows {
        relations[kind] = crate::import_reconciliation::expected(&[&id.to_string()]);
    }
    let label = format!(
        "{}:label:{}",
        source["id"], source["label_links"][0]["label_id"]
    );
    let milestone = format!("{}:milestone:{}", source["id"], source["milestone_id"]);
    relations["issue_links"] = crate::import_reconciliation::expected(&[&label, &milestone]);
    let temp = tempfile::tempdir().unwrap();
    let manifest = temp.path().join("manifest.json");
    let details = temp.path().join("details.ndjson");
    let project = json!({"source_project": source["project_id"], "relations": relations});
    fs::write(
        &manifest,
        json!({"format_version": 1, "projects": [project]}).to_string(),
    )
    .unwrap();
    let report: Value = serde_json::from_slice(&checked(
        db.forge()
            .args([
                "audit-project-export",
                "--owner",
                "owner",
                "--name",
                name,
                "--source-project",
                &source["project_id"].to_string(),
                "--users",
            ])
            .arg(users)
            .arg("--source")
            .arg(tree)
            .arg("--manifest")
            .arg(manifest)
            .arg("--details")
            .arg(&details),
    ))
    .unwrap();
    assert_eq!(report["reconciliation"]["passed"], true);
    let receipts: Vec<Value> = fs::read_to_string(details)
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    assert_eq!(receipts.len(), rows.len() + 2);
    let check = |kind: &str, id: &str, actual: &Value| {
        let receipt = receipts
            .iter()
            .find(|row| row["object"] == kind && row["source_id"] == id)
            .unwrap();
        assert_eq!(receipt["action"], "verified");
        assert_eq!(receipt["target"]["id"], actual["id"].to_string());
    };
    for ((kind, id), actual) in rows.into_iter().zip(observed) {
        check(kind, &id.to_string(), actual);
    }
    // Both link receipts must refer to the issue just read in this project.
    check("issue_links", &label, observed[0]);
    check("issue_links", &milestone, observed[0]);
}

fn restore_copy(db: &Postgres, dir: &Path, root: &Path) -> Postgres {
    let backup = root.join("backup");
    checked(
        db.forge()
            .args(["backup", "--repos"])
            .arg(dir.join("repos"))
            .arg("--destination")
            .arg(&backup),
    );
    let restored = Postgres::start(root);
    checked(
        restored
            .forge()
            .args(["restore", "--source"])
            .arg(backup)
            .arg("--repos")
            .arg(root.join("repos")),
    );
    restored
}

pub(super) fn verify(source: &Path) {
    assert_eq!(
        Path::new(env!("CARGO_BIN_EXE_forge-server")),
        Path::new(&env::var_os("FORGE_BIN").unwrap())
    );
    let temp = tempfile::tempdir().unwrap();
    let dir = temp.path();
    let db = Postgres::start(dir);
    let account = |db: &Postgres, state: &str| {
        checked(
            db.forge()
                .args(["import-accounts", "--source-instance", "ce-lab", "--source"])
                .arg(source.join(format!("{state}.ndjson"))),
        )
    };
    let mapping = account(&db, "active");
    let users = dir.join("users.tsv");
    let mut records = fs::read(source.join("owner.tsv")).unwrap();
    records.extend_from_slice(&mapping);
    fs::write(&users, records).unwrap();
    let token = String::from_utf8(checked(db.forge().args(["rotate-token", PEER]))).unwrap();
    let (app, base) = serve(db.forge(), dir);
    let owner = GitAccount::create(&db, dir, &base, "owner");
    let outsider = GitAccount::create(&db, dir, &base, "outsider");
    let peer = GitAccount::with_token(dir, &base, PEER, token.trim());
    let peer_id = Api::new(&base, &peer).get("/api/v4/user")["id"].clone();
    let api = Api::new(&base, &owner);
    let fixtures = ["first", "second"].map(|label| {
        let path = source.join(format!("{label}.ndjson"));
        let issue: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
        let name = format!("moved-{label}");
        let tree = dir.join(&name);
        fs::create_dir(&tree).unwrap();
        fs::copy(path, tree.join("issues.ndjson")).unwrap();
        for (relation, record) in [
            ("labels", &issue["label_links"][0]["label"]),
            ("milestones", &issue["milestone"]),
        ] {
            fs::write(
                tree.join(format!("{relation}.ndjson")),
                format!("{record}\n"),
            )
            .unwrap();
        }
        let project = api.post(
            "/api/v4/projects",
            json!({"name":name, "visibility":"private"}),
        );
        let scope = format!("/api/v4/projects/{}", project["id"]);
        api.post(
            &format!("{scope}/members"),
            json!({"user_id":peer_id,"access_level":30}),
        );
        (name, scope, tree, issue)
    });
    drop(app);
    let import = |db: &Postgres, root: &Path, negative: bool| {
        for (name, _, tree, issue) in &fixtures {
            for relation in ["labels", "milestones", "issues"] {
                let mut command = db.forge();
                command
                    .arg(format!("import-{relation}"))
                    .args(["--owner", "owner", "--name", name, "--source-project"])
                    .arg(issue["project_id"].to_string())
                    .arg("--source")
                    .arg(tree.join(format!("{relation}.ndjson")));
                if relation == "issues" {
                    command
                        .args(["--include-confidential", "--users"])
                        .arg(&users);
                }
                checked(&mut command);
            }
        }
        let (name, _, _, issue) = &fixtures[0];
        let package = |folder: &Path| {
            let mut command = db.forge();
            command
                .args([
                    "import-generic-packages",
                    "--owner",
                    "owner",
                    "--name",
                    name,
                    "--source-project",
                    &issue["project_id"].to_string(),
                    "--source-instance",
                    "ce-lab",
                    "--users",
                ])
                .arg(&users)
                .arg("--source")
                .arg(source.join("sink-packages.ndjson"))
                .arg("--repos")
                .arg(root.join("repos"))
                .arg("--files")
                .arg(folder);
            command
        };
        if negative {
            let missing = tempfile::tempdir().unwrap();
            let output = package(missing.path()).output().unwrap();
            assert!(!output.status.success());
            assert!(String::from_utf8_lossy(&output.stderr).contains("source package file"));
            println!("\nCE_IMPORT package-negative");
        }
        checked(&mut package(&source.join("package-files")));
    };
    let observe = |db: &Postgres, root: &Path, blocked: bool| {
        let (_app, base) = serve(db.forge(), root);
        let owner = Api::new(&base, &owner);
        let actor = Api::new(&base, &peer);
        let outside = Api::new(&base, &outsider);
        assert_eq!(outside.get("/api/v4/user")["username"], "outsider");
        if blocked {
            actor.expect("GET", "/api/v4/user", None, 403);
        } else {
            assert_eq!(actor.get("/api/v4/user")["id"], peer_id);
        }
        for (name, scope, tree, expected) in &fixtures {
            let issue = format!("{scope}/issues/{}", expected["iid"]);
            let saved = owner.get(&issue);
            for field in ["title", "confidential", "iid", "state"] {
                assert_eq!(saved[field], expected[field]);
            }
            assert_eq!(saved["author"]["username"], PEER);
            let closer = if name == "moved-first" { PEER } else { "owner" };
            assert_eq!(saved["closed_by"]["username"], closer);
            for field in ["created_at", "updated_at", "closed_at"] {
                assert_eq!(date(&saved[field]), date(&expected[field]));
            }
            let notes = owner.get(&format!("{issue}/notes"));
            let [note] = notes.as_array().unwrap().as_slice() else {
                panic!("expected exactly one internal note")
            };
            assert_eq!(note["internal"], true);
            assert_eq!(note["body"], expected["notes"][0]["note"]);
            assert_eq!(note["author"]["username"], closer);
            assert_eq!(note["noteable_id"], saved["id"]);
            let detail = format!("{issue}/notes/{}", note["id"]);
            assert!(owner.get(&detail) == *note);
            outside.expect("GET", &detail, None, 404);
            if blocked {
                actor.expect("GET", &detail, None, 403);
            } else {
                assert!(actor.get(&detail) == *note);
            }
            for field in ["created_at", "updated_at"] {
                assert_eq!(date(&note[field]), date(&expected["notes"][0][field]));
            }
            let address = expected["notes"][0]["discussion_id"].as_str().unwrap();
            let path = format!("{issue}/discussions");
            let endpoint = format!("{path}/{address}");
            check_discussion(owner, &path, address, note);
            for url in [&path, &endpoint] {
                outside.expect("GET", url, None, 404);
                if blocked {
                    actor.expect("GET", url, None, 403);
                }
            }
            if !blocked {
                check_discussion(actor, &path, address, note);
            }
            let history = format!("{issue}/resource_state_events");
            let events = owner.get(&history);
            assert_eq!(events.as_array().unwrap().len(), 1);
            assert_eq!(events[0]["state"], "closed");
            assert_eq!(events[0]["user"]["username"], closer);
            assert_eq!(events[0]["user"]["id"], saved["closed_by"]["id"]);
            assert_eq!(events[0]["user"]["id"], note["author"]["id"]);
            if name == "moved-second" {
                assert_eq!(events[0]["created_at"], note["created_at"]);
            }
            assert_eq!(events[0]["resource_id"], saved["id"]);
            let origin = &expected["resource_state_events"][0]["source_commit"];
            assert_eq!(origin.is_null(), closer == PEER);
            assert_eq!(events[0].get("source_commit"), Some(origin));
            assert_eq!(events[0].get("source_merge_request_id"), Some(&Value::Null));
            let detail = format!("{history}/{}", events[0]["id"]);
            assert_eq!(owner.get(&detail), events[0]);
            outside.expect("GET", &detail, None, 404);
            if blocked {
                actor.expect("GET", &detail, None, 403);
            } else {
                assert_eq!(actor.get(&detail), events[0]);
            }
            assert_eq!(
                date(&events[0]["created_at"]),
                date(&expected["resource_state_events"][0]["created_at"])
            );
            let label = check_planning(owner, scope, &saved, expected);
            verify_receipts(
                db,
                &users,
                name,
                tree,
                expected,
                [&saved, note, &events[0], &label, &saved["milestone"]],
            );
            for suffix in ["", "/notes", "/resource_state_events"] {
                let url = format!("{issue}{suffix}");
                outside.expect("GET", &url, None, 404);
                actor.expect("GET", &url, None, if blocked { 403 } else { 200 });
            }
        }
        for scope in [
            fixtures[0].1.as_str(),
            "/api/v4/projects/owner%2Fmoved-first",
        ] {
            let url = format!("{scope}{PACKAGE}");
            let bytes = owner.expect("GET", &url, None, 200);
            assert_eq!(bytes, "GitLab CI migration allowlist fixture\n");
            let (denial, _) = outside.send("GET", &url, None);
            assert!(matches!(denial, 403 | 404));
            if blocked {
                assert!(matches!(actor.send("GET", &url, None).0, 401 | 403 | 404));
            } else {
                assert_eq!(actor.expect("GET", &url, None, 200), bytes);
            }
        }
    };
    import(&db, dir, true);
    observe(&db, dir, false);
    println!("\nCE_IMPORT active");
    // A blocked author cannot prove that the original notes survived with the right readers.
    {
        let fresh = tempfile::tempdir().unwrap();
        let root = fresh.path();
        let restored = restore_copy(&db, dir, root);
        observe(&restored, root, false);
        import(&restored, root, false);
        observe(&restored, root, false);

        // Delete only on the restored copy. The other project has the same issue IID.
        let (app, previous) = serve(restored.forge(), root);
        let admin = Api::new(&previous, &owner);
        let [first, second] = fixtures
            .each_ref()
            .map(|(_, scope, _, issue)| format!("{scope}/issues/{}/notes", issue["iid"]));
        let removed = format!("{first}/{}", admin.get(&first)[0]["id"]);
        let mut retained = admin.get(&second);
        admin.expect("DELETE", &removed, None, 204);
        // Package replay needs the same exclusive storage lock as the server.
        drop(app);
        import(&restored, root, false);
        let (_app, base) = serve(restored.forge(), root);
        // Only the local port changes on restart. Keep both profile paths exact.
        for key in ["avatar_url", "web_url"] {
            let url = &mut retained[0]["author"][key];
            let path = url
                .as_str()
                .and_then(|value| value.strip_prefix(&previous))
                .expect("retained note author URL must use the previous server origin");
            *url = json!(format!("{base}{path}"));
        }
        let admin = Api::new(&base, &owner);
        let author = Api::new(&base, &peer);
        let outside = Api::new(&base, &outsider);
        for reader in [admin, author] {
            assert_eq!(reader.get(&first), json!([]));
            reader.expect("GET", &removed, None, 404);
            assert_eq!(reader.get(&second), retained);
        }
        for path in [&first, &second, &removed] {
            outside.expect("GET", path, None, 404);
        }
    }
    println!("\nCE_IMPORT active-restored");
    assert_eq!(account(&db, "blocked"), mapping);
    observe(&db, dir, true);
    println!("\nCE_IMPORT blocked");
    assert_eq!(account(&db, "active"), mapping);
    import(&db, dir, false);
    observe(&db, dir, true);
    println!("\nCE_IMPORT stale-replay");
    let fresh = tempfile::tempdir().unwrap();
    let root = fresh.path();
    let restored = restore_copy(&db, dir, root);
    // A replay could otherwise conceal missing records in the backup.
    observe(&restored, root, true);
    println!("\nCE_IMPORT restored");
    println!("\nCE_IMPORT issue-planning");
    println!("\nCE_IMPORT issue-discussions");
    println!("\nCE_IMPORT commit-closure");
    assert_eq!(account(&restored, "active"), mapping);
    import(&restored, root, false);
    observe(&restored, root, true);
    println!("\nCE_IMPORT restored-replay");
}
