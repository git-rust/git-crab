use super::{Api, GitAccount, Postgres, serve};
use serde_json::{Value, json};

#[test]
#[ignore = "requires PostgreSQL, Git and curl"]
fn markdown_api_renders_gfm_and_names_a_missing_text() {
    let root = tempfile::tempdir().unwrap();
    let postgres = Postgres::start(root.path());
    let (_app, base) = serve(postgres.forge(), root.path());
    let owner = GitAccount::create(&postgres, root.path(), &base, "owner");
    let api = Api::new(&base, &owner);
    let project = api.post(
        "/api/v4/projects",
        json!({"name":"preview", "visibility":"private"}),
    );
    let render = |text: &str| {
        let request = json!({"gfm":true, "project":project["path_with_namespace"], "text":text});
        api.post("/api/v4/markdown", request)["html"]
            .as_str()
            .unwrap()
            .to_owned()
    };

    let table = render("| one | two |\n| --- | --- |\n| New | Updated |");
    assert!(table.contains("<th>one</th><th>two</th>"));
    assert!(table.contains("<td>New</td><td>Updated</td>"));
    let tasks = render("- [x] one\n- [ ] two");
    assert_eq!(tasks.matches(r#"type="checkbox""#).count(), 2);
    assert_eq!(tasks.matches(r#"checked="""#).count(), 1);
    assert!(render("~~local~~ paper").contains("<del>local</del> paper"));
    assert!(render("**local** paper").contains("<strong>local</strong>"));

    let body = api.expect("POST", "/api/v4/markdown", Some(json!({})), 400);
    let body: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(body, json!({"error":"text is missing"}));
}
