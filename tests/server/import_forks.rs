use crate::{Api, GitAccount, Postgres, checked, serve};
use serde_json::{Value, json};
use std::{fs, io::Write, thread};

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn preserves_fork_links_and_replays_receipts_after_backup_and_restore() {
    let temp = tempfile::Builder::new()
        .prefix("forge-fork-import-")
        .tempdir()
        .unwrap();
    let root = temp.path();
    let live = root.join("live");
    fs::create_dir(&live).unwrap();
    let postgres = Postgres::start(&live);
    let (app, base) = serve(postgres.forge(), &live);
    // lead's token has to survive into the restored cluster, so the account
    // is rebuilt from the raw create-user output instead of GitAccount::create.
    let lead_token = String::from_utf8(checked(postgres.forge().args(["create-user", "lead"])))
        .unwrap()
        .trim()
        .to_owned();
    let lead_account = GitAccount::with_token(root, &base, "lead", &lead_token);
    let reader_account = GitAccount::create(&postgres, root, &base, "reader");
    let lead = Api::new(&base, &lead_account);
    let reader_id = Api::new(&base, &reader_account).get("/api/v4/user")["id"]
        .as_i64()
        .unwrap();
    let group = lead.post(
        "/api/v4/groups",
        json!({"name": "new-space", "path": "new-space"}),
    );
    let group_id = group["id"].as_i64().unwrap();
    lead.expect(
        "POST",
        &format!("/api/v4/groups/{group_id}/members"),
        Some(json!({"user_id": reader_id, "access_level": 20})),
        201,
    );
    let create_project = |name: &str, readme: bool| {
        lead.post(
            "/api/v4/projects",
            json!({"name": name, "namespace_id": group_id, "initialize_with_readme": readme}),
        )
    };
    let [top, mid, leaf] = ["renamed", "child", "tip"].map(|name| create_project(name, true));
    let (top_id, mid_id, leaf_id) = (
        top["id"].as_i64().unwrap(),
        mid["id"].as_i64().unwrap(),
        leaf["id"].as_i64().unwrap(),
    );
    let mapping = root.join("mapping.tsv");
    fs::write(
        &mapping,
        "10\tnew-space/renamed\n20\tnew-space/child\n30\tnew-space/tip\n",
    )
    .unwrap();
    let source = root.join("projects.ndjson");
    let source_arg = source.to_str().unwrap().to_owned();
    let mapping_arg = mapping.to_str().unwrap().to_owned();
    let write = |rows: &[Value]| {
        fs::write(
            &source,
            rows.iter()
                .map(|row| format!("{row}\n"))
                .collect::<String>(),
        )
        .unwrap();
    };
    let run = |db: &Postgres, actor: &str, extra: &[&str]| {
        let mut command = db.forge();
        command.args([
            "import-forks",
            "--source",
            source_arg.as_str(),
            "--projects",
            mapping_arg.as_str(),
            "--actor",
            actor,
        ]);
        command.args(extra);
        command.output().unwrap()
    };
    let load = |db: &Postgres, actor: &str, extra: &[&str]| -> String {
        let output = run(db, actor, extra);
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        String::from_utf8(output.stdout).unwrap()
    };
    let parent_of = |id: i64| -> Option<i64> {
        lead.get(&format!("/api/v4/projects/{id}"))["forked_from_project"]
            .get("id")
            .and_then(Value::as_i64)
    };
    let refs = || -> Vec<Vec<u8>> {
        [top_id, mid_id, leaf_id]
            .into_iter()
            .map(|id| {
                let project = lead.get(&format!("/api/v4/projects/{id}"));
                let url = project["http_url_to_repo"].as_str().unwrap().to_owned();
                checked(lead_account.git(root).args(["ls-remote", &url]))
            })
            .collect()
    };
    let records = [
        json!({"id": 30, "forked_from_project": {"id": 20}}),
        json!({"id": 10}),
        json!({"id": 20, "forked_from_project": {"id": 10}}),
    ];
    let before = refs();
    write(&records);
    assert!(load(&postgres, "lead", &["--dry-run"]).contains("2 new links"));
    assert_eq!(parent_of(mid_id), None);
    assert_eq!(parent_of(leaf_id), None);
    lead.put(
        &format!("/api/v4/groups/{group_id}"),
        json!({"project_creation_level": "noone"}),
    );
    assert!(!run(&postgres, "lead", &[]).status.success());
    assert_eq!(parent_of(leaf_id), None);
    lead.put(
        &format!("/api/v4/groups/{group_id}"),
        json!({"project_creation_level": "developer"}),
    );
    assert!(!run(&postgres, "reader", &[]).status.success());
    let mut orphan = records.to_vec();
    orphan.push(json!({"id": 40, "forked_from_project": {"id": 50}}));
    write(&orphan);
    let attempt = || load(&postgres, "lead", &[]);
    let results = thread::scope(|scope| {
        [scope.spawn(attempt), scope.spawn(attempt)].map(|handle| handle.join().unwrap())
    });
    assert!(results.iter().any(|reply| reply.contains("2 new links")));
    assert!(
        results
            .iter()
            .any(|reply| reply.contains("2 existing links"))
    );
    assert!(
        results
            .iter()
            .all(|reply| reply.contains("1 unmapped edges"))
    );
    assert_eq!(
        (parent_of(mid_id), parent_of(leaf_id)),
        (Some(top_id), Some(mid_id))
    );
    // Linking two existing projects did not import either repository.
    assert_eq!(
        lead.get(&format!("/api/v4/projects/{mid_id}"))["import_status"],
        "none"
    );
    assert_eq!(refs(), before);
    write(&[json!({"id": 20})]);
    assert!(load(&postgres, "lead", &[]).contains("without a visible parent"));
    assert_eq!(parent_of(mid_id), Some(top_id));
    write(&[json!({"id": 10, "forked_from_project": {"id": 30}})]);
    assert!(!run(&postgres, "lead", &[]).status.success());
    assert_eq!(parent_of(top_id), None);
    write(&[json!({"id": 30, "forked_from_project": {"id": 10}})]);
    assert!(!run(&postgres, "lead", &[]).status.success());
    assert_eq!(parent_of(leaf_id), Some(mid_id));
    // A new edge in the same batch rolls back when a later row conflicts.
    let extra_id = create_project("extra", false)["id"].as_i64().unwrap();
    let mut file = fs::OpenOptions::new().append(true).open(&mapping).unwrap();
    file.write_all(b"1\tnew-space/extra\n").unwrap();
    write(&[
        json!({"id": 1, "forked_from_project": {"id": 10}}),
        json!({"id": 30, "forked_from_project": {"id": 10}}),
    ]);
    assert!(!run(&postgres, "lead", &[]).status.success());
    assert_eq!(parent_of(extra_id), None);
    let moved = lead.post(
        "/api/v4/groups",
        json!({"name": "elsewhere", "path": "elsewhere"}),
    );
    lead.expect(
        "PUT",
        &format!("/api/v4/projects/{mid_id}/transfer"),
        Some(json!({"namespace": moved["id"].as_i64().unwrap()})),
        200,
    );
    write(&records);
    assert!(!run(&postgres, "lead", &[]).status.success());
    let fixed = fs::read_to_string(&mapping)
        .unwrap()
        .replace("new-space/child", "elsewhere/child");
    fs::write(&mapping, fixed).unwrap();
    assert!(load(&postgres, "lead", &[]).contains("2 existing links"));
    lead.expect(
        "DELETE",
        &format!("/api/v4/projects/{leaf_id}/fork"),
        None,
        204,
    );
    assert!(load(&postgres, "lead", &[]).contains("1 later local changes preserved"));
    assert_eq!(parent_of(leaf_id), None);
    assert_eq!(refs(), before);
    // Duplicate local destinations and source rows are rejected.
    let original = fs::read_to_string(&mapping).unwrap();
    fs::write(&mapping, format!("{original}91\telsewhere/child\n")).unwrap();
    assert!(!run(&postgres, "lead", &[]).status.success());
    fs::write(&mapping, original).unwrap();
    let mut duplicate = records.to_vec();
    duplicate.push(records[0].clone());
    write(&duplicate);
    assert!(!run(&postgres, "lead", &[]).status.success());
    write(&records);
    drop(app);
    let snapshot = root.join("backup");
    let mut backup = postgres.forge();
    backup
        .args(["backup", "--repos"])
        .arg(live.join("repos"))
        .args(["--destination"])
        .arg(&snapshot);
    checked(&mut backup);
    let restored = root.join("restored");
    fs::create_dir(&restored).unwrap();
    let restored_db = Postgres::start(&restored);
    let mut restore = restored_db.forge();
    restore
        .args(["restore", "--source"])
        .arg(&snapshot)
        .args(["--repos"])
        .arg(restored.join("repos"));
    checked(&mut restore);
    let (_restored_app, restored_base) = serve(restored_db.forge(), &restored);
    let credentials = root.join("restored-credentials");
    fs::create_dir(&credentials).unwrap();
    let restored_account =
        GitAccount::with_token(&credentials, &restored_base, "lead", &lead_token);
    let restored_lead = Api::new(&restored_base, &restored_account);
    assert!(load(&restored_db, "lead", &[]).contains("1 later local changes preserved"));
    assert_eq!(
        restored_lead.get(&format!("/api/v4/projects/{mid_id}"))["forked_from_project"]["id"],
        json!(top_id)
    );
    assert!(
        restored_lead.get(&format!("/api/v4/projects/{leaf_id}"))["forked_from_project"].is_null()
    );
}
