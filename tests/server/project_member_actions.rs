use super::{Api, GitAccount, Postgres, request, serve};
use serde_json::{Value, json};

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_member_form_grants_preserve_roles_and_permissions() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let account = |name| GitAccount::create(&db, root.path(), &base, name);
    let owner = account("owner");
    let developer = account("developer");
    let maintainer = account("maintainer");
    let _reader = account("reader");
    let api = Api::new(&base, &owner);
    let dev_id = Api::new(&base, &developer).get("/api/v4/user")["id"].clone();
    let maint_id = Api::new(&base, &maintainer).get("/api/v4/user")["id"].clone();
    let project = api.post(
        "/api/v4/projects",
        json!({"name":"tags","visibility":"private","initialize_with_readme":true}),
    );
    let members = "/api/v4/projects/owner%2Ftags/members";
    let member = |id: &Value| format!("/api/v4/projects/{}/members/{id}", project["id"]);
    let add = |actor: &GitAccount, id: &Value, level: u32| {
        let form = format!("user_id={id}&access_level={level}");
        request(
            &base,
            members,
            &["--header", &actor.private, "--data", &form],
        )
    };

    let reader = api.post(members, json!({"username":"reader","access_level":20}));
    assert_eq!(api.get(&member(&reader["id"]))["access_level"], 20);
    let (status, body) = add(&owner, &dev_id, 30);
    assert_eq!(status, 201);
    assert_eq!(serde_json::from_str::<Value>(&body)?["access_level"], 30);
    assert_eq!(api.get(&member(&dev_id))["access_level"], 30);
    assert_eq!(add(&developer, &maint_id, 40).0, 403);
    api.expect("GET", &member(&maint_id), None, 404);
    assert_eq!(add(&owner, &maint_id, 40).0, 201);
    assert_eq!(api.get(&member(&maint_id))["access_level"], 40);
    assert_eq!(add(&owner, &dev_id, 30).0, 409);
    assert_eq!(api.get(&member(&dev_id))["access_level"], 30);
    Ok(())
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn import_checks_both_projects_and_preserves_direct_grants() -> std::io::Result<()> {
    let root = tempfile::tempdir()?;
    let postgres = Postgres::start(root.path());
    let (_app, base) = serve(postgres.forge(), root.path());
    let account = |name| GitAccount::create(&postgres, root.path(), &base, name);
    let owner = account("owner");
    let manager = account("manager");
    let _reader = account("reader");
    let _writer = account("writer");
    let _inherited = account("inherited");
    let api = Api::new(&base, &owner);
    let manager = Api::new(&base, &manager);
    let group = api.post("/api/v4/groups", json!({"name":"Team","path":"team"}))["id"].clone();
    api.post(
        &format!("/api/v4/groups/{group}/members"),
        json!({"username":"inherited","access_level":30}),
    );
    let src = api.post(
        "/api/v4/projects",
        json!({"name":"source","namespace_id":group}),
    )["id"]
        .clone();
    let dst = api.post("/api/v4/projects", json!({"name":"destination"}))["id"].clone();
    let direct = |project| format!("/api/v4/projects/{project}/members");
    let import = format!("/api/v4/projects/{dst}/import_project_members/{src}");
    let expiry = "2099-05-14";
    api.post(
        &direct(&src),
        json!({"username":"reader","access_level":20,"expires_at":expiry}),
    );
    api.post(
        &direct(&src),
        json!({"username":"writer","access_level":30}),
    );
    let writer = api.post(
        &direct(&dst),
        json!({"username":"writer","access_level":10}),
    );
    api.post(
        &direct(&dst),
        json!({"username":"manager","access_level":40}),
    );
    manager.expect("POST", &import, None, 404);
    let grant = api.post(
        &direct(&src),
        json!({"username":"manager","access_level":30}),
    );
    let membership = format!("{}/{}", direct(&src), grant["id"]);
    manager.expect("POST", &import, None, 403);
    api.put(&membership, json!({"access_level":40}));
    manager.expect(
        "POST",
        &format!("/api/v4/projects/{dst}/import_project_members/{dst}"),
        None,
        400,
    );
    for _ in 0..2 {
        assert_eq!(manager.post(&import, json!({}))["status"], "success");
    }
    let rows = api.get(&direct(&dst));
    let member = |name: &str| {
        rows.as_array()
            .and_then(|list| list.iter().find(|row| row["username"] == name))
    };
    let reader =
        member("reader").ok_or_else(|| std::io::Error::other("missing imported reader"))?;
    assert_eq!(reader["access_level"], 20);
    assert_eq!(reader["expires_at"], expiry);
    assert!(member("inherited").is_none());
    assert_eq!(
        api.get(&format!("{}/{}", direct(&dst), writer["id"]))["access_level"],
        10
    );
    api.expect("DELETE", &membership, None, 204);
    manager.expect("POST", &import, None, 404);
    manager.expect(
        "POST",
        &format!("/api/v4/projects/{src}/import_project_members/{dst}"),
        None,
        404,
    );
    Ok(())
}
