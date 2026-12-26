use super::{
    Postgres, checked,
    deploy_keys::{api, auth_for},
    serve,
};
use serde_json::json;
use std::process::Command;

#[test]
#[ignore = "requires PostgreSQL, Git and curl"]
fn sharing_caps_inherited_roles_and_rechecks_the_link_after_restart() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let member = auth_for(&db, "member");
    let reader = auth_for(&db, "reader");
    let (app, base) = serve(db.forge(), root.path());
    let get = |base: &str, user, path: &str, code| api(base, path, user, "GET", None, code);
    let post = |path: &str, value| api(&base, path, &owner, "POST", Some(value), 201);
    let id = get(&base, &member, "/api/v4/user", 200)["id"].clone();
    let reader_id = get(&base, &reader, "/api/v4/user", 200)["id"].clone();
    let project = post(
        "/api/v4/projects",
        json!({
            "name":"library","initialize_with_readme":true,"visibility":"private"
        }),
    );
    assert_eq!(project["empty_repo"], false);
    let empty = post(
        "/api/v4/projects",
        json!({"name":"empty","visibility":"private"}),
    );
    assert_eq!(empty["empty_repo"], true);
    assert_eq!(empty.get("readme_url"), Some(&json!(null)));
    let path = format!("/api/v4/projects/{}", project["id"]);
    let group = post(
        "/api/v4/groups",
        json!({"name":"team","path":"team","visibility":"private"}),
    );
    let child = post(
        "/api/v4/groups",
        json!({
            "name":"tools","path":"tools","visibility":"private","parent_id":group["id"]
        }),
    );
    let team = format!("/api/v4/groups/{}", group["id"]);
    let tools = format!("/api/v4/groups/{}", child["id"]);
    let share = format!("{path}/share");
    let revoke = format!("{share}/{}", child["id"]);
    let direct = format!("{path}/members/{id}");
    let effective = format!("{path}/members/all/{id}");
    let branch = format!("{path}/repository/branches/main");
    post(
        &format!("{team}/members"),
        json!({"user_id":id,"access_level":30}),
    );
    post(
        &format!("{path}/members"),
        json!({"user_id":reader_id,"access_level":20}),
    );
    let input = json!({"group_id":child["id"],"group_access":20,"expires_at":"2099-02-01"});
    api(&base, &share, &reader, "POST", Some(input.clone()), 403);
    get(&base, &member, &path, 404);
    let link = post(&share, input.clone());
    assert_eq!(link["project_id"], project["id"]);
    assert_eq!(link["expires_at"], "2099-02-01");
    api(&base, &share, &owner, "POST", Some(input.clone()), 409);
    assert_eq!(
        get(&base, &owner, &path, 200)["shared_with_groups"],
        json!([{
            "group_id": child["id"],"group_name":"tools","group_full_path":"team/tools",
            "group_access_level":20,"expires_at":"2099-02-01"
        }])
    );
    assert_eq!(
        get(&base, &reader, &path, 200)["shared_with_groups"],
        json!([])
    );
    get(&base, &reader, &tools, 404);
    get(&base, &owner, &direct, 404);
    let granted = get(&base, &owner, &effective, 200);
    assert_eq!(granted["access_level"], 20);
    assert_eq!(granted["expires_at"], "2099-02-01");
    assert_eq!(get(&base, &member, &branch, 200)["can_push"], false);
    let shared = format!("{tools}/projects/shared");
    assert_eq!(get(&base, &member, &shared, 200)[0]["id"], project["id"]);
    assert_eq!(
        get(
            &base,
            &member,
            &format!("{tools}/projects?with_shared=false"),
            200
        ),
        json!([])
    );
    api(&base, &revoke, &member, "DELETE", None, 403);
    drop(app);
    let (_app, base) = serve(db.forge(), root.path());
    assert_eq!(get(&base, &member, &branch, 200)["can_push"], false);
    api(
        &base,
        &format!("{team}/members/{id}"),
        &owner,
        "PUT",
        Some(json!({"access_level":10})),
        200,
    );
    assert_eq!(get(&base, &owner, &effective, 200)["access_level"], 10);
    api(&base, &revoke, &owner, "DELETE", None, 204);
    api(&base, &revoke, &owner, "DELETE", None, 404);
    get(&base, &member, &path, 404);
    assert_eq!(get(&base, &member, &shared, 200), json!([]));
    api(&base, &share, &owner, "POST", Some(input), 201);
    api(
        &base,
        &format!("{path}/members"),
        &owner,
        "POST",
        Some(json!({"user_id":id,"access_level":30})),
        201,
    );
    api(&base, &revoke, &owner, "DELETE", None, 204);
    assert_eq!(get(&base, &owner, &effective, 200)["access_level"], 30);
    api(&base, &direct, &owner, "DELETE", None, 204);
    api(
        &base,
        &share,
        &owner,
        "POST",
        Some(json!({"group_id":child["id"],"group_access":30})),
        201,
    );
    get(&base, &member, &path, 200);
    checked(Command::new("psql").args([
        "-XqAt",
        "-v",
        "ON_ERROR_STOP=1",
        db.dsn.as_str(),
        "-c",
        "UPDATE project_group_links SET expires_at=(now() AT TIME ZONE 'UTC')::date",
    ]));
    get(&base, &member, &path, 404);
    get(&base, &owner, &effective, 404);
    assert_eq!(
        get(&base, &owner, &path, 200)["shared_with_groups"],
        json!([])
    );
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl or a disposable CE with two users"]
fn empty_project_readme_is_explicit_null_for_code_readers() {
    super::paired::with_project(
        json!({"visibility":"private","initialize_with_readme":false,"default_branch":"main"}),
        |base, owner, reader, project| {
            let path = format!("/api/v4/projects/{}", project["id"]);
            let check = |row: &serde_json::Value| {
                assert_eq!(row["empty_repo"], true);
                assert_eq!(row.get("readme_url"), Some(&json!(null)));
            };
            check(project);
            check(&api(base, &path, owner, "GET", None, 200));
            api(base, &path, reader, "GET", None, 404);
            let peer = api(base, "/api/v4/user", reader, "GET", None, 200);
            api(
                base,
                &format!("{path}/members"),
                owner,
                "POST",
                Some(json!({"user_id":peer["id"],"access_level":20})),
                201,
            );
            check(&api(base, &path, reader, "GET", None, 200));
            check(&api(base, &path, owner, "GET", None, 200));
        },
    );
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl or a disposable CE with two users"]
fn populated_project_readme_agrees_by_id_path_and_list() {
    super::paired::with_project(
        json!({"visibility":"private","initialize_with_readme":true,"default_branch":"main",
               "auto_devops_enabled":false,"builds_access_level":"disabled"}),
        |base, owner, reader, project| {
            let full = project["path_with_namespace"].as_str().unwrap();
            let slug = project["path"].as_str().unwrap();
            let id = format!("/api/v4/projects/{}", project["id"]);
            let path = format!("/api/v4/projects/{}", full.replace('/', "%2F"));
            api(base, &id, reader, "GET", None, 404);
            let peer = api(base, "/api/v4/user", reader, "GET", None, 200);
            api(
                base,
                &format!("{id}/members"),
                owner,
                "POST",
                Some(json!({"user_id":peer["id"],"access_level":20})),
                201,
            );
            let expected = format!("/{full}/-/blob/main/README.md");
            for actor in [owner, reader] {
                let simple = api(
                    base,
                    &format!("/api/v4/projects?search={slug}&simple=true"),
                    actor,
                    "GET",
                    None,
                    200,
                );
                let found = |list: &serde_json::Value| {
                    let rows = list.as_array().unwrap();
                    assert_eq!(rows.len(), 1);
                    assert_eq!(rows[0]["id"], project["id"]);
                    rows[0].clone()
                };
                let expected_url = found(&simple)["readme_url"].clone();
                assert_eq!(
                    url::Url::parse(expected_url.as_str().unwrap())
                        .unwrap()
                        .path(),
                    expected
                );
                let list = api(
                    base,
                    &format!("/api/v4/projects?search={slug}"),
                    actor,
                    "GET",
                    None,
                    200,
                );
                for detail in [
                    api(base, &id, actor, "GET", None, 200),
                    api(base, &path, actor, "GET", None, 200),
                    found(&list),
                ] {
                    assert_eq!(detail["id"], project["id"]);
                    assert_eq!(detail["readme_url"], expected_url);
                }
            }
        },
    );
}
