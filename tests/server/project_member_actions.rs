use super::{Api, GitAccount, Postgres, serve};
use serde_json::json;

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
