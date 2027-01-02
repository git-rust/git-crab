use super::{
    Postgres, checked,
    deploy_keys::{api, auth_for},
    serve,
};
use serde_json::json;
use std::process::Command;

#[test]
#[ignore = "requires PostgreSQL, Git and curl or a disposable CE with two users"]
fn project_links_follow_feature_settings_and_survive_pagination() {
    super::paired::with_project(
        json!({"visibility":"private","issues_access_level":"enabled","merge_requests_access_level":"enabled"}),
        |base, owner, reader, project| {
            let path = format!("/api/v4/projects/{}", project["id"]);
            let slug = project["path"].as_str().unwrap();
            let full = project["path_with_namespace"]
                .as_str()
                .unwrap()
                .replace('/', "%2F");
            let list = format!("/api/v4/projects?search={slug}&page=1&per_page=1");
            let check = |row: &serde_json::Value, issues: bool, mrs: bool| {
                assert_eq!(row["id"], project["id"]);
                let links = row["_links"].as_object().expect("full project links");
                for (key, suffix) in [
                    ("self", ""),
                    ("repo_branches", "/repository/branches"),
                    ("labels", "/labels"),
                    ("events", "/events"),
                    ("members", "/members"),
                ] {
                    assert_eq!(links[key], format!("{base}{path}{suffix}"), "{key}");
                }
                for (key, enabled) in [("issues", issues), ("merge_requests", mrs)] {
                    if enabled {
                        assert_eq!(links[key], format!("{base}{path}/{key}"));
                    } else {
                        assert!(!links.contains_key(key), "{key}");
                    }
                }
            };
            check(project, true, true);
            let user = api(base, "/api/v4/user", reader, "GET", None, 200);
            api(
                base,
                &format!("{path}/members"),
                owner,
                "POST",
                Some(json!({"user_id":user["id"],"access_level":20})),
                201,
            );
            for actor in [owner, reader] {
                for url in [&path, &format!("/api/v4/projects/{full}")] {
                    check(&api(base, url, actor, "GET", None, 200), true, true);
                }
                let page = api(base, &list, actor, "GET", None, 200);
                check(&page[0], true, true);
                let simple = api(
                    base,
                    &format!("{list}&simple=true"),
                    actor,
                    "GET",
                    None,
                    200,
                );
                assert_eq!(simple[0]["id"], project["id"]);
                assert!(simple[0].get("_links").is_none());
            }
            for (issues, mrs) in [("disabled", "enabled"), ("enabled", "disabled")] {
                api(
                    base,
                    &path,
                    owner,
                    "PUT",
                    Some(json!({"issues_access_level":issues,"merge_requests_access_level":mrs})),
                    200,
                );
                check(
                    &api(base, &path, reader, "GET", None, 200),
                    issues == "enabled",
                    mrs == "enabled",
                );
            }
        },
    );
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl"]
fn sharing_caps_inherited_roles_and_rechecks_the_link_after_restart() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let member = auth_for(&db, "member");
    let reader = auth_for(&db, "reader");
    let sql = |statement: &str| {
        checked(Command::new("psql").args([
            "-XqAt",
            "-v",
            "ON_ERROR_STOP=1",
            db.dsn.as_str(),
            "-c",
            statement,
        ]))
    };
    sql("SELECT setval(pg_get_serial_sequence('public.projects','id')::regclass,5000000001,false)");
    let links = || sql("SELECT pg_typeof(project_id),project_id FROM public.project_group_links");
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
    assert_eq!(project["id"], json!(5_000_000_001_i64));
    assert_eq!(link["project_id"], project["id"]);
    assert_eq!(links(), b"bigint|5000000001\n");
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
    let other = format!("/api/v4/projects/{}", empty["id"]);
    post(
        &format!("{other}/members"),
        json!({"user_id":id,"access_level":20}),
    );
    for scope in [&path, &other] {
        let issue = post(
            &format!("{scope}/issues"),
            json!({"title":"Shared assignment","assignee_ids":[id]}),
        );
        assert_eq!(issue["assignees"][0]["id"], id);
    }
    let assignments = || {
        sql(
            "SELECT p.api_id FROM issue_assignees a JOIN forge_projects p ON p.id=a.project_id
             WHERE coalesce(a.member_name,a.owner_name)='member' ORDER BY p.api_id",
        )
    };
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
    let check_embedded = |base: &str| {
        let detail = get(base, &member, &tools, 200);
        assert_eq!(detail["id"], child["id"]);
        assert_eq!(detail.get("projects"), Some(&json!([])));
        let rows = detail["shared_projects"].as_array().unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0]["id"], project["id"]);
        assert_eq!(rows[0]["namespace"]["id"], project["namespace"]["id"]);
        assert_eq!(
            rows[0]["path_with_namespace"],
            project["path_with_namespace"]
        );
        assert!(rows[0].get("permissions").is_none());
    };
    check_embedded(&base);
    drop(app);
    let (_app, base) = serve(db.forge(), root.path());
    check_embedded(&base);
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
    let retained = format!("{}\n", empty["id"]);
    assert_eq!(
        assignments(),
        format!("{}\n{retained}", project["id"]).as_bytes()
    );
    api(&base, &revoke, &owner, "DELETE", None, 204);
    assert!(links().is_empty());
    assert_eq!(assignments(), retained.as_bytes());
    assert_eq!(get(&base, &member, &other, 200)["id"], empty["id"]);
    api(&base, &revoke, &owner, "DELETE", None, 404);
    get(&base, &member, &path, 404);
    assert_eq!(get(&base, &member, &shared, 200), json!([]));
    assert_eq!(
        get(&base, &member, &tools, 200).get("shared_projects"),
        Some(&json!([]))
    );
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
    sql("UPDATE project_group_links SET expires_at=(now() AT TIME ZONE 'UTC')::date");
    get(&base, &member, &path, 404);
    get(&base, &owner, &effective, 404);
    assert_eq!(
        get(&base, &owner, &tools, 200).get("shared_projects"),
        Some(&json!([]))
    );
    assert_eq!(
        get(&base, &owner, &path, 200)["shared_with_groups"],
        json!([])
    );
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl"]
fn issue_iids_stay_with_their_projects_after_membership_revocation_and_restart()
-> std::io::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let reporter = auth_for(&db, "reporter");
    let developer = auth_for(&db, "developer");
    let (app, base) = serve(db.forge(), root.path());
    let post = |path: &str, body| api(&base, path, &owner, "POST", Some(body), 201);
    let group = post(
        "/api/v4/groups",
        json!({"name":"team","path":"team","visibility":"private"}),
    );
    let subgroup = post(
        "/api/v4/groups",
        json!({"name":"tools","path":"tools","visibility":"private","parent_id":group["id"]}),
    );
    let projects = [
        (&subgroup["id"], "compiler", "Compiler project marker"),
        (&group["id"], "guide", "Guide project marker"),
        (&subgroup["id"], "linter", "Linter project marker"),
        (&group["id"], "release", "Release project marker"),
    ]
    .map(|(namespace, name, marker)| {
        let project = post(
            "/api/v4/projects",
            json!({"namespace_id":namespace,"name":name,"visibility":"private","description":marker}),
        );
        let path = format!("/api/v4/projects/{}", project["id"]);
        (path, project["id"].clone(), marker)
    });
    let group_members = format!("/api/v4/groups/{}/members", group["id"]);
    let project_members = format!("{}/members", projects[0].0);
    let reporter_user = api(&base, "/api/v4/user", &reporter, "GET", None, 200);
    let developer_user = api(&base, "/api/v4/user", &developer, "GET", None, 200);
    post(
        &group_members,
        json!({"user_id":reporter_user["id"],"access_level":20}),
    );
    post(
        &project_members,
        json!({"user_id":developer_user["id"],"access_level":30}),
    );
    let inherited_reporter = format!("{project_members}/all/{}", reporter_user["id"]);
    let direct_developer = format!("{project_members}/{}", developer_user["id"]);
    assert_eq!(
        api(&base, &inherited_reporter, &owner, "GET", None, 200)["access_level"],
        20
    );

    let titles = ["Compiler issue marker", "Guide issue marker"];
    let posted = [0, 1].map(|index| {
        post(
            &format!("{}/issues", projects[index].0),
            json!({"title":titles[index]}),
        )
    });
    let iid = &posted[0]["iid"];
    assert!(iid.as_u64().is_some_and(|iid| iid > 0));
    assert_eq!(&posted[1]["iid"], iid);
    let issue_paths = [0, 1].map(|index| format!("{}/issues/{iid}", projects[index].0));
    let check_issue = |base: &str, actor: &tempfile::NamedTempFile, index: usize| {
        let issue = api(base, &issue_paths[index], actor, "GET", None, 200);
        assert_eq!(issue["project_id"], projects[index].1);
        assert_eq!(&issue["iid"], iid);
        assert_eq!(issue["title"], titles[index]);
    };
    let check_projects = |base: &str| {
        for (path, id, marker) in &projects {
            let detail = api(base, path, &owner, "GET", None, 200);
            assert_eq!(&detail["id"], id);
            assert_eq!(detail["description"], *marker);
            assert_eq!(detail["visibility"], "private");
        }
    };
    check_projects(&base);
    for index in 0..issue_paths.len() {
        check_issue(&base, &owner, index);
        check_issue(&base, &reporter, index);
    }
    check_issue(&base, &developer, 0);
    api(&base, &issue_paths[1], &developer, "GET", None, 404);

    api(
        &base,
        &format!("{group_members}/{}", reporter_user["id"]),
        &owner,
        "DELETE",
        None,
        204,
    );
    drop(app);
    let (_app, base) = serve(db.forge(), root.path());
    check_projects(&base);
    api(&base, &inherited_reporter, &owner, "GET", None, 404);
    assert_eq!(
        api(&base, &direct_developer, &owner, "GET", None, 200)["access_level"],
        30
    );
    for (index, path) in issue_paths.iter().enumerate() {
        check_issue(&base, &owner, index);
        api(&base, path, &reporter, "GET", None, 404);
    }
    check_issue(&base, &developer, 0);
    api(&base, &issue_paths[1], &developer, "GET", None, 404);
    Ok(())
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
            let full_path = project["path_with_namespace"].as_str().unwrap();
            let by_name = format!("/api/v4/projects/{}", full_path.replace('/', "%2F"));
            check(&api(base, &by_name, owner, "GET", None, 200));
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

            // A Guest sees repository state on a full response, without a README URL.
            api(
                base,
                &format!("{path}/members/{}", peer["id"]),
                owner,
                "PUT",
                Some(json!({"access_level":10})),
                200,
            );
            let guest = api(base, &path, reader, "GET", None, 200);
            assert!(guest.get("readme_url").is_none());
            assert!(guest.get("default_branch").is_none());
            assert_eq!(guest["empty_repo"], true);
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

