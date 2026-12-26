use super::{Api, GitAccount, Postgres, request, serve};
use serde_json::{Value, json};
use std::fs;

#[test]
#[ignore = "requires PostgreSQL, Git and curl"]
fn group_uploads_share_storage_without_crossing_scopes() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let (_server, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "owner");
    let peer = GitAccount::create(&db, root.path(), &base, "peer");
    let api = Api::new(&base, &owner);
    let guest = Api::new(&base, &peer);
    let group = api.post(
        "/api/v4/groups",
        json!({"name":"Paper","path":"paper","visibility":"private"}),
    );
    let project = api.post(
        "/api/v4/projects",
        json!({"name":"Control","visibility":"private"}),
    );
    let scope = format!("/api/v4/groups/{}", group["id"]);
    let uploads = format!("{scope}/uploads");
    let control = format!("/api/v4/projects/{}/uploads", project["id"]);
    assert_eq!(api.get(&uploads), json!([]));
    let upload = |path: &str, name: &str, content: &str| {
        let file = root.path().join(name);
        fs::write(&file, content).unwrap();
        let form = format!("file=@{};type=text/plain", file.display());
        let (status, body) = request(&base, path, &["--header", &owner.private, "--form", &form]);
        assert_eq!(status, 201, "{body}");
        serde_json::from_str::<Value>(&body).unwrap()
    };
    let notes = upload(&uploads, "notes.txt", "local paper\n");
    let blue = upload(&uploads, "blue sky.txt", "blue sky\n");
    let list = api.get("/api/v4/groups/paper/uploads");
    assert_eq!(list.as_array().unwrap().len(), 2);
    assert_eq!(list[0]["id"], blue["id"]);
    assert_eq!(list[0]["filename"], "blue_sky.txt");
    assert_eq!(list[1]["id"], notes["id"]);
    assert_eq!(list[1]["size"], 12);
    assert_eq!(list[1]["uploaded_by"]["username"], "owner");
    assert_eq!(
        api.get(&format!("{uploads}?per_page=1&page=2")),
        json!([list[1]])
    );
    let by_name = |file: &Value| format!("{scope}{}", file["url"].as_str().unwrap());
    let by_id = |file: &Value| format!("{uploads}/{}", file["id"]);
    for (file, content) in [(&notes, "local paper\n"), (&blue, "blue sky\n")] {
        let url = file["url"].as_str().unwrap();
        let full = format!("/-/group/{}{url}", group["id"]);
        assert_eq!(file["full_path"], full);
        assert_eq!(
            file["markdown"],
            format!("[{}]({url})", file["alt"].as_str().unwrap())
        );
        for _ in 0..2 {
            for path in [by_id(file), by_name(file)] {
                assert_eq!(api.expect("GET", &path, None, 200), content);
                guest.expect("GET", &path, None, 404);
            }
            assert_eq!(
                request(&base, &full, &["--header", &owner.bearer]),
                (200, content.to_owned())
            );
        }
        api.expect("GET", &format!("{control}/{}", file["id"]), None, 404);
    }
    api.post(
        &format!("{scope}/members"),
        json!({"user_id":guest.get("/api/v4/user")["id"],"access_level":10}),
    );
    guest.expect("GET", &uploads, None, 403);
    guest.expect("GET", &by_id(&notes), None, 403);
    guest.expect("DELETE", &by_name(&notes), None, 403);
    assert_eq!(
        guest.expect("GET", &by_name(&notes), None, 200),
        "local paper\n"
    );
    let project_file = upload(&control, "notes.txt", "project\n");
    api.expect("GET", &by_id(&project_file), None, 404);
    api.expect("DELETE", &by_id(&notes), None, 204);
    api.expect("DELETE", &by_name(&blue), None, 204);
    for file in [&notes, &blue] {
        api.expect("GET", &by_id(file), None, 404);
        api.expect("GET", &by_name(file), None, 404);
    }
    assert_eq!(api.get(&uploads), json!([]));
    assert_eq!(
        api.expect(
            "GET",
            &format!("{control}/{}", project_file["id"]),
            None,
            200
        ),
        "project\n"
    );
}
