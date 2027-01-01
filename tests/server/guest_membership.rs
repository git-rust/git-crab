use super::{Postgres, checked, request, serve};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use std::{io::Write, process::Command};

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn private_guest_can_work_with_issues_without_reading_repository() {
    let scratch = tempfile::tempdir().unwrap();
    let root = scratch.path();
    let postgres = Postgres::start(root);
    let account = |name| {
        let bytes = checked(postgres.forge().args(["create-user", name]));
        let token = std::str::from_utf8(&bytes).unwrap().trim().to_owned();
        let mut headers = tempfile::NamedTempFile::new_in(root).unwrap();
        writeln!(headers, "Authorization: Bearer {token}").unwrap();
        (headers, token)
    };
    let (owner_headers, _) = account("owner");
    let (guest_headers, guest_token) = account("visitor");
    let auth = |headers: &tempfile::NamedTempFile| format!("@{}", headers.path().display());
    let owner = auth(&owner_headers);
    let guest = auth(&guest_headers);
    let (_app, base) = serve(postgres.forge(), root);
    let api = |actor: &str, method: &str, path: &str, data: Option<Value>, expected| {
        let mut options = vec!["-H", actor, "-X", method];
        let payload = data.map(|data| data.to_string());
        if let Some(payload) = payload.as_deref() {
            options.extend(["--json", payload]);
        }
        let (status, body) = request(&base, &format!("/api/v4{path}"), &options);
        assert_eq!(status, expected, "unexpected {method} status");
        if body.is_empty() || status >= 400 {
            Value::Null
        } else {
            serde_json::from_str(&body).unwrap()
        }
    };
    let guest_id = api(&guest, "GET", "/user", None, 200)["id"]
        .as_i64()
        .unwrap();
    let parent = api(
        &owner,
        "POST",
        "/groups",
        Some(json!({"name":"Private group","path":"private-guest","visibility":"private"})),
        201,
    );
    let subgroup = api(
        &owner,
        "POST",
        "/groups",
        Some(
            json!({"name":"Nested","path":"nested","visibility":"private","parent_id":parent["id"]}),
        ),
        201,
    );
    let sibling_group = api(
        &owner,
        "POST",
        "/groups",
        Some(
            json!({"name":"Other subgroup","path":"other","visibility":"private","parent_id":parent["id"]}),
        ),
        201,
    );
    let project = api(
        &owner,
        "POST",
        "/projects",
        Some(
            json!({"name":"issues","namespace_id":subgroup["id"],"visibility":"private",
                    "initialize_with_readme":true,"default_branch":"main"}),
        ),
        201,
    );
    let sibling_project = api(
        &owner,
        "POST",
        "/projects",
        Some(json!({"name":"other","namespace_id":subgroup["id"],"visibility":"private"})),
        201,
    );
    let scope = format!("/projects/{}", project["id"]);
    let root_group_page = format!("/groups/{}", parent["full_path"].as_str().unwrap());
    let subgroup_page = format!("/groups/{}", subgroup["full_path"].as_str().unwrap());
    let parent = format!("/groups/{}", parent["id"]);
    let subgroup = format!("/groups/{}", subgroup["id"]);
    let remote = project["http_url_to_repo"].as_str().unwrap();
    let basic = STANDARD.encode(format!("visitor:{guest_token}"));
    let mut web_headers = tempfile::NamedTempFile::new_in(root).unwrap();
    writeln!(web_headers, "Authorization: Basic {basic}").unwrap();
    let guest_web = auth(&web_headers);
    let mut config = tempfile::NamedTempFile::new_in(root).unwrap();
    writeln!(
        config,
        "[http \"{base}/\"]\n    extraHeader = Authorization: Basic {basic}"
    )
    .unwrap();
    let git = || {
        let mut command = Command::new("git");
        command
            .current_dir(root)
            .env("GIT_CONFIG_GLOBAL", config.path())
            .env("GIT_CONFIG_NOSYSTEM", "1")
            .env("GIT_TERMINAL_PROMPT", "0")
            .env_remove("GIT_CONFIG_COUNT")
            .env_remove("GIT_CONFIG_PARAMETERS");
        command
    };
    let git_can_read = || {
        git()
            .args(["ls-remote", remote])
            .output()
            .unwrap()
            .status
            .success()
    };
    let tree = format!("{scope}/repository/tree");
    let file = api(&owner, "GET", &tree, None, 200);
    let blob_id = file.as_array().unwrap().first().unwrap()["id"]
        .as_str()
        .unwrap();
    let blob = format!("{scope}/repository/blobs/{blob_id}");
    let issues = format!("{scope}/issues");
    let other_issue = api(
        &owner,
        "POST",
        &issues,
        Some(json!({"title":"Ordinary issue"})),
        201,
    );
    let hidden_issue = api(
        &owner,
        "POST",
        &issues,
        Some(json!({"title":"Hidden confidential","confidential":true})),
        201,
    );
    let issue_path = |issue: &Value| format!("{issues}/{}", issue["iid"]);
    let ordinary_path = issue_path(&other_issue);
    let hidden_path = issue_path(&hidden_issue);
    let web_path = |issue: &Value| {
        format!(
            "/{}/-/work_items/{}",
            project["path_with_namespace"].as_str().unwrap(),
            issue["iid"]
        )
    };
    let project_member = format!("{scope}/members/{guest_id}");
    let group_member = format!("{parent}/members/{guest_id}");
    let effective_role = || {
        api(
            &owner,
            "GET",
            &format!("{scope}/members/all/{guest_id}"),
            None,
            200,
        )["access_level"]
            .as_i64()
            .unwrap()
    };
    let grant = |scope: &str, level| {
        let member = api(
            &owner,
            "POST",
            &format!("{scope}/members"),
            Some(json!({"user_id":guest_id, "access_level":level})),
            201,
        );
        assert_eq!(member["access_level"], level);
    };
    let revoke = |path| {
        api(&owner, "DELETE", path, None, 204);
    };
    let guest_read = || {
        let visible = api(&guest, "GET", &scope, None, 200);
        assert_eq!(visible["http_url_to_repo"], remote);
        assert!(visible["default_branch"].is_null());
        api(&guest, "GET", &ordinary_path, None, 200);
        api(&guest, "GET", &hidden_path, None, 404);
        assert_eq!(
            request(&base, &web_path(&other_issue), &["-H", &guest_web]).0,
            200
        );
        assert_eq!(
            request(&base, &web_path(&hidden_issue), &["-H", &guest_web]).0,
            404
        );
        let hidden_notes = format!("{hidden_path}/notes");
        api(&guest, "GET", &hidden_notes, None, 404);
        api(
            &guest,
            "POST",
            &hidden_notes,
            Some(json!({"body":"Hidden issue comment"})),
            404,
        );
        api(&guest, "GET", &tree, None, 403);
        api(&guest, "GET", &blob, None, 403);
        assert!(!git_can_read());
    };
    let absent = || {
        for route in [&scope, &ordinary_path, &tree, &blob] {
            api(&guest, "GET", route, None, 404);
        }
        assert_eq!(
            request(&base, &web_path(&other_issue), &["-H", &guest_web]).0,
            404
        );
        assert!(!git_can_read());
    };
    let project_group_navigation = |status| {
        for group in [&parent, &subgroup] {
            api(&guest, "GET", group, None, status);
        }
        for page in [&root_group_page, &subgroup_page] {
            assert_eq!(request(&base, page, &["-H", &guest_web]).0, status);
        }
        let groups = api(&guest, "GET", "/groups?search=private-guest", None, 200);
        assert_eq!(
            groups
                .as_array()
                .unwrap()
                .iter()
                .any(|group| group["full_path"] == "private-guest"),
            status == 200
        );
        let children = api(&guest, "GET", &format!("{parent}/subgroups"), None, status);
        if status == 200 {
            assert_eq!(children.as_array().unwrap().len(), 1);
            assert_eq!(children[0]["path"], "nested");
        }
        for path in [
            format!("{parent}/projects?include_subgroups=true"),
            format!("{subgroup}/projects"),
        ] {
            let projects = api(&guest, "GET", &path, None, status);
            if status == 200 {
                assert_eq!(projects.as_array().unwrap().len(), 1);
                assert_eq!(projects[0]["id"], project["id"]);
            }
        }
        for route in ["members", "members/all"] {
            api(
                &guest,
                "GET",
                &format!("{subgroup}/{route}"),
                None,
                if status == 200 { 403 } else { 404 },
            );
            api(
                &guest,
                "GET",
                &format!("{subgroup}/{route}/{guest_id}"),
                None,
                if status == 200 { 403 } else { 404 },
            );
        }
        for path in [
            format!("/groups/{}", sibling_group["id"]),
            format!("/projects/{}", sibling_project["id"]),
        ] {
            api(&guest, "GET", &path, None, 404);
        }
    };

    absent();
    project_group_navigation(404);
    grant(&scope, 10);
    assert_eq!(effective_role(), 10);
    guest_read();
    project_group_navigation(200);
    for level in [20, 30, 40, 10] {
        api(
            &owner,
            "PUT",
            &project_member,
            Some(json!({"access_level":level})),
            200,
        );
        assert_eq!(effective_role(), level);
        project_group_navigation(200);
        api(
            &guest,
            "GET",
            &tree,
            None,
            if level == 10 { 403 } else { 200 },
        );
    }

    let own_issue = api(
        &guest,
        "POST",
        &issues,
        Some(json!({"title":"Guest issue"})),
        201,
    );
    let own_path = issue_path(&own_issue);
    let edited = api(
        &guest,
        "PUT",
        &own_path,
        Some(json!({"title":"Edited guest issue","state_event":"close"})),
        200,
    );
    assert_eq!(edited["state"], "closed");
    assert_eq!(edited["title"], "Edited guest issue");
    let note = api(
        &guest,
        "POST",
        &format!("{ordinary_path}/notes"),
        Some(json!({"body":"Guest comment"})),
        201,
    );
    assert_eq!(note["body"], "Guest comment");
    let own_confidential = api(
        &guest,
        "POST",
        &issues,
        Some(json!({"title":"Own confidential","confidential":true})),
        201,
    );
    let assigned_confidential = api(
        &owner,
        "POST",
        &issues,
        Some(
            json!({"title":"Assigned confidential","confidential":true,"assignee_ids":[guest_id]}),
        ),
        201,
    );
    let own_confidential_path = issue_path(&own_confidential);
    let assigned_confidential_path = issue_path(&assigned_confidential);
    for route in [&own_confidential_path, &assigned_confidential_path] {
        assert_eq!(api(&guest, "GET", route, None, 200)["confidential"], true);
    }
    let listed = api(&guest, "GET", &issues, None, 200);
    let listed = listed.as_array().unwrap();
    assert!(
        listed
            .iter()
            .any(|issue| issue["id"] == own_confidential["id"])
    );
    assert!(
        listed
            .iter()
            .any(|issue| issue["id"] == assigned_confidential["id"])
    );
    assert!(!listed.iter().any(|issue| issue["id"] == hidden_issue["id"]));
    for (route, original) in [(&own_path, false), (&assigned_confidential_path, true)] {
        let response = api(
            &guest,
            "PUT",
            route,
            Some(json!({"confidential":!original})),
            200,
        );
        assert_eq!(response["confidential"], original);
        assert_eq!(
            api(&owner, "GET", route, None, 200)["confidential"],
            original
        );
    }
    api(&guest, "DELETE", &ordinary_path, None, 403);
    api(&owner, "GET", &ordinary_path, None, 200);
    api(&guest, "DELETE", &own_path, None, 204);
    api(&owner, "GET", &own_path, None, 404);

    revoke(&project_member);
    absent();
    project_group_navigation(404);
    grant(&parent, 10);
    assert_eq!(effective_role(), 10);
    guest_read();
    api(&guest, "GET", &parent, None, 200);
    api(&guest, "GET", &subgroup, None, 200);
    grant(&scope, 20);
    assert_eq!(effective_role(), 20);
    let reporter = api(&guest, "GET", &scope, None, 200);
    assert_eq!(reporter["default_branch"], "main");
    api(&guest, "GET", &hidden_path, None, 200);
    api(&guest, "GET", &tree, None, 200);
    api(&guest, "GET", &blob, None, 200);
    checked(git().args(["clone", "--quiet", remote, "reporter-clone"]));
    revoke(&project_member);
    assert_eq!(effective_role(), 10);
    guest_read();
    revoke(&group_member);
    absent();
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn private_guest_graphql_project_metadata_follows_membership() {
    let scratch = tempfile::tempdir().unwrap();
    let root = scratch.path();
    let postgres = Postgres::start(root);
    let account = |name| {
        let bytes = checked(postgres.forge().args(["create-user", name]));
        let token = std::str::from_utf8(&bytes).unwrap().trim();
        let mut headers = tempfile::NamedTempFile::new_in(root).unwrap();
        writeln!(headers, "Authorization: Bearer {token}").unwrap();
        headers
    };
    let owner_headers = account("owner");
    let visitor_headers = account("visitor");
    let owner = format!("@{}", owner_headers.path().display());
    let visitor = format!("@{}", visitor_headers.path().display());
    let (_app, base) = serve(postgres.forge(), root);
    let api = |actor: &str, method: &str, path: &str, data: Option<Value>, expected| {
        let mut options = vec!["-H", actor, "-X", method];
        let payload = data.map(|data| data.to_string());
        if let Some(payload) = payload.as_deref() {
            options.extend(["--json", payload]);
        }
        let (status, body) = request(&base, &format!("/api/v4{path}"), &options);
        assert_eq!(status, expected, "unexpected {method} status");
        if body.is_empty() {
            Value::Null
        } else {
            serde_json::from_str(&body).unwrap()
        }
    };
    let create = |name: &str, visibility: &str| {
        api(
            &owner,
            "POST",
            "/projects",
            Some(json!({
                "name":name, "visibility":visibility, "initialize_with_readme":true,
                "default_branch":"main",
            })),
            201,
        )
    };
    let private = create("private-graphql", "private");
    let public = create("public-graphql", "public");
    let private_scope = format!("/projects/{}", private["id"]);
    api(
        &owner,
        "POST",
        &format!("{private_scope}/repository/files/.gitlab-ci.yml"),
        Some(json!({
            "branch":"main", "commit_message":"Add GraphQL visibility fixture",
            "content":"test:\n  script: echo verified\n",
        })),
        201,
    );
    let pipeline = api(
        &owner,
        "POST",
        &format!("{private_scope}/pipeline"),
        Some(json!({"ref":"main"})),
        201,
    );
    let pipeline_iid = pipeline["iid"].as_i64().unwrap().to_string();
    let environment = api(
        &owner,
        "POST",
        &format!("{private_scope}/environments"),
        Some(json!({"name":"staging"})),
        201,
    );
    let graphql = |actor: &str, project: &Value| {
        let payload = json!({
            "query": "query($path: ID!, $pipeline: ID!) {
                project(fullPath: $path) {
                    id name fullPath
                    repository { rootRef }
                    pipeline(iid: $pipeline) {
                        id iid status sha ref path user { id }
                        commit { id } stages { nodes { id } }
                        errorMessages { nodes { id } }
                        detailedStatus { detailsPath action { id } }
                    }
                    ciPipelineCreationInputs(ref: \"main\") { name }
                    projectPlanLimits { ciPipelineSchedules }
                    pipelineSchedules { nodes { id } }
                    environment(name: \"staging\") { id name }
                    environments { nodes { id } }
                }
            }",
            "variables": {"path": project["path_with_namespace"], "pipeline": pipeline_iid},
        })
        .to_string();
        let (status, body) = request(&base, "/api/graphql", &["-H", actor, "--json", &payload]);
        assert_eq!(status, 200);
        let response: Value = serde_json::from_str(&body).unwrap();
        assert!(response.get("errors").is_none(), "{response}");
        response["data"]["project"].clone()
    };
    let metadata = |response: &Value, project: &Value| {
        assert_eq!(
            response["id"],
            format!("gid://gitlab/Project/{}", project["id"])
        );
        assert_eq!(response["name"], project["name"]);
        assert_eq!(response["fullPath"], project["path_with_namespace"]);
    };
    let guest_only = |visible: bool| {
        let result = graphql(&visitor, &private);
        metadata(&result, &private);
        assert_eq!(result["repository"], Value::Null);
        let summary = &result["pipeline"];
        if visible {
            let owner_view = graphql(&owner, &private);
            assert_eq!(
                summary["id"],
                format!("gid://gitlab/Ci::Pipeline/{}", pipeline["id"])
            );
            assert_eq!(summary["iid"], pipeline_iid);
            assert!(summary["status"].is_string());
            assert_eq!(summary["status"], owner_view["pipeline"]["status"]);
            for field in [
                "sha",
                "ref",
                "path",
                "user",
                "commit",
                "stages",
                "errorMessages",
            ] {
                assert_eq!(summary.get(field), Some(&Value::Null), "{field}: {summary}");
            }
            assert_eq!(
                summary["detailedStatus"],
                json!({"detailsPath":null,"action":null})
            );
        } else {
            assert_eq!(summary, &Value::Null);
        }
        for field in [
            "ciPipelineCreationInputs",
            "pipelineSchedules",
            "environment",
            "environments",
        ] {
            assert_eq!(result.get(field), Some(&Value::Null), "{field}: {result}");
        }
        assert_eq!(
            result["projectPlanLimits"],
            json!({"ciPipelineSchedules":null})
        );
    };
    let environment_id = format!("gid://gitlab/Environment/{}", environment["id"]);
    let reader = |result: &Value| {
        metadata(result, &private);
        assert_eq!(result["pipeline"]["iid"], pipeline_iid);
        assert_eq!(result["pipelineSchedules"]["nodes"], json!([]));
        assert_eq!(
            result["environment"],
            json!({"id":environment_id,"name":"staging"})
        );
        assert_eq!(
            result["environments"]["nodes"],
            json!([{"id":environment_id}])
        );
    };
    let owner_result = graphql(&owner, &private);
    reader(&owner_result);
    assert!(
        owner_result["projectPlanLimits"]["ciPipelineSchedules"]
            .as_i64()
            .unwrap()
            > 0
    );
    assert!(owner_result["ciPipelineCreationInputs"].is_array());

    metadata(&graphql(&visitor, &public), &public);
    assert_eq!(graphql(&visitor, &private), Value::Null);
    let visitor_id = api(&visitor, "GET", "/user", None, 200)["id"].clone();
    let members = format!("{private_scope}/members");
    let member = format!("{members}/{visitor_id}");
    api(
        &owner,
        "POST",
        &members,
        Some(json!({"user_id":visitor_id,"access_level":10})),
        201,
    );
    guest_only(true);
    let set_ci = |public_jobs, builds_access_level| {
        api(
            &owner,
            "PUT",
            &private_scope,
            Some(json!({"public_jobs":public_jobs,"builds_access_level":builds_access_level})),
            200,
        );
    };
    set_ci(false, "enabled");
    guest_only(false);
    set_ci(true, "private");
    guest_only(true);
    set_ci(true, "disabled");
    guest_only(false);

    // Reproduce a project created before the settings were persisted.
    checked(Command::new("psql").args([
        "-d",
        postgres.dsn.as_str(),
        "-v",
        "ON_ERROR_STOP=1",
        "-c",
        "UPDATE public.forge_projects SET public_jobs=NULL,builds_access_level=NULL WHERE owner='owner' AND name='private-graphql'",
    ]));
    guest_only(false);
    set_ci(true, "enabled");
    guest_only(true);
    api(
        &owner,
        "PUT",
        &member,
        Some(json!({"access_level":20})),
        200,
    );
    let reporter = graphql(&visitor, &private);
    reader(&reporter);
    assert_eq!(
        reporter["projectPlanLimits"]["ciPipelineSchedules"],
        Value::Null
    );
    assert_eq!(reporter["ciPipelineCreationInputs"], Value::Null);
    api(
        &owner,
        "PUT",
        &member,
        Some(json!({"access_level":10})),
        200,
    );
    guest_only(true);
    api(&owner, "DELETE", &member, None, 204);
    assert_eq!(graphql(&visitor, &private), Value::Null);
    metadata(&graphql(&visitor, &public), &public);
}
