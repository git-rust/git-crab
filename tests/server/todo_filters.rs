use super::{Api, GitAccount, Postgres, serve};
use serde_json::{Value, json};

fn count(api: Api<'_>, query: &str) -> usize {
    api.get(&format!("/api/v4/todos{query}"))
        .as_array()
        .unwrap()
        .len()
}

/// A private project with one issue on the owner's to-do list.
fn reminder(api: Api<'_>, name: &str, namespace: Option<&Value>) -> Value {
    let mut project = json!({"name":name, "visibility":"private"});
    if let Some(namespace) = namespace {
        project["namespace_id"] = namespace["id"].clone();
    }
    let project = api.post("/api/v4/projects", project);
    let root = format!("/api/v4/projects/{}/issues", project["id"]);
    let issue = api.post(&root, json!({"title":name}));
    api.post(&format!("{root}/{}/todo", issue["iid"]), json!({}));
    project
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl"]
fn todo_lists_reject_unknown_values_and_stay_inside_the_group() {
    let root = tempfile::tempdir().unwrap();
    let postgres = Postgres::start(root.path());
    let (_app, base) = serve(postgres.forge(), root.path());
    let owner = GitAccount::create(&postgres, root.path(), &base, "owner");
    let api = Api::new(&base, &owner);
    let group = |path: &str, parent: Option<&Value>| {
        let mut group = json!({"name":path, "path":path, "visibility":"private"});
        if let Some(parent) = parent {
            group["parent_id"] = parent["id"].clone();
        }
        api.post("/api/v4/groups", group)
    };
    let parent = group("parent", None);
    let child = group("child", Some(&parent));
    let empty = group("empty", None);
    let personal = reminder(api, "personal", None);
    reminder(api, "direct", Some(&parent));
    reminder(api, "nested", Some(&child));

    let in_group = |group: &Value| format!("?group_id={}", group["id"]);
    assert_eq!(count(api, ""), 3);
    assert_eq!(count(api, &in_group(&parent)), 2);
    assert_eq!(count(api, &in_group(&child)), 1);
    assert_eq!(count(api, &in_group(&empty)), 0);
    assert_eq!(count(api, &in_group(&personal["namespace"])), 0);
    let both = format!("{}&project_id={}", in_group(&empty), personal["id"]);
    assert_eq!(count(api, &both), 0);

    for name in ["state", "action", "type"] {
        for request in ["GET /api/v4/todos", "POST /api/v4/todos/mark_as_done"] {
            let (method, path) = request.split_once(' ').unwrap();
            let body = api.expect(method, &format!("{path}?{name}=unknown"), None, 400);
            let body: Value = serde_json::from_str(&body).unwrap();
            assert_eq!(
                body,
                json!({"error":format!("{name} does not have a valid value")})
            );
        }
    }
    // A CE value without any reminders is a filter, not a mistake.
    assert_eq!(count(api, "?action=build_failed"), 0);
    assert_eq!(count(api, "?type=Commit"), 0);
    assert_eq!(count(api, "?type=Issue&action=marked&state=pending"), 3);

    let mark = |query: &str| {
        api.expect(
            "POST",
            &format!("/api/v4/todos/mark_as_done{query}"),
            None,
            204,
        )
    };
    mark(&in_group(&empty));
    assert_eq!(count(api, ""), 3);
    mark(&in_group(&parent));
    assert_eq!(count(api, ""), 1);
    assert_eq!(count(api, "?state=done"), 2);
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl"]
fn issue_todos_include_project_identity_and_current_issue_fields() {
    let root = tempfile::tempdir().unwrap();
    let postgres = Postgres::start(root.path());
    let (_app, base) = serve(postgres.forge(), root.path());
    let owner = GitAccount::create(&postgres, root.path(), &base, "owner");
    let api = Api::new(&base, &owner);
    let project = api.post(
        "/api/v4/projects",
        json!({"name":"Garden","path":"garden","visibility":"private","description":"Trees"}),
    );
    let project_path = format!("/api/v4/projects/{}", project["id"]);
    let project = api.get(&project_path);
    let user = api.get("/api/v4/user");
    let issues = format!("{project_path}/issues");
    let mark = |title: &str| {
        let issue = api.post(&issues, json!({"title":title}));
        let todo = api.post(&format!("{issues}/{}/todo", issue["iid"]), json!({}));
        (issue, todo)
    };
    let (cedar, first) = mark("Cedar");
    let (fir, second) = mark("Fir");
    let check = |todo: &Value, issue: &Value| {
        for key in [
            "id",
            "description",
            "name",
            "name_with_namespace",
            "path",
            "path_with_namespace",
            "created_at",
        ] {
            assert_eq!(todo["project"].get(key).unwrap(), &project[key], "{key}");
        }
        let target = &todo["target"];
        for key in [
            "id",
            "iid",
            "author",
            "assignees",
            "labels",
            "milestone",
            "state",
            "web_url",
        ] {
            assert_eq!(target.get(key).unwrap(), &issue[key], "{key}");
        }
        let url = format!("{base}{issues}/{}", issue["iid"]);
        assert_eq!(target["_links"]["self"], url);
        assert_eq!(target["_links"]["notes"], format!("{url}/notes"));
        assert_eq!(
            target["_links"]["award_emoji"],
            format!("{url}/award_emoji")
        );
        assert_eq!(target["_links"]["project"], format!("{base}{project_path}"));
        assert_eq!(
            target["_links"].get("closed_as_duplicate_of"),
            Some(&Value::Null)
        );
    };
    check(&first, &cedar);
    check(&second, &fir);
    let list = format!(
        "/api/v4/todos?project_id={}&type=Issue&action=marked&author_id={}",
        project["id"], user["id"]
    );
    let pending = api.get(&format!("{list}&state=pending"));
    assert_eq!(pending, json!([second, first]));
    let cedar = api.put(
        &format!("{issues}/{}", cedar["iid"]),
        json!({"assignee_id":user["id"], "labels":"evergreen","state_event":"close"}),
    );
    let done = api.post(
        &format!("/api/v4/todos/{}/mark_as_done", first["id"]),
        json!({}),
    );
    check(&done, &cedar);
    assert_eq!(done["state"], "done");
    assert_eq!(api.get(&format!("{list}&state=done")), json!([done]));
    assert_eq!(api.get(&format!("{list}&state=pending")), json!([second]));
}
