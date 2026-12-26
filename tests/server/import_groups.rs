use crate::{
    Api, GitAccount, Postgres, checked, serve_with_args,
    transport::git_ssh::{SshKey, listen_info},
};
use serde_json::{Value, json};
use std::{fs, path::Path, process::Output};

#[test]
#[ignore = "requires local PostgreSQL executables, Git, curl and OpenSSH"]
fn imports_group_hierarchies_with_retries_collisions_and_rollback() {
    let temp = tempfile::Builder::new()
        .prefix("forge-export-groups-")
        .tempdir()
        .unwrap();
    let root = temp.path();
    // The upstream GitLab spec fixtures this driver consumed are synthesized
    // here; only the export format they encode is under test.
    let export = root.join("export");
    let complex = root.join("complex");
    let nested = root.join("nested");
    for dir in [&export, &complex, &nested] {
        fs::create_dir(dir).unwrap();
    }
    let write_group = |dir: &Path, group: Value| {
        fs::write(dir.join(format!("{}.json", group["id"])), group.to_string()).unwrap();
    };
    fs::write(export.join("_all.ndjson"), "956\n").unwrap();
    write_group(
        &export,
        json!({"id": 956, "name": "H5bp", "path": "h5bp", "parent_id": null}),
    );
    fs::write(complex.join("_all.ndjson"), "4351\n4352\n4353\n").unwrap();
    for group in [
        json!({"id": 4351, "name": "Complex root", "path": "complex-root", "parent_id": null}),
        json!({"id": 4352, "name": "Sister", "path": "sister", "parent_id": 4351}),
        json!({"id": 4353, "name": "Digit", "path": "digit-child", "project_creation_level": 1, "parent_id": 4351}),
    ] {
        write_group(&complex, group);
    }
    fs::write(nested.join("_all.ndjson"), "283\n284\n285\n286\n").unwrap();
    write_group(
        &nested,
        json!({"id": 283, "name": "Nested root", "path": "nested-root", "parent_id": null}),
    );
    write_group(
        &nested,
        json!({"id": 284, "name": "Public", "path": "public", "parent_id": 283,
                                 "project_creation_level": 2, "subgroup_creation_level": 1}),
    );
    write_group(
        &nested,
        json!({"id": 285, "name": "Internal", "path": "internal", "parent_id": 283}),
    );
    let row = nested.join("286.json");
    write_group(
        &nested,
        json!({"id": 286, "name": "Private", "path": "private", "parent_id": 283}),
    );
    let postgres = Postgres::start(root);
    let (_app, base) = serve_with_args(postgres.forge(), root, &["--ssh-listen", "127.0.0.1:0"]);
    let operator_account = GitAccount::create(&postgres, root, &base, "operator");
    let peer_account = GitAccount::create(&postgres, root, &base, "peer");
    let gl = Api::new(&base, &operator_account);
    let peer = Api::new(&base, &peer_account);
    let export_arg = export.to_str().unwrap().to_owned();
    let complex_arg = complex.to_str().unwrap().to_owned();
    let nested_arg = nested.to_str().unwrap().to_owned();
    let ingest = |directory: &str, source_root: &str, owner: &str, extra: &[&str]| {
        let mut command = postgres.forge();
        command.args([
            "import-groups",
            "--owner",
            owner,
            "--source",
            directory,
            "--source-root",
            source_root,
        ]);
        command.args(extra);
        command.output().unwrap()
    };
    let imported = |out: Output| -> String {
        assert!(
            out.status.success(),
            "{}",
            String::from_utf8_lossy(&out.stderr)
        );
        String::from_utf8(out.stdout).unwrap()
    };
    assert!(
        imported(ingest(&export_arg, "956", "operator", &[])).contains("Imported 1 private groups")
    );
    assert!(
        imported(ingest(
            &complex_arg,
            "4351",
            "operator",
            &["--path", "3rd.org"]
        ))
        .contains("Imported 3 private groups")
    );
    let digit_row: Value =
        serde_json::from_str(&fs::read_to_string(complex.join("4353.json")).unwrap()).unwrap();
    let digit_child = digit_row["path"].as_str().unwrap().to_owned();
    let digit_group = gl.get(&format!("/api/v4/groups/3rd.org%2F{digit_child}"));
    let code = gl.post(
        "/api/v4/projects",
        json!({"namespace_id": digit_group["id"], "name": "digit",
               "initialize_with_readme": true}),
    );
    let digit_work = root.join("digit");
    checked(
        operator_account
            .git(root)
            .args(["clone", code["http_url_to_repo"].as_str().unwrap()])
            .arg(&digit_work),
    );
    assert!(digit_work.join("README.md").is_file());
    let (_port, known_hosts) = listen_info(root);
    let key = SshKey::register(root, "operator", gl);
    let remote = String::from_utf8(checked(
        key.git(&operator_account, root, &known_hosts).args([
            "ls-remote",
            code["ssh_url_to_repo"].as_str().unwrap(),
            "HEAD",
        ]),
    ))
    .unwrap();
    let local = String::from_utf8(checked(
        operator_account
            .git(&digit_work)
            .args(["rev-parse", "HEAD"]),
    ))
    .unwrap()
    .trim()
    .to_owned();
    assert_eq!(remote.split_whitespace().next(), Some(local.as_str()));
    for slug in ["123", "invalid.git", ".dot", "last.", "reserved.atom"] {
        assert!(
            !ingest(&export_arg, "956", "operator", &["--path", slug])
                .status
                .success()
        );
    }
    let h5bp = gl.get("/api/v4/groups/h5bp");
    assert_eq!(h5bp["name"], json!("H5bp"));
    assert_eq!(h5bp["visibility"], json!("private"));
    let members = gl.get(&format!("/api/v4/groups/{}/members", h5bp["id"]));
    let usernames: Vec<&str> = members
        .as_array()
        .unwrap()
        .iter()
        .map(|member| member["username"].as_str().unwrap())
        .collect();
    assert_eq!(usernames, ["operator"]);
    assert!(
        !ingest(
            &nested_arg,
            "283",
            "peer",
            &["--parent", "h5bp", "--path", "migrated"]
        )
        .status
        .success()
    );
    assert!(
        imported(ingest(
            &nested_arg,
            "283",
            "operator",
            &["--parent", "h5bp", "--path", "migrated"]
        ))
        .contains("Imported 4 private groups")
    );
    let migrated = gl.get("/api/v4/groups/h5bp%2Fmigrated");
    let descendants: Value = gl.get(&format!(
        "/api/v4/groups/{}/descendant_groups",
        migrated["id"]
    ));
    let mut paths: Vec<&str> = descendants
        .as_array()
        .unwrap()
        .iter()
        .map(|group| group["path"].as_str().unwrap())
        .collect();
    paths.sort_unstable();
    assert_eq!(paths, ["internal", "private", "public"]);
    let child = gl.get("/api/v4/groups/h5bp%2Fmigrated%2Fpublic");
    assert_eq!(child["visibility"], json!("private"));
    assert_eq!(child["project_creation_level"], json!("developer"));
    assert_eq!(child["subgroup_creation_level"], json!("maintainer"));
    let project = gl.post(
        "/api/v4/projects",
        json!({"namespace_id": child["id"], "name": "code",
               "initialize_with_readme": true}),
    );
    let clone_work = root.join("clone");
    checked(
        operator_account
            .git(root)
            .args(["clone", project["http_url_to_repo"].as_str().unwrap()])
            .arg(&clone_work),
    );
    assert!(clone_work.join("README.md").exists());
    assert!(peer.get("/api/v4/groups").as_array().unwrap().is_empty());
    assert!(peer.get("/api/v4/projects").as_array().unwrap().is_empty());
    let child_id = child["id"].as_i64().unwrap();
    gl.put(
        &format!("/api/v4/groups/{child_id}"),
        json!({"project_creation_level": "noone"}),
    );
    assert!(
        imported(ingest(
            &nested_arg,
            "283",
            "operator",
            &["--parent", "h5bp", "--path", "migrated"]
        ))
        .contains("4 previously imported")
    );
    assert_eq!(
        gl.get(&format!("/api/v4/groups/{child_id}"))["project_creation_level"],
        json!("noone")
    );
    let original: Value = serde_json::from_str(&fs::read_to_string(&row).unwrap()).unwrap();
    let change = |fields: Value| {
        let mut merged = original.clone();
        for (key, value) in fields.as_object().unwrap() {
            merged[key] = value.clone();
        }
        fs::write(&row, merged.to_string()).unwrap();
    };
    change(json!({"name": "New name"}));
    assert!(
        !ingest(
            &nested_arg,
            "283",
            "operator",
            &["--parent", "h5bp", "--path", "migrated"]
        )
        .status
        .success()
    );
    change(json!({"path": "internal"}));
    assert!(
        !ingest(&nested_arg, "283", "operator", &["--path", "collision"])
            .status
            .success()
    );
    change(json!({"parent_id": 286}));
    assert!(
        !ingest(&nested_arg, "283", "operator", &["--path", "cycle"])
            .status
            .success()
    );
    change(json!({"require_two_factor_authentication": true, "two_factor_grace_period": 3}));
    assert!(
        imported(ingest(&nested_arg, "283", "operator", &["--path", "mfa"]))
            .contains("Imported 4 private groups")
    );
    let mfa_child = gl.get("/api/v4/groups/mfa%2Fprivate");
    assert_eq!(mfa_child["require_two_factor_authentication"], json!(true));
    assert_eq!(mfa_child["two_factor_grace_period"], json!(3));
    assert!(
        imported(ingest(&nested_arg, "283", "operator", &["--path", "mfa"]))
            .contains("4 previously imported")
    );
    change(json!({"require_two_factor_authentication": true, "two_factor_grace_period": -1}));
    assert!(
        !ingest(&nested_arg, "283", "operator", &["--path", "invalid-mfa"])
            .status
            .success()
    );
    let listed: Value = gl.get("/api/v4/groups");
    let forbidden = ["collision", "cycle", "invalid-mfa"];
    assert!(
        listed
            .as_array()
            .unwrap()
            .iter()
            .all(|group| !forbidden.contains(&group["path"].as_str().unwrap()))
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables and Git"]
fn preserves_sparse_group_ids_and_rejects_personal_collisions() {
    use std::process::{Command, Stdio};
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let create = |name| {
        assert!(
            db.forge()
                .args(["create-user", name])
                .stdout(Stdio::null())
                .status()
                .unwrap()
                .success()
        );
    };
    create("operator");
    let sql = |statement: &str| {
        String::from_utf8(checked(Command::new("psql").args([
            "-XAtqw",
            "-v",
            "ON_ERROR_STOP=1",
            "-d",
            db.dsn.as_str(),
            "-c",
            statement,
        ])))
        .unwrap()
        .trim()
        .to_owned()
    };
    let snapshot = || {
        sql("SELECT json_build_array(
       (SELECT json_agg(json_build_array(id,full_path,traversal_ids,personal_owner) ORDER BY id) FROM namespaces),
       (SELECT count(*) FROM namespace_routes),(SELECT count(*) FROM group_members),
       (SELECT count(*) FROM gitlab_group_imports),(SELECT count(*) FROM gitlab_group_nodes),
       (SELECT json_build_array(last_value,is_called) FROM namespaces_id_seq))")
    };
    let personal: i64 = sql("SELECT id FROM namespaces WHERE personal_owner='operator'")
        .parse()
        .unwrap();
    let tree = root.path().join("tree");
    fs::create_dir(&tree).unwrap();
    let import = |slug: &str, parent: i64, child: i64, flags: &[&str]| {
        fs::write(tree.join("_all.ndjson"), format!("{child}\n{parent}\n")).unwrap();
        for row in [
            json!({"id":parent,"name":slug,"path":slug,"parent_id":null}),
            json!({"id":child,"name":"Leaf","path":"leaf","parent_id":parent}),
        ] {
            fs::write(tree.join(format!("{}.json", row["id"])), row.to_string()).unwrap();
        }
        db.forge()
            .args(["import-groups", "--owner", "operator", "--source"])
            .arg(&tree)
            .arg("--source-root")
            .arg(parent.to_string())
            .args(flags)
            .output()
            .unwrap()
    };
    let strict = ["--preserve-source-group-ids", "--source-instance", "ce-lab"];
    let reject = |slug: &str, parent, child, opts: &[&str]| {
        let before = snapshot();
        let out = import(slug, parent, child, opts);
        assert!(!out.status.success());
        assert_eq!(snapshot(), before);
    };
    let replay = || {
        let result = import("free", 101, 4_294_967_301, &strict);
        assert!(
            result.status.success(),
            "{}",
            String::from_utf8_lossy(&result.stderr)
        );
    };
    {
        let (_app, _) = crate::serve(db.forge(), root.path());
        reject("free", 101, 4_294_967_301, &strict);
    }
    reject("collision", 202, personal, &strict);
    reject("limit", 303, i64::MAX, &strict);
    reject("label", 404, 405, &strict[..1]);
    reject("label", 404, 405, &strict[1..]);
    replay();
    assert_eq!(
        sql("SELECT n.id,n.full_path,n.traversal_ids,n.visibility
        FROM namespaces n JOIN namespace_routes r ON n.id=r.namespace_id AND n.full_path=r.full_path
        JOIN gitlab_group_nodes k ON k.namespace_id=n.id AND k.source_group=n.id
        WHERE k.root_namespace_id=101 ORDER BY n.id"),
        "101|free|{101}|private\n4294967301|free/leaf|{101,4294967301}|private"
    );
    let saved = snapshot();
    replay();
    assert_eq!(snapshot(), saved);
    // A restored sequence can lag the rows even when all receipts survived.
    sql("ALTER SEQUENCE namespaces_id_seq RESTART WITH 101");
    replay();
    assert_eq!(snapshot(), saved);
    reject(
        "free",
        101,
        4_294_967_301,
        &[
            "--preserve-source-group-ids",
            "--source-instance",
            "another",
        ],
    );
    reject("free", 101, 4_294_967_301, &[]);
    reject("overlap", 111, 4_294_967_301, &strict);
    assert!(import("lower", 19, 43, &strict).status.success());
    let nested = |path: &'static str| [strict[0], strict[1], strict[2], "--parent", path];
    assert!(import("tree", 501, 502, &nested("lower")).status.success());
    // Renaming the same destination keeps the attachment valid.
    sql(
        "UPDATE namespaces SET path=CASE WHEN id=19 THEN 'renamed' ELSE path END,
         full_path=regexp_replace(full_path,'^lower','renamed') WHERE 19=ANY(traversal_ids)",
    );
    let renamed = snapshot();
    assert!(
        import("tree", 501, 502, &nested("renamed"))
            .status
            .success()
    );
    assert_eq!(snapshot(), renamed);
    // Move the complete imported subtree to another group owned by the same user.
    sql(
        "UPDATE namespaces SET parent_id=CASE WHEN id=501 THEN 101 ELSE parent_id END,
         full_path=regexp_replace(full_path,'^renamed/','free/'),
         traversal_ids=array_replace(traversal_ids,19::bigint,101::bigint)
         WHERE 501=ANY(traversal_ids)",
    );
    assert_eq!(
        sql("SELECT full_path,traversal_ids FROM namespaces WHERE id=502"),
        "free/tree/leaf|{101,501,502}"
    );
    reject("tree", 501, 502, &nested("free"));
    create("after");
    assert_eq!(
        sql("SELECT id FROM namespaces WHERE personal_owner='after'"),
        "4294967302"
    );
    assert_eq!(
        sql("SELECT id FROM namespaces WHERE personal_owner='operator'"),
        personal.to_string()
    );
    assert!(import("legacy", 77, 88, &[]).status.success());
    let mapped = snapshot();
    assert!(import("legacy", 77, 88, &[]).status.success());
    assert_eq!(snapshot(), mapped);
    reject("legacy", 77, 88, &strict);
    reject("another", 77, 88, &strict);
    sql("DELETE FROM gitlab_group_nodes WHERE root_namespace_id=101 AND source_group=4294967301");
    reject("free", 101, 4_294_967_301, &strict);
}
