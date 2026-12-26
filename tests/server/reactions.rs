use super::{Api, GitAccount, Postgres, serve};
use serde_json::{Value, json};

fn with_project(check: impl FnOnce(Api<'_>, Api<'_>, &str)) {
    let root = tempfile::tempdir().unwrap();
    let postgres = Postgres::start(root.path());
    let (_app, base) = serve(postgres.forge(), root.path());
    let owner = GitAccount::create(&postgres, root.path(), &base, "owner");
    let other = GitAccount::create(&postgres, root.path(), &base, "reader");
    let owner = Api::new(&base, &owner);
    let other = Api::new(&base, &other);
    let project = owner.post(
        "/api/v4/projects",
        json!({"name":"reactions","visibility":"private"}),
    );
    check(owner, other, &format!("/api/v4/projects/{}", project["id"]));
}

fn react(api: Api<'_>, path: &str, kind: &str, target: &Value) -> String {
    assert_eq!(api.get(path), json!([]));
    let payload = json!({"name":"tada"});
    let award = api.post(path, payload.clone());
    assert_eq!(award["name"], "tada");
    assert_eq!(award["awardable_type"], kind);
    assert_eq!(award["awardable_id"], *target);
    let item = format!("{path}/{}", award["id"]);
    assert_eq!(api.get(&item), award);
    api.expect("POST", path, Some(payload), 404);
    assert_eq!(api.get(path), json!([award]));
    item
}

fn remove(api: Api<'_>, path: &str, item: &str) {
    api.expect("DELETE", item, None, 204);
    api.expect("GET", item, None, 404);
    assert_eq!(api.get(path), json!([]));
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl"]
fn api_failure_keeps_fixture_data_out_of_diagnostics() {
    with_project(|owner, other, project| {
        let issue = owner.post(
            &format!("{project}/issues"),
            json!({"title":"dummy-body-value"}),
        );
        let path = format!(
            "{project}/issues/{}?fixture=dummy-query-value",
            issue["iid"]
        );
        other.expect("GET", &path, None, 404);
        assert!(owner.get(&path)["title"] == "dummy-body-value");

        let Err(failure) = std::panic::catch_unwind(|| owner.expect("GET", &path, None, 404))
        else {
            panic!("a mismatched HTTP status must fail the fixture");
        };
        let message = failure.downcast_ref::<String>().unwrap();
        assert!(message.contains("expected HTTP 404"));
        assert!(message.contains("received HTTP 200"));
        assert!(!message.contains(project));
        assert!(!message.contains("dummy-query-value"));
        assert!(!message.contains("dummy-body-value"));
    });
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl"]
fn issue_comment_reactions_follow_the_parent_and_internal_note_permissions() {
    with_project(|owner, other, project| {
        let issues = format!("{project}/issues");
        let issue = owner.post(&issues, json!({"title":"Review the text"}));
        let other_issue = owner.post(&issues, json!({"title":"Other"}));
        let root = format!("{issues}/{}", issue["iid"]);
        let notes = format!("{root}/notes");
        let note = owner.post(&notes, json!({"body":"Checked the text"}));
        let hidden = owner.post(&notes, json!({"body":"Private","internal":true}));
        let path = format!("{notes}/{}/award_emoji", note["id"]);
        let private = format!("{notes}/{}/award_emoji", hidden["id"]);
        let parent = format!("{root}/award_emoji");
        let parent_item = react(owner, &parent, "Issue", &issue["id"]);
        let item = react(owner, &path, "Note", &note["id"]);
        let wrong = format!(
            "{issues}/{}/notes/{}/award_emoji",
            other_issue["iid"], note["id"]
        );
        owner.expect("GET", &wrong, None, 404);
        owner.expect("POST", &wrong, Some(json!({"name":"heart"})), 404);
        other.expect("GET", &item, None, 404);
        let id = other.get("/api/v4/user")["id"].clone();
        owner.post(
            &format!("{project}/members"),
            json!({"user_id":id,"access_level":10}),
        );
        assert_eq!(other.get(&item), owner.get(&item));
        other.expect("DELETE", &item, None, 401);
        let secret = react(owner, &private, "Note", &hidden["id"]);
        other.expect("GET", &private, None, 404);
        other.expect("GET", &secret, None, 404);
        other.expect("POST", &private, Some(json!({"name":"heart"})), 404);
        owner.put(&root, json!({"confidential":true}));
        other.expect("GET", &item, None, 404);
        other.expect("POST", &path, Some(json!({"name":"heart"})), 404);
        remove(owner, &private, &secret);
        remove(owner, &path, &item);
        remove(owner, &parent, &parent_item);
    });
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl"]
fn snippet_reactions_are_scoped_to_the_snippet_or_its_own_comment() {
    with_project(|owner, other, project| {
        let snippets = format!("{project}/snippets");
        let create = |title: &str| {
            owner.post(
                &snippets,
                json!({
                    "title":title,"visibility":"private",
                    "files":[{"file_path":"project.txt","content":"One line"}]
                }),
            )
        };
        let snippet = create("Project");
        let another = create("Other");
        let root = format!("{snippets}/{}", snippet["id"]);
        let note = owner.post(&format!("{root}/notes"), json!({"body":"Comment"}));
        let path = format!("{root}/award_emoji");
        let comment = format!("{root}/notes/{}/award_emoji", note["id"]);
        let wrong = format!(
            "{snippets}/{}/notes/{}/award_emoji",
            another["id"], note["id"]
        );
        let item = react(owner, &path, "Snippet", &snippet["id"]);
        let reply = react(owner, &comment, "Note", &note["id"]);
        owner.expect("GET", &wrong, None, 404);
        owner.expect("POST", &wrong, Some(json!({"name":"heart"})), 404);
        for collection in [&path, &comment] {
            other.expect("GET", collection, None, 404);
            other.expect("POST", collection, Some(json!({"name":"heart"})), 404);
        }
        let id = other.get("/api/v4/user")["id"].clone();
        owner.post(
            &format!("{project}/members"),
            json!({"user_id":id,"access_level":10}),
        );
        assert_eq!(other.get(&item), owner.get(&item));
        assert_eq!(other.get(&reply), owner.get(&reply));
        other.expect("DELETE", &item, None, 401);
        other.expect("DELETE", &reply, None, 401);
        owner.put(project, json!({"snippets_enabled":false}));
        owner.expect("GET", &path, None, 403);
        owner.expect("POST", &comment, Some(json!({"name":"heart"})), 403);
        owner.put(project, json!({"snippets_enabled":true}));
        remove(owner, &comment, &reply);
        assert_eq!(owner.get(&path).as_array().unwrap().len(), 1);
        remove(owner, &path, &item);
    });
}
