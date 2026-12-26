use super::{Api, GitAccount, Postgres, serve};
use serde_json::json;

#[test]
#[ignore = "requires PostgreSQL, Git and curl"]
fn badge_previews_filters_and_edits_respect_the_owning_scope() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let (_server, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "owner");
    let peer = GitAccount::create(&db, root.path(), &base, "peer");
    let api = Api::new(&base, &owner);
    let developer = Api::new(&base, &peer);
    let project = api.post(
        "/api/v4/projects",
        json!({"name":"Example project","visibility":"private"}),
    );
    let group = api.post(
        "/api/v4/groups",
        json!({"name":"Paper","path":"paper","visibility":"private"}),
    );
    let atlas = json!({"name":"Atlas","link_url":"https://example.org/atlas","image_url":"https://example.org/chart.svg"});
    for (kind, id) in [("project", &project["id"]), ("group", &group["id"])] {
        let scope = format!("/api/v4/{kind}s/{id}");
        let badges = format!("{scope}/badges");
        let preview = format!(
            "{badges}/render?link_url=https%3A%2F%2Fexample.org%2Fatlas&image_url=https%3A%2F%2Fexample.org%2Fchart.svg"
        );
        developer.expect("GET", &badges, None, 404);
        api.post(
            &format!("{scope}/members"),
            json!({"user_id":developer.get("/api/v4/user")["id"],"access_level":30}),
        );
        developer.expect("POST", &badges, Some(atlas.clone()), 403);
        developer.expect("GET", &preview, None, 403);
        api.expect(
            "POST",
            &badges,
            Some(json!({"link_url":"bad","image_url":"bad"})),
            400,
        );
        assert_eq!(
            api.get(&preview),
            json!({
                "name":null,"link_url":atlas["link_url"],"image_url":atlas["image_url"],
                "rendered_link_url":atlas["link_url"],"rendered_image_url":atlas["image_url"]
            })
        );
        assert_eq!(api.get(&badges), json!([]));
        let saved = api.post(&badges, atlas.clone());
        assert_eq!(saved["kind"], kind);
        assert_eq!(saved["name"], "Atlas");
        assert_eq!(saved["rendered_link_url"], atlas["link_url"]);
        assert_eq!(saved["rendered_image_url"], atlas["image_url"]);
        let detail = format!("{badges}/{}", saved["id"].as_i64().unwrap());
        assert_eq!(developer.get(&detail), saved);
        assert_eq!(api.get(&format!("{badges}?name=Atlas")), json!([saved]));
        assert_eq!(api.get(&format!("{badges}?name=atlas")), json!([]));
        let renamed = api.put(&detail, json!({"name":"Atlas Blue"}));
        assert_eq!(renamed["name"], "Atlas Blue");
        assert_eq!(api.get(&detail), renamed);
        assert_eq!(api.get(&format!("{badges}?name=Atlas")), json!([]));
        assert_eq!(
            api.get(&format!("{badges}?name=Atlas%20Blue")),
            json!([renamed])
        );
        developer.expect("DELETE", &detail, None, 403);
        api.expect("DELETE", &detail, None, 204);
        api.expect("GET", &detail, None, 404);
        assert_eq!(api.get(&badges), json!([]));
    }
    let nested = api.post(
        "/api/v4/projects",
        json!({
            "name":"New atlas","path":"atlas","namespace_id":group["id"],"visibility":"private",
            "initialize_with_readme":true,"default_branch":"main"
        }),
    );
    let inherited = api.post(
        "/api/v4/groups/paper/badges",
        json!({
            "name":"Shared","link_url":"https://example.org/%{project_path}/%{project_title}",
            "image_url":"https://example.org/%{project_id}/%{default_branch}.svg"
        }),
    );
    let list = format!("/api/v4/projects/{}/badges", nested["id"]);
    let rows = api.get(&list);
    assert_eq!(rows, json!([inherited]));
    assert_eq!(
        rows[0]["rendered_link_url"],
        "https://example.org/paper/atlas/New%20atlas"
    );
    assert_eq!(
        rows[0]["rendered_image_url"],
        format!("https://example.org/{}/main.svg", nested["id"])
    );
    let foreign = format!("{list}/{}", inherited["id"]);
    api.expect("PUT", &foreign, Some(json!({"name":"Changed"})), 404);
    api.expect("DELETE", &foreign, None, 404);
    assert_eq!(api.get(&list), rows);
}
