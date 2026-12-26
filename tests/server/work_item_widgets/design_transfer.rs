use super::*;
use crate::{Postgres, checked, deploy_keys::auth_for, serve, wait_for};
use std::{fs, path::Path, process::Command};

fn exported(owner: Client<'_>, project: &Value, root: &Path) -> Vec<Value> {
    let route = format!("/api/v4/projects/{}/export", project["id"]);
    owner.call("POST", &route, json!({}), 202);
    wait_for(30, "design export", || {
        let state = owner.get(&route);
        assert_ne!(state["export_status"], "failed");
        (state["export_status"] == "finished").then_some(())
    });
    let bytes = checked(Command::new("curl").args([
        "--fail",
        "--noproxy",
        "*",
        "-sS",
        "-H",
        &format!("@{}", owner.auth.unwrap().path().display()),
        &format!("{}{route}/download", owner.base),
    ]));
    fs::create_dir(root).unwrap();
    let tar = root.join("export.tar.gz");
    fs::write(&tar, bytes).unwrap();
    checked(
        Command::new("tar")
            .arg("-xzf")
            .arg(&tar)
            .arg("-C")
            .arg(root),
    );
    fs::read_to_string(root.join("tree/project/issues.ndjson"))
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect()
}

#[test]
#[ignore = "requires local PostgreSQL, Git, curl and tar"]
fn annotated_design_round_trip_keeps_verified_refs_authors_and_confidentiality() {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path();
    let db = Postgres::start(root);
    let primary = auth_for(&db, "owner");
    let peer = auth_for(&db, "reviewer");
    let next = auth_for(&db, "restored");
    let (_server, base) = serve(db.forge(), root);
    let owner = Client {
        base: &base,
        auth: Some(&primary),
    };
    let reviewer = Client {
        base: &base,
        auth: Some(&peer),
    };
    let restored = Client {
        base: &base,
        auth: Some(&next),
    };
    let create_project = |name: &str| {
        owner.post(
            "/api/v4/projects",
            json!({"name":name,"visibility":"private","initialize_with_readme":true}),
        )
    };
    let project = create_project("original");
    let target = create_project("destination");
    let member = |project: &Value, username: &str, level: i32| {
        owner.post(
            &format!("/api/v4/projects/{}/members", project["id"]),
            json!({"username":username,"access_level":level}),
        )
    };
    member(&project, "reviewer", 30);
    member(&target, "reviewer", 10);
    let route = format!("/api/v4/projects/{}/issues", project["id"]);
    let issue = owner.post(&route, json!({"title":"Design review","confidential":true}));
    let other = owner.post(&route, json!({"title":"Other design"}));
    let (blue, red) = images();
    let initial = upload(owner, &project, &issue, &blue);
    let other_image = upload(owner, &project, &other, &blue);
    let design = upload(owner, &project, &issue, &red);
    assert_eq!(
        design["diffRefs"]["baseSha"],
        other_image["diffRefs"]["headSha"]
    );
    assert_ne!(
        initial["diffRefs"]["headSha"],
        design["diffRefs"]["baseSha"]
    );
    let position = json!({"x":12,"y":14,"width":200,"height":120,
        "paths":{"newPath":design["fullPath"]},"headSha":design["diffRefs"]["headSha"],
        "baseSha":design["diffRefs"]["baseSha"],"startSha":design["diffRefs"]["startSha"]});
    let created = owner.data(
        &format!("{CREATE}{NOTE}"),
        json!({"input":{
            "noteableId":design["id"],"body":"Initial","position":position
        }}),
    );
    let note = &created["createImageDiffNote"]["note"];
    let discussion = &note["discussion"]["id"];
    owner.data(EDIT, json!({"input":{"id":note["id"],"body":"Revised"}}));
    owner.data(
        MOVE,
        json!({"input":{"id":note["id"],"position":{"x":35,"y":45,"width":200,"height":120}}}),
    );
    reviewer.data(
        REPLY,
        json!({"input":{"noteableId":design["id"],"discussionId":discussion,"body":"Reply"}}),
    );
    owner.data(RESOLVE, json!({"input":{"id":discussion,"resolve":true}}));
    let archive = root.join("source");
    let rows = exported(owner, &project, &archive);
    let notes = &rows[0]["designs"][0]["notes"];
    assert_eq!(notes.as_array().unwrap().len(), 2);
    assert_eq!(notes[0]["noteable_type"], "DesignManagement::Design");
    assert_eq!(notes[0]["type"], "DiffNote");
    assert_eq!(notes[0]["position"]["x"], 35);
    assert_eq!(notes[0]["original_position"]["x"], 12);
    assert_eq!(notes[1]["position"], notes[0]["position"]);
    assert_eq!(notes[1]["discussion_id"], notes[0]["discussion_id"]);
    assert_eq!(notes[0]["discussion_id"].as_str().unwrap().len(), 40);
    assert!(rows[0]["notes"].as_array().unwrap().is_empty());
    let owner_id = owner.get("/api/v4/user")["id"].clone();
    let reviewer_id = reviewer.get("/api/v4/user")["id"].clone();
    let mapping = root.join("users.tsv");
    fs::write(
        &mapping,
        format!("{owner_id}\towner\n{reviewer_id}\trestored\n"),
    )
    .unwrap();
    let load = || {
        let mut command = db.forge();
        command
            .args([
                "import-issues",
                "--owner",
                "owner",
                "--name",
                "destination",
                "--source-project",
                &project["id"].to_string(),
                "--include-confidential",
                "--design-archive",
            ])
            .arg(&archive)
            .arg("--users")
            .arg(&mapping)
            .arg("--source")
            .arg(archive.join("tree/project/issues.ndjson"));
        command
    };
    let write = |row: &Value| {
        fs::write(
            archive.join("tree/project/issues.ndjson"),
            format!("{}\n{}\n", row, rows[1]),
        )
        .unwrap()
    };
    // Reject invalid annotations as a unit, before creating either issue.
    for (field, value) in [
        ("internal", json!(true)),
        ("confidential", json!(true)),
        ("project_id", target["id"].clone()),
        ("author_id", json!(900000)),
        ("noteable_type", json!("Issue")),
        ("events", json!([{"id":42}])),
        ("id", notes[1]["id"].clone()),
        ("resolved_by_id", json!(null)),
    ] {
        let mut bad = rows[0].clone();
        bad["designs"][0]["notes"][0][field] = value;
        write(&bad);
        assert!(!load().output().unwrap().status.success(), "{field}");
    }
    for (field, value) in [
        ("new_path", json!("designs/issue-2/testfile.png")),
        ("x", json!(201)),
        ("head_sha", other_image["diffRefs"]["headSha"].clone()),
        ("base_sha", initial["diffRefs"]["headSha"].clone()),
    ] {
        let mut bad = rows[0].clone();
        for entry in bad["designs"][0]["notes"].as_array_mut().unwrap() {
            for field_name in ["position", "original_position"] {
                entry[field_name][field] = value.clone();
                if field == "base_sha" {
                    entry[field_name]["start_sha"] = value.clone();
                }
            }
        }
        write(&bad);
        assert!(!load().output().unwrap().status.success(), "{field}");
    }
    let issue_path = format!("/api/v4/projects/{}/issues/1", target["id"]);
    owner.call("GET", &issue_path, Value::Null, 404);
    write(&rows[0]);
    checked(&mut load());
    checked(&mut load());
    let imported = owner.get(&issue_path);
    assert_eq!(imported["confidential"], true);
    for outsider in [reviewer, restored] {
        outsider.call("GET", &issue_path, Value::Null, 404);
        let hidden = outsider.graphql(DESIGNS, json!({"id":gid(&imported)}));
        assert_eq!(hidden["errors"][0]["message"], DENIED);
        assert!(hidden["data"]["workItem"].is_null());
    }
    let member = member(&target, "restored", 30);
    let current = restored.item(DESIGNS, &imported);
    let collection = &current["features"]["designs"]["designCollection"];
    let saved = &collection["designs"]["nodes"][0];
    assert_eq!(saved["notesCount"], 2);
    assert_eq!(saved["diffRefs"], design["diffRefs"]);
    let fetch = |client: Client<'_>, index: usize| {
        let revision = json!({"versions":{"nodes":[collection["versions"]["nodes"][index]]}});
        client.graphql(
            &format!("{DETAIL}{NOTE}"),
            json!({"id":design_version(saved,&revision)}),
        )
    };
    let details = fetch(restored, 0);
    assert!(details["errors"].is_null(), "{details}");
    let thread = &details["data"]["designManagement"]["designAtVersion"]["design"]["discussions"]["nodes"]
        [0];
    assert_eq!(thread["resolved"], true);
    assert_eq!(
        thread["resolvedBy"]["id"],
        format!("gid://gitlab/User/{owner_id}")
    );
    let comments = &thread["notes"]["nodes"];
    assert_eq!(comments[0]["imported"], true);
    assert_eq!(comments[0]["body"], "Revised");
    assert_eq!(comments[0]["position"]["x"], 35);
    assert_eq!(comments[0]["position"]["y"], 45);
    assert_eq!(comments[0]["author"]["username"], "owner");
    assert_eq!(comments[1]["author"]["username"], "restored");
    assert_eq!(comments[1]["body"], "Reply");
    assert_ne!(comments[0]["id"], note["id"]);
    assert_eq!(
        fetch(owner, 1)["data"]["designManagement"]["designAtVersion"]["design"]["notesCount"],
        0
    );
    owner.call(
        "DELETE",
        &format!("/api/v4/projects/{}/members/{}", target["id"], member["id"]),
        Value::Null,
        204,
    );
    assert_eq!(fetch(restored, 0)["errors"][0]["message"], DENIED);
    denied(
        restored,
        EDIT,
        json!({"id":comments[1]["id"],"body":"No access"}),
    );
    let again = exported(owner, &target, &root.join("second"));
    let copied = &again[0]["designs"][0]["notes"];
    assert_eq!(copied[1]["author_id"], restored.get("/api/v4/user")["id"]);
    assert_eq!(copied[0]["updated_by_id"], owner_id);
    for field in [
        "discussion_id",
        "created_at",
        "updated_at",
        "resolved_at",
        "resolved_by_id",
        "last_edited_at",
        "position",
        "original_position",
    ] {
        assert_eq!(copied[0][field], notes[0][field], "{field}");
    }
    // A changed identity map cannot rewrite the original resource receipt.
    fs::write(
        &mapping,
        format!("{owner_id}\towner\n{reviewer_id}\treviewer\n"),
    )
    .unwrap();
    assert!(!load().output().unwrap().status.success());

    // Rows from before 0362 remain readable. The old schema did not retain
    // the initial location of a moved pin, so export must fail explicitly.
    checked(Command::new("psql").args([
        "-XAtq",
        "-v",
        "ON_ERROR_STOP=1",
        db.dsn.as_str(),
        "-c",
        "UPDATE issue_design_discussions SET original_x=NULL, original_y=NULL,
            original_width=NULL,original_height=NULL WHERE source_thread IS NOT NULL",
    ]));
    assert_eq!(
        fetch(owner, 0)["data"]["designManagement"]["designAtVersion"]["design"]["discussions"]["nodes"]
            [0]["notes"]["nodes"][0]["position"]["x"],
        35
    );
    let export = format!("/api/v4/projects/{}/export", target["id"]);
    owner.call("POST", &export, json!({}), 202);
    wait_for(30, "unsupported annotation export", || {
        let state = owner.get(&export);
        assert_ne!(state["export_status"], "finished");
        (state["export_status"] == "failed").then_some(())
    });
}