#[test]
#[ignore = "requires PostgreSQL, Git and curl"]
fn readme_cache_tracks_branch_changes_deletions_and_lost_code_access() {
    use super::{Api, GitAccount};

    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "owner");
    let reader = GitAccount::create(&db, root.path(), &base, "reader");
    let owner = Api::new(&base, &owner);
    let reader = Api::new(&base, &reader);
    let project = owner.post(
        "/api/v4/projects",
        json!({"name":"guide","visibility":"private","initialize_with_readme":true,"default_branch":"main"}),
    );
    let scope = format!("/api/v4/projects/{}", project["id"]);
    let peer = reader.get("/api/v4/user")["id"].clone();
    owner.post(
        &format!("{scope}/members"),
        json!({"user_id":peer,"access_level":20}),
    );
    let rows = || {
        let listed = |suffix: &str| {
            let list = reader.get(&format!("/api/v4/projects?search=guide{suffix}"));
            assert_eq!(list[0]["id"], project["id"]);
            list[0].clone()
        };
        [reader.get(&scope), listed(""), listed("&simple=true")]
    };
    let check = |branch: &str| {
        let expected = format!("{base}/owner/guide/-/blob/{branch}/README.md");
        for row in rows() {
            assert_eq!(row["readme_url"], expected);
        }
    };
    check("main");
    // Same commit, different branch. Only the file name can be reused.
    owner.post(
        &format!("{scope}/repository/branches"),
        json!({"branch":"docs","ref":"main"}),
    );
    owner.put(&scope, json!({"default_branch":"docs"}));
    check("docs");
    owner.expect(
        "DELETE",
        &format!("{scope}/repository/files/README.md"),
        Some(json!({"branch":"docs","commit_message":"Remove guide"})),
        204,
    );
    for row in rows() {
        assert_eq!(row.get("readme_url"), Some(&json!(null)));
    }
    owner.put(&scope, json!({"default_branch":"main"}));
    check("main");
    owner.put(
        &format!("{scope}/members/{peer}"),
        json!({"access_level":10}),
    );
    let [detail, listed, simple] = rows();
    for row in [&detail, &listed, &simple] {
        assert!(row.get("readme_url").is_none());
        assert!(row.get("default_branch").is_none());
    }
    assert_eq!(detail["empty_repo"], false);
    assert_eq!(listed["empty_repo"], false);
    assert!(simple.get("empty_repo").is_none());
    assert!(owner.get(&scope)["readme_url"].is_string());
}
