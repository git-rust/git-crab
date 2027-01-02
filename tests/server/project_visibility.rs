use super::{Postgres, checked, request, serve};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use std::{io::Write, process::Command};

#[test]
#[ignore = "requires PostgreSQL, Git and curl or a disposable CE with two users"]
fn full_project_reports_the_variable_restriction_to_project_admins() {
    use super::{deploy_keys::api, paired::with_project};

    const ROLE: &str = "ci_pipeline_variables_minimum_override_role";
    const FLAG: &str = "restrict_user_defined_variables";
    with_project(
        json!({
            "visibility":"private","initialize_with_readme":false,
            "auto_devops_enabled":false,"builds_access_level":"disabled",
            "ci_pipeline_variables_minimum_override_role":"developer"
        }),
        |base, owner, peer, project| {
            let path = format!("/api/v4/projects/{}", project["id"]);
            let check = |row: &Value, role: &str, restricted: bool| {
                assert_eq!(row[ROLE], role);
                assert_eq!(row.get(FLAG), Some(&Value::Bool(restricted)));
            };
            check(project, "developer", false);
            let user = api(base, "/api/v4/user", peer, "GET", None, 200);
            let grant = api(
                base,
                &format!("{path}/members"),
                owner,
                "POST",
                Some(json!({"user_id":user["id"],"access_level":20})),
                201,
            );
            assert_eq!(grant["access_level"], 20);
            for (role, restricted) in [
                ("maintainer", true),
                ("owner", true),
                ("no_one_allowed", true),
                ("developer", false),
            ] {
                let updated = api(
                    base,
                    &path,
                    owner,
                    "PUT",
                    Some(json!({"ci_pipeline_variables_minimum_override_role":role})),
                    200,
                );
                check(&updated, role, restricted);
                let saved = api(base, &path, owner, "GET", None, 200);
                check(&saved, role, restricted);
                let reader = api(base, &path, peer, "GET", None, 200);
                assert!(reader.get(ROLE).is_none());
                assert!(reader.get(FLAG).is_none());
            }
            let search = project["path"].as_str().unwrap();
            let list = format!("/api/v4/projects?search={search}&simple=true");
            let page = api(base, &list, owner, "GET", None, 200);
            let row = page
                .as_array()
                .unwrap()
                .iter()
                .find(|row| row["id"] == project["id"])
                .unwrap();
            assert!(row.get(ROLE).is_none());
            assert!(row.get(FLAG).is_none());
        },
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_variable_restriction_follows_the_minimum_role_and_its_visibility() {
    use super::{Api, GitAccount};

    const ROLE: &str = "ci_pipeline_variables_minimum_override_role";
    const RESTRICTED: &str = "restrict_user_defined_variables";
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "owner");
    let reporter = GitAccount::create(&db, root.path(), &base, "reporter");
    let owner = Api::new(&base, &owner);
    let reporter = Api::new(&base, &reporter);
    let group = owner.post(
        "/api/v4/groups",
        json!({"name":"swap-lab","path":"swap-lab","visibility":"private"}),
    );
    let project = owner.post(
        "/api/v4/projects",
        json!({
            "name":"sample","path":"sample","namespace_id":group["id"],
            "visibility":"private","default_branch":"main","initialize_with_readme":false,
            "auto_devops_enabled":false,"builds_access_level":"disabled"
        }),
    );
    let path = format!("/api/v4/projects/{}", project["id"]);
    let check = |row: &Value, role: &str, restricted: bool| {
        assert_eq!(row["id"], project["id"]);
        assert_eq!(row["builds_access_level"], "disabled");
        assert_eq!(row[ROLE], role);
        assert_eq!(row[RESTRICTED].as_bool(), Some(restricted));
    };
    let hidden = |row: &Value| {
        assert_eq!(row["id"], project["id"]);
        assert!(row.get(ROLE).is_none());
        assert!(row.get(RESTRICTED).is_none());
    };
    check(&project, "developer", false);
    let detail = owner.get("/api/v4/projects/swap-lab%2Fsample");
    assert_eq!(detail["permissions"]["group_access"]["access_level"], 50);
    assert_eq!(
        detail["permissions"].get("project_access"),
        Some(&Value::Null)
    );
    check(&detail, "developer", false);

    reporter.expect("GET", &path, None, 404);
    owner.post(
        &format!("{path}/members"),
        json!({"user_id":reporter.get("/api/v4/user")["id"],"access_level":20}),
    );
    let allowed = reporter.get(&path);
    assert_eq!(allowed["permissions"]["project_access"]["access_level"], 20);
    hidden(&allowed);
    reporter.expect("PUT", &path, Some(json!({"description":"Denied"})), 403);
    check(&owner.get(&path), "developer", false);
    for actor in [owner, reporter] {
        hidden(&actor.get("/api/v4/projects?simple=true&search=sample")[0]);
    }
    for (role, restricted) in [
        ("maintainer", true),
        ("owner", true),
        ("no_one_allowed", true),
        ("developer", false),
    ] {
        let changed = owner.put(&path, json!({(ROLE):role}));
        check(&changed, role, restricted);
        check(&owner.get(&path), role, restricted);
        hidden(&reporter.get(&path));
    }
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl or a disposable CE with two users"]
fn full_project_exposes_the_object_format_before_the_first_push() {
    use super::{deploy_keys::api, paired::with_project};

    with_project(
        json!({
            "visibility":"private","initialize_with_readme":false,
            "auto_devops_enabled":false,"builds_access_level":"disabled"
        }),
        |base, owner, peer, project| {
            let path = format!("/api/v4/projects/{}", project["id"]);
            assert_eq!(project["repository_object_format"], "sha1");
            let guest = api(base, "/api/v4/user", peer, "GET", None, 200);
            api(
                base,
                &format!("{path}/members"),
                owner,
                "POST",
                Some(json!({"user_id":guest["id"],"access_level":10})),
                201,
            );
            for actor in [owner, peer] {
                let item = api(base, &path, actor, "GET", None, 200);
                assert_eq!(item["repository_object_format"], "sha1");
                let list = format!(
                    "/api/v4/projects?search={}",
                    project["path"].as_str().unwrap()
                );
                for simple in [false, true] {
                    let rows = api(
                        base,
                        &format!("{list}&simple={simple}"),
                        actor,
                        "GET",
                        None,
                        200,
                    );
                    let row = rows
                        .as_array()
                        .unwrap()
                        .iter()
                        .find(|r| r["id"] == project["id"])
                        .unwrap();
                    if simple {
                        assert!(row.get("repository_object_format").is_none());
                    } else {
                        assert_eq!(row["repository_object_format"], "sha1");
                    }
                }
            }
        },
    );
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl or a disposable CE with two users"]
fn project_title_template_is_exposed_only_in_full_authenticated_responses() {
    use super::{deploy_keys::api, paired::with_project};

    const FIELD: &str = "mr_default_title_template";
    for visibility in ["private", "public"] {
        with_project(
            json!({"visibility":visibility,"initialize_with_readme":false,"default_branch":"main"}),
            |base, owner, peer, project| {
                let id = project["id"].as_i64().unwrap();
                let path = format!("/api/v4/projects/{id}");
                let list = format!(
                    "/api/v4/projects?search={}",
                    project["path"].as_str().unwrap()
                );
                assert_eq!(project["visibility"], visibility);
                assert_eq!(project.get(FIELD), Some(&Value::Null), "create");
                let check_list = |rows: &Value, full: bool| {
                    let row = rows
                        .as_array()
                        .unwrap()
                        .iter()
                        .find(|row| row["id"] == id)
                        .unwrap();
                    assert_eq!(row.get(FIELD), full.then_some(&Value::Null), "list");
                };
                if visibility == "private" {
                    let user = api(base, "/api/v4/user", peer, "GET", None, 200);
                    let grant = api(
                        base,
                        &format!("{path}/members"),
                        owner,
                        "POST",
                        Some(json!({"user_id":user["id"],"access_level":10})),
                        201,
                    );
                    assert_eq!(grant["access_level"], 10);
                    assert_eq!(grant["id"], user["id"].as_i64().unwrap());

                    // CE refreshes project authorizations asynchronously. Poll visibility only.
                    let probe = format!("{list}&simple=true&per_page=2");
                    let start = std::time::Instant::now();
                    loop {
                        assert!(
                            start.elapsed() < std::time::Duration::from_secs(5),
                            "Guest project visibility did not converge"
                        );
                        let page = api(base, &probe, peer, "GET", None, 200);
                        let rows = page.as_array().unwrap();
                        if !rows.is_empty() {
                            assert_eq!(rows.len(), 1);
                            assert_eq!(rows[0]["id"], id);
                            assert_eq!(rows[0]["visibility"], "private");
                            break;
                        }
                        std::thread::sleep(std::time::Duration::from_millis(250));
                    }
                } else {
                    let (status, body) = request(base, &path, &[]);
                    assert_eq!(status, 200);
                    let anonymous: Value = serde_json::from_str(&body).unwrap();
                    assert_eq!(anonymous["id"], id);
                    assert!(anonymous.get(FIELD).is_none());
                    let (status, body) = request(base, &list, &[]);
                    assert_eq!(status, 200);
                    check_list(&serde_json::from_str(&body).unwrap(), false);
                }
                for actor in [owner, peer] {
                    let detail = api(base, &path, actor, "GET", None, 200);
                    assert_eq!(detail["id"], id);
                    assert_eq!(detail.get(FIELD), Some(&Value::Null), "detail");
                    for simple in [false, true] {
                        let query = format!("{list}&simple={simple}");
                        check_list(&api(base, &query, actor, "GET", None, 200), !simple);
                    }
                }
            },
        );
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn private_group_project_has_no_import_for_owner_and_reporter() {
    use super::{Api, GitAccount};

    const KEY: &str = "import_status";
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    // Apply the schema before the HTTP listener timeout starts.
    let token = checked(db.forge().args(["create-user", "owner"]));
    let token = str::from_utf8(&token).expect("create-user must return a UTF-8 token");
    let (_app, base) = serve(db.forge(), root.path());
    let owner = GitAccount::with_token(root.path(), &base, "owner", token.trim());
    let reporter = GitAccount::create(&db, root.path(), &base, "reporter");
    let owner = Api::new(&base, &owner);
    let reporter = Api::new(&base, &reporter);
    let group = owner.post(
        "/api/v4/groups",
        json!({"name":"swap-lab","path":"swap-lab","visibility":"private"}),
    );
    assert_eq!(group["visibility"], "private");
    let project = owner.post(
        "/api/v4/projects",
        json!({
            "name":"sample","path":"sample","namespace_id":group["id"],"description":"QA",
            "visibility":"private","default_branch":"main","initialize_with_readme":false,
            "auto_devops_enabled":false,"builds_access_level":"disabled"
        }),
    );
    let path = format!("/api/v4/projects/{}", project["id"]);
    let check = |row: &Value| {
        assert_eq!(row["id"], project["id"]);
        assert_eq!(row["namespace"]["id"], group["id"]);
        assert_eq!(row["visibility"], "private");
        assert_eq!(row[KEY], "none");
    };
    check(&project);
    let inherited = owner.get("/api/v4/projects/swap-lab%2Fsample");
    check(&inherited);
    assert_eq!(inherited["permissions"]["group_access"]["access_level"], 50);
    assert_eq!(
        inherited["permissions"].get("project_access"),
        Some(&Value::Null)
    );

    reporter.expect("GET", &path, None, 404);
    owner.post(
        &format!("{path}/members"),
        json!({"user_id":reporter.get("/api/v4/user")["id"],"access_level":20}),
    );
    let direct = reporter.get(&path);
    check(&direct);
    assert_eq!(direct["permissions"]["project_access"]["access_level"], 20);
    assert_eq!(
        direct["permissions"].get("group_access"),
        Some(&Value::Null)
    );
    check(&owner.get(&path));
    for actor in [owner, reporter] {
        let simple = actor.get("/api/v4/projects?search=sample&simple=true");
        assert_eq!(simple[0]["id"], project["id"]);
        assert!(simple[0].get(KEY).is_none());
    }
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl or a disposable CE with two users"]
fn full_project_import_status_is_none_for_owner_and_reporter() {
    use super::{deploy_keys::api, paired::with_project, wait_for};

    with_project(
        json!({
            "visibility":"private","initialize_with_readme":false,
            "auto_devops_enabled":false,"builds_access_level":"disabled"
        }),
        |base, owner, peer, project| {
            let id = project["id"].as_i64().unwrap();
            assert_eq!(project["import_status"], "none");
            let path = format!("/api/v4/projects/{id}");
            let full = project["path_with_namespace"]
                .as_str()
                .unwrap()
                .replace('/', "%2F");
            let by_path = format!("/api/v4/projects/{full}");
            let list = format!(
                "/api/v4/projects?search={}",
                project["path"].as_str().unwrap()
            );
            let reporter = api(base, "/api/v4/user", peer, "GET", None, 200);
            let member = api(
                base,
                &format!("{path}/members"),
                owner,
                "POST",
                Some(json!({"user_id":reporter["id"],"access_level":20})),
                201,
            );
            assert_eq!(member["id"], reporter["id"]);
            assert_eq!(member["access_level"], 20);
            wait_for(15, "Reporter to see the private project", || {
                let rows = api(base, &list, peer, "GET", None, 200);
                rows.as_array()
                    .unwrap()
                    .iter()
                    .any(|r| r["id"] == id)
                    .then_some(())
            });
            for actor in [owner, peer] {
                for route in [&path, &by_path, &path] {
                    let row = api(base, route, actor, "GET", None, 200);
                    assert_eq!(row["id"], id);
                    assert_eq!(row["import_status"], "none");
                }
                for simple in [false, true] {
                    let rows = api(
                        base,
                        &format!("{list}&simple={simple}"),
                        actor,
                        "GET",
                        None,
                        200,
                    );
                    let row = rows
                        .as_array()
                        .unwrap()
                        .iter()
                        .find(|r| r["id"] == id)
                        .unwrap();
                    if simple {
                        assert!(row.get("import_status").is_none());
                    } else {
                        assert_eq!(row["import_status"], "none");
                    }
                }
            }
        },
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn repository_object_format_matches_storage_for_projects_and_forks() {
    use super::deploy_keys::{api, auth_for};

    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "formatowner");
    let peer = auth_for(&db, "formatreader");
    let mut command = db.forge();
    command.env("GIT_DEFAULT_HASH", "sha256");
    let (_app, base) = serve(command, root.path());
    let verify = |row: &Value, actor| {
        let id = row["id"].as_i64().unwrap();
        let db_id = checked(Command::new("psql").args([
            "-XAtqw",
            "-v",
            "ON_ERROR_STOP=1",
            "-d",
            db.dsn.as_str(),
            "-c",
            &format!(
                "SELECT p.storage_id FROM public.projects p JOIN public.forge_projects f
                      ON f.api_id=p.id AND f.id=p.storage_id AND f.name=p.path
                      AND f.display_name IS NOT DISTINCT FROM p.name
                      WHERE p.ready AND p.id={id}"
            ),
        ]));
        let uuid = uuid::Uuid::parse_str(std::str::from_utf8(&db_id).unwrap().trim()).unwrap();
        let repo = root.path().join("repos").join(format!("{uuid}.git"));
        let actual = checked(
            Command::new("git")
                .arg("--git-dir")
                .arg(repo)
                .args(["rev-parse", "--show-object-format"]),
        );
        let format = std::str::from_utf8(&actual).unwrap().trim();
        assert_eq!(format, "sha1");
        assert_eq!(row["repository_object_format"], format);
        let saved = api(
            &base,
            &format!("/api/v4/projects/{id}"),
            actor,
            "GET",
            None,
            200,
        );
        assert_eq!(saved["repository_object_format"], format);
    };
    let create = |name, readme| {
        api(
            &base,
            "/api/v4/projects",
            &owner,
            "POST",
            Some(json!({
                "name":name,"visibility":"public","default_branch":"main",
                "initialize_with_readme":readme,"auto_devops_enabled":false,"builds_access_level":"disabled"
            })),
            201,
        )
    };
    verify(&create("uninitialized", false), &owner);
    let source = create("populated", true);
    verify(&source, &owner);
    let path = format!("/api/v4/projects/{}", source["id"]);
    let (status, body) = request(&base, &path, &[]);
    assert_eq!(status, 200);
    let anonymous: Value = serde_json::from_str(&body).unwrap();
    assert!(anonymous.get("repository_object_format").is_none());
    assert!(anonymous.get("import_status").is_none());
    for input in [
        json!({"name":"Full","path":"all-branches"}),
        json!({"name":"Main","path":"one-branch","branches":"main"}),
    ] {
        let fork = api(
            &base,
            &format!("{path}/fork"),
            &peer,
            "POST",
            Some(input),
            201,
        );
        verify(&fork, &peer);
        assert_eq!(fork["import_status"], "finished");
        let list = format!("/api/v4/projects?search={}", fork["path"].as_str().unwrap());
        let rows = api(&base, &list, &peer, "GET", None, 200);
        let row = rows
            .as_array()
            .unwrap()
            .iter()
            .find(|p| p["id"] == fork["id"])
            .unwrap();
        assert_eq!(row["import_status"], "finished");
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn full_project_reports_saved_update_time_after_description_and_visibility_changes() {
    use super::deploy_keys::{api, auth_for};

    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let reader = auth_for(&db, "reader");
    let (_app, base) = serve(db.forge(), root.path());
    let created = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"project-date","visibility":"public"})),
        201,
    );
    let id = created["id"].as_i64().unwrap();
    let path = format!("/api/v4/projects/{id}");
    let read = |route: &str| api(&base, route, &owner, "GET", None, 200);
    let check = |response: &Value| {
        let sql = format!(
            r#"SELECT to_char(updated_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"')
                FROM public.projects WHERE id={id}"#
        );
        let saved = checked(Command::new("psql").args([
            "-XAtqw",
            "-v",
            "ON_ERROR_STOP=1",
            "-d",
            db.dsn.as_str(),
            "-c",
            &sql,
        ]));
        let stamp = std::str::from_utf8(&saved).unwrap().trim();
        assert_eq!(stamp.len(), 24);
        assert_eq!(response["updated_at"], stamp);
        let detail = read(&path);
        let list = read("/api/v4/projects?search=project-date");
        assert_eq!(detail["updated_at"], stamp);
        assert_eq!(list[0]["id"], id);
        assert_eq!(list[0]["updated_at"], stamp);
        let simple = read("/api/v4/projects?search=project-date&simple=true");
        assert_eq!(simple[0]["id"], id);
        assert!(simple[0].get("updated_at").is_none());
        chrono::DateTime::parse_from_rfc3339(stamp).unwrap()
    };
    let initial = check(&created);
    let (status, guest) = request(&base, &path, &[]);
    assert_eq!(status, 200);
    assert!(
        serde_json::from_str::<Value>(&guest)
            .unwrap()
            .get("ci_config_path")
            .is_none()
    );
    assert!(
        serde_json::from_str::<Value>(&guest)
            .unwrap()
            .get("updated_at")
            .is_none()
    );

    let edit = |body| api(&base, &path, &owner, "PUT", Some(body), 200);
    let description = edit(json!({"description":"Updated description"}));
    assert_eq!(description["description"], "Updated description");
    let changed = check(&description);
    assert!(changed > initial);
    let public = api(&base, &path, &reader, "GET", None, 200);
    assert_eq!(public["updated_at"], description["updated_at"]);

    let visibility = edit(json!({"visibility":"private"}));
    assert_eq!(visibility["visibility"], "private");
    assert_eq!(visibility["description"], "Updated description");
    assert!(check(&visibility) > changed);
    assert_eq!(request(&base, &path, &[]).0, 404);
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl or a disposable CE with two users"]
fn guest_project_metadata_distinguishes_empty_and_seeded_repositories() {
    use super::deploy_keys::api;

    for seeded in [false, true] {
        super::paired::with_project(
            json!({
                "visibility":"private","initialize_with_readme":seeded,"default_branch":"main",
                "builds_access_level":"disabled","repository_access_level":"enabled"
            }),
            |base, owner, reader, project| {
                let scope = format!("/api/v4/projects/{}", project["id"]);
                let full = project["path_with_namespace"]
                    .as_str()
                    .unwrap()
                    .replace('/', "%2F");
                let slug = project["path"].as_str().unwrap();
                let user = api(base, "/api/v4/user", reader, "GET", None, 200);
                let before = api(base, &scope, owner, "GET", None, 200);
                assert_eq!(before["empty_repo"], !seeded);
                api(base, &scope, reader, "GET", None, 404);
                let member = api(
                    base,
                    &format!("{scope}/members"),
                    owner,
                    "POST",
                    Some(json!({"user_id":user["id"],"access_level":10})),
                    201,
                );
                assert_eq!(member["access_level"], 10);
                let check = |row: &serde_json::Value, simple: bool| {
                    assert_eq!(row["id"], project["id"]);
                    assert!(row.get("default_branch").is_none());
                    assert!(row.get("readme_url").is_none());
                    if simple {
                        assert!(row.get("empty_repo").is_none());
                    } else {
                        assert_eq!(row["empty_repo"], !seeded);
                    }
                };
                for route in [&scope, &format!("/api/v4/projects/{full}"), &scope] {
                    check(&api(base, route, reader, "GET", None, 200), false);
                }
                let list = format!("/api/v4/projects?search={slug}&per_page=1&page=1");
                for (route, simple) in [(&list, false), (&format!("{list}&simple=true"), true)] {
                    let page = api(base, route, reader, "GET", None, 200);
                    check(&page[0], simple);
                }
                api(
                    base,
                    &format!("{scope}/members/{}", user["id"]),
                    owner,
                    "DELETE",
                    None,
                    204,
                );
                api(base, &scope, reader, "GET", None, 404);
                let page = api(base, &list, reader, "GET", None, 200);
                assert!(page.as_array().unwrap().is_empty());
            },
        );
    }
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl or a disposable CE with two users"]
fn full_project_exposes_the_unset_ci_config_path_only_with_code_access() {
    use super::{deploy_keys::api, paired::with_project};

    with_project(
        json!({
            "visibility":"private","initialize_with_readme":false,"default_branch":"main",
            "builds_access_level":"disabled","repository_access_level":"enabled"
        }),
        |base, owner, peer, project| {
            let path = format!("/api/v4/projects/{}", project["id"]);
            let check = |row: &Value, visible: bool| {
                assert_eq!(row["id"], project["id"]);
                assert_eq!(row.get("ci_config_path"), visible.then_some(&Value::Null));
            };
            check(project, true);
            check(&api(base, &path, owner, "GET", None, 200), true);
            let user = api(base, "/api/v4/user", peer, "GET", None, 200);
            let members = format!("{path}/members");
            let guest = api(
                base,
                &members,
                owner,
                "POST",
                Some(json!({"user_id":user["id"],"access_level":10})),
                201,
            );
            assert_eq!(guest["access_level"], 10);
            check(&api(base, &path, peer, "GET", None, 200), false);
            let reporter = api(
                base,
                &format!("{members}/{}", user["id"]),
                owner,
                "PUT",
                Some(json!({"access_level":20})),
                200,
            );
            assert_eq!(reporter["access_level"], 20);
            check(&api(base, &path, peer, "GET", None, 200), true);

            let slug = project["path"].as_str().unwrap();
            for simple in [false, true] {
                let list = format!("/api/v4/projects?search={slug}&simple={simple}");
                let rows = api(base, &list, owner, "GET", None, 200);
                let row = rows
                    .as_array()
                    .unwrap()
                    .iter()
                    .find(|row| row["id"] == project["id"])
                    .unwrap();
                check(row, !simple);
            }
        },
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn mixed_project_page_keeps_guest_markers_independent_when_one_repository_is_unavailable() {
    use super::deploy_keys::{api, auth_for};
    use std::fs;

    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let reader = auth_for(&db, "reader");
    let (_app, base) = serve(db.forge(), root.path());
    let get = |path: &str| api(&base, path, &reader, "GET", None, 200);
    let user = get("/api/v4/user");
    let create = |name: &str, seeded: bool, level: Option<i32>, access: &str| {
        let project = api(
            &base,
            "/api/v4/projects",
            &owner,
            "POST",
            Some(json!({
                "name": name, "visibility":"private", "initialize_with_readme":seeded, "default_branch":"main",
                "builds_access_level":"disabled", "merge_requests_access_level":"disabled",
                "repository_access_level":access
            })),
            201,
        );
        let id = project["id"].as_i64().unwrap();
        if let Some(level) = level {
            api(
                &base,
                &format!("/api/v4/projects/{id}/members"),
                &owner,
                "POST",
                Some(json!({"user_id":user["id"], "access_level":level})),
                201,
            );
        }
        id
    };
    let offline = create("mixed-offline", true, Some(10), "enabled");
    // Only this project exists when we locate its bare repository.
    let repo = fs::read_dir(root.path().join("repos"))
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .find(|path| path.extension().is_some_and(|ext| ext == "git"))
        .unwrap();
    let empty = create("mixed-empty", false, Some(10), "enabled");
    let reporter = create("mixed-reporter", true, Some(20), "enabled");
    let seeded = create("mixed-seeded", true, Some(10), "enabled");
    let disabled = create("mixed-disabled", false, Some(10), "disabled");
    let hidden = create("mixed-hidden", true, None, "enabled");
    let ids = [offline, empty, reporter, seeded, disabled];
    let check = |unavailable: bool| {
        for simple in [false, true] {
            let page = get(&format!(
                "/api/v4/projects?search=mixed-&order_by=id&sort=asc&simple={simple}"
            ));
            let rows = page.as_array().unwrap();
            assert_eq!(rows.len(), ids.len());
            for (row, id) in rows.iter().zip(ids) {
                assert_eq!(row["id"], id);
                assert_eq!(
                    row.get("ci_config_path"),
                    (id == reporter && !simple).then_some(&Value::Null)
                );
                if id == reporter {
                    assert_eq!(row["default_branch"], "main");
                } else {
                    assert!(row.get("default_branch").is_none());
                    assert!(row.get("readme_url").is_none());
                }
                if simple || id == disabled || (unavailable && id == offline) {
                    assert!(row.get("empty_repo").is_none());
                } else {
                    assert_eq!(row["empty_repo"], id == empty);
                }
            }
        }
        let detail = get(&format!("/api/v4/projects/{offline}"));
        if unavailable {
            assert!(detail.get("empty_repo").is_none());
        } else {
            assert_eq!(detail["empty_repo"], false);
        }
        let hidden_path = format!("/api/v4/projects/{hidden}");
        api(&base, &hidden_path, &reader, "GET", None, 404);
    };
    check(false);
    let moved = root.path().join("offline.git");
    fs::rename(&repo, &moved).unwrap();
    check(true);
    fs::rename(&moved, &repo).unwrap();
    check(false);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn owner_updates_project_visibility_with_live_access_and_unchanged_refs() {
    let scratch = tempfile::tempdir().unwrap();
    let root = scratch.path();
    let postgres = Postgres::start(root);
    let account = |username| {
        let token = checked(postgres.forge().args(["create-user", username]));
        let token = std::str::from_utf8(&token).unwrap().trim();
        let credential = STANDARD.encode(format!("{username}:{token}"));
        let mut headers = tempfile::NamedTempFile::new_in(root).unwrap();
        writeln!(headers, "Authorization: Basic {credential}").unwrap();
        let argument = format!("@{}", headers.path().display());
        (headers, argument, credential)
    };
    let (_owner_headers, owner, owner_credential) = account("owner");
    let (_maintainer_headers, maintainer, _) = account("maintainer");
    let (_inherited_headers, inherited, _) = account("inherited");
    let (_reporter_headers, reporter, reporter_credential) = account("reporter");
    let (_outsider_headers, outsider, _) = account("outsider");
    let (app, base) = serve(postgres.forge(), root);
    let api =
        |base: &str, actor: Option<&str>, method, path: &str, data: Option<Value>, expected| {
            let mut options = vec!["-X", method];
            if let Some(actor) = actor {
                options.extend(["-H", actor]);
            }
            let payload = data.map(|data| data.to_string());
            if let Some(payload) = payload.as_deref() {
                options.extend(["--json", payload]);
            }
            let (status, body) = request(base, path, &options);
            assert_eq!(status, expected, "{method} {path}: {body}");
            serde_json::from_str::<Value>(&body).unwrap_or(Value::Null)
        };
    let on =
        |actor, method, path: &str, data, expected| api(&base, actor, method, path, data, expected);
    let owner = Some(owner.as_str());
    let maintainer = Some(maintainer.as_str());
    let reporter = Some(reporter.as_str());
    let inherited = Some(inherited.as_str());
    let outsider = Some(outsider.as_str());
    let post = |path: &str, data| on(owner, "POST", path, Some(data), 201);
    let project = post(
        "/api/v4/projects",
        json!({"name":"visibility", "visibility":"public", "initialize_with_readme":true}),
    );
    let scope = format!("/api/v4/projects/{}", project["id"]);
    let reporter_id = on(reporter, "GET", "/api/v4/user", None, 200)["id"].clone();
    let maintainer_id = on(maintainer, "GET", "/api/v4/user", None, 200)["id"].clone();
    for (user, level) in [(&reporter_id, 20), (&maintainer_id, 40)] {
        post(
            &format!("{scope}/members"),
            json!({"user_id":user, "access_level":level}),
        );
    }
    post(
        &format!("{scope}/repository/branches"),
        json!({"branch":"sample", "ref":"main"}),
    );
    post(
        &format!("{scope}/repository/files/specimen.txt"),
        json!({"branch":"sample", "content":"Ordinary fixture", "commit_message":"Add specimen"}),
    );
    let branch = format!("{scope}/repository/branches/sample");
    let tip = on(owner, "GET", &branch, None, 200)["commit"]["id"]
        .as_str()
        .unwrap()
        .to_owned();
    let issue = post(
        &format!("{scope}/issues"),
        json!({"title":"Ordinary issue"}),
    );
    let mr = post(
        &format!("{scope}/merge_requests"),
        json!({"title":"Ordinary MR", "source_branch":"sample", "target_branch":"main"}),
    );
    let resources = [
        scope.clone(),
        format!("{scope}/issues/{}", issue["iid"]),
        format!("{scope}/merge_requests/{}", mr["iid"]),
        format!("{scope}/repository/files/specimen.txt?ref=sample"),
    ];
    let refs = |base: &str, credential: Option<&str>| {
        let mut git = Command::new("git");
        if let Some(credential) = credential {
            git.args([
                "-c",
                &format!("http.extraHeader=Authorization: Basic {credential}"),
            ]);
        }
        git.env("GIT_TERMINAL_PROMPT", "0").args([
            "ls-remote",
            &format!("{base}/owner/visibility.git"),
            "refs/heads/sample",
        ]);
        git.output().unwrap()
    };
    let assert_reads = |base: &str, visibility, anonymous_status| {
        for resource in &resources {
            api(base, None, "GET", resource, None, anonymous_status);
            api(base, reporter, "GET", resource, None, 200);
        }
        let persisted = api(base, owner, "GET", &scope, None, 200);
        assert_eq!(persisted["id"], project["id"]);
        assert_eq!(
            persisted["path_with_namespace"],
            project["path_with_namespace"]
        );
        assert_eq!(persisted["visibility"], visibility);
        assert_eq!(
            api(base, reporter, "GET", &branch, None, 200)["commit"]["id"],
            tip
        );
        let expected = format!("{tip}\trefs/heads/sample");
        for auth in [
            Some(owner_credential.as_str()),
            Some(reporter_credential.as_str()),
        ] {
            let result = refs(base, auth);
            assert!(result.status.success());
            assert_eq!(String::from_utf8(result.stdout).unwrap().trim(), expected);
        }
        let anonymous = refs(base, None);
        assert_eq!(anonymous.status.success(), anonymous_status == 200);
        if anonymous_status == 200 {
            assert_eq!(
                String::from_utf8(anonymous.stdout).unwrap().trim(),
                expected
            );
        }
    };

    let original = on(
        maintainer,
        "PUT",
        &scope,
        Some(json!({"topics":["original"]})),
        200,
    );
    assert_eq!(original["topics"], json!(["original"]));
    assert_reads(&base, "public", 200);
    for actor in [maintainer, reporter, outsider] {
        on(
            actor,
            "PUT",
            &scope,
            Some(json!({"visibility":"private", "topics":["rejected"]})),
            403,
        );
    }
    on(
        maintainer,
        "PUT",
        &scope,
        Some(json!({"visibility":"public"})),
        403,
    );
    for value in [json!("PUBLIC"), json!(null), json!(false)] {
        on(
            owner,
            "PUT",
            &scope,
            Some(json!({"visibility":value, "topics":["rejected"]})),
            400,
        );
    }
    assert_eq!(
        on(owner, "GET", &scope, None, 200)["topics"],
        json!(["original"])
    );
    on(
        owner,
        "PUT",
        &scope,
        Some(json!({"visibility":"private","topics":["updated"]})),
        200,
    );
    assert_reads(&base, "private", 404);
    on(
        owner,
        "PUT",
        &scope,
        Some(json!({"visibility":"internal"})),
        200,
    );
    assert_reads(&base, "internal", 404);
    on(
        owner,
        "PUT",
        &scope,
        Some(json!({"visibility":"public"})),
        200,
    );
    assert_reads(&base, "public", 200);
    on(
        owner,
        "PUT",
        &scope,
        Some(json!({"visibility":"private"})),
        200,
    );

    let inherited_id = on(inherited, "GET", "/api/v4/user", None, 200)["id"].clone();
    for ceiling in ["internal", "private"] {
        let parent = post(
            "/api/v4/groups",
            json!({
                "name":format!("{ceiling}-parent"), "path":format!("{ceiling}-parent"), "visibility":ceiling
            }),
        );
        let parent_path = format!("/api/v4/groups/{}", parent["id"]);
        post(
            &format!("{parent_path}/members"),
            json!({"user_id":inherited_id, "access_level":50}),
        );
        post(
            &format!("{parent_path}/members"),
            json!({"user_id":maintainer_id, "access_level":40}),
        );
        let child = post(
            "/api/v4/groups",
            json!({
                "name":"child", "path":"child", "parent_id":parent["id"], "visibility":ceiling
            }),
        );
        let nested = post(
            "/api/v4/projects",
            json!({
                "name":"nested", "namespace_id":child["id"], "visibility":"private", "topics":["original"]
            }),
        );
        let nested_scope = format!("/api/v4/projects/{}", nested["id"]);
        on(
            maintainer,
            "PUT",
            &nested_scope,
            Some(json!({"visibility":"private","topics":["rejected"]})),
            403,
        );
        on(
            inherited,
            "PUT",
            &nested_scope,
            Some(json!({"visibility":ceiling})),
            200,
        );
        on(
            inherited,
            "PUT",
            &nested_scope,
            Some(json!({"visibility":"public","topics":["rejected"]})),
            400,
        );
        let stored = on(owner, "GET", &nested_scope, None, 200);
        assert_eq!(stored["visibility"], ceiling);
        assert_eq!(stored["topics"], json!(["original"]));
        if ceiling == "private" {
            on(
                inherited,
                "PUT",
                &nested_scope,
                Some(json!({"visibility":"internal"})),
                400,
            );
        }
    }

    drop(app);
    let (_app, restarted) = serve(postgres.forge(), root);
    assert_reads(&restarted, "private", 404);
    assert_eq!(
        api(&restarted, owner, "GET", &scope, None, 200)["topics"],
        json!(["updated"])
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn private_group_project_allows_owner_and_reporter_to_target_merge_requests() {
    use super::{Api, GitAccount};

    const KEY: &str = "can_create_merge_request_in";
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "owner");
    let reporter = GitAccount::create(&db, root.path(), &base, "reporter");
    let owner = Api::new(&base, &owner);
    let reporter = Api::new(&base, &reporter);
    let group = owner.post(
        "/api/v4/groups",
        json!({"name":"swap-lab","path":"swap-lab","visibility":"private"}),
    );
    assert_eq!(group["visibility"], "private");
    let project = owner.post(
        "/api/v4/projects",
        json!({
            "name":"sample","path":"sample","namespace_id":group["id"],"description":"QA",
            "visibility":"private","default_branch":"main","initialize_with_readme":false,
            "auto_devops_enabled":false,"builds_access_level":"disabled"
        }),
    );
    let path = format!("/api/v4/projects/{}", project["id"]);
    let check = |row: &Value| {
        assert_eq!(row["id"], project["id"]);
        assert_eq!(row["namespace"]["id"], group["id"]);
        assert_eq!(row["visibility"], "private");
        assert_eq!(row[KEY], true);
    };
    check(&project);
    let inherited = owner.get("/api/v4/projects/swap-lab%2Fsample");
    check(&inherited);
    assert_eq!(inherited["permissions"]["group_access"]["access_level"], 50);
    assert_eq!(
        inherited["permissions"].get("project_access"),
        Some(&Value::Null)
    );

    reporter.expect("GET", &path, None, 404);
    owner.post(
        &format!("{path}/members"),
        json!({"user_id":reporter.get("/api/v4/user")["id"],"access_level":20}),
    );
    let direct = reporter.get(&path);
    check(&direct);
    assert_eq!(direct["permissions"]["project_access"]["access_level"], 20);
    assert_eq!(
        direct["permissions"].get("group_access"),
        Some(&Value::Null)
    );
    check(&owner.get(&path));
    for actor in [owner, reporter] {
        let simple = actor.get("/api/v4/projects?search=sample&simple=true");
        assert_eq!(simple[0]["id"], project["id"]);
        assert!(simple[0].get(KEY).is_none());
    }
    reporter.expect(
        "POST",
        &format!("{path}/repository/branches"),
        Some(json!({"branch":"topic","ref":"main"})),
        403,
    );
    for (action, allowed) in [("archive", false), ("unarchive", true)] {
        let route = format!("/api/v4/groups/{}/{action}", group["id"]);
        owner.expect("POST", &route, None, 200);
        for actor in [owner, reporter] {
            assert_eq!(actor.get(&path)[KEY], allowed);
        }
    }
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl or a disposable CE with two users"]
fn full_project_distinguishes_merge_request_target_access_from_push_access() {
    use super::{deploy_keys::api, paired::with_project};

    const KEY: &str = "can_create_merge_request_in";
    with_project(
        json!({
            "visibility":"private","initialize_with_readme":false,
            "auto_devops_enabled":false,"builds_access_level":"disabled",
        }),
        |base, owner, peer, project| {
            let path = format!("/api/v4/projects/{}", project["id"]);
            assert_eq!(project[KEY], true);
            let user = api(base, "/api/v4/user", peer, "GET", None, 200);
            let members = format!("{path}/members");
            api(
                base,
                &members,
                owner,
                "POST",
                Some(json!({"user_id":user["id"],"access_level":10})),
                201,
            );
            let detail = || api(base, &path, peer, "GET", None, 200);
            assert_eq!(detail()[KEY], false);
            api(
                base,
                &format!("{members}/{}", user["id"]),
                owner,
                "PUT",
                Some(json!({"access_level":20})),
                200,
            );
            let reporter = detail();
            assert_eq!(
                reporter["permissions"]["project_access"]["access_level"],
                20
            );
            assert_eq!(reporter[KEY], true);
            let name = project["path"].as_str().unwrap();
            let list = format!("/api/v4/projects?search={name}&simple=true");
            let simple = api(base, &list, owner, "GET", None, 200);
            assert_eq!(simple[0]["id"], project["id"]);
            assert!(simple[0].get(KEY).is_none());
            let disabled = api(
                base,
                &path,
                owner,
                "PUT",
                Some(json!({"merge_requests_access_level":"disabled"})),
                200,
            );
            assert_eq!(disabled[KEY], false);
            assert_eq!(detail()[KEY], false);
        },
    );
}
