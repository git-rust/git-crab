use super::{Postgres, checked, request, serve};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use std::{io::Write, process::Command};

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn inherited_planner_reads_an_enabled_branch_without_push_access() {
    use super::{Api, GitAccount};

    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "owner");
    let member = GitAccount::create(&db, root.path(), &base, "member");
    let api = Api::new(&base, &owner);
    let peer = Api::new(&base, &member);
    let user = peer.get("/api/v4/user")["id"].clone();
    let group = api.post(
        "/api/v4/groups",
        json!({"name":"Planning","path":"planning","visibility":"private"}),
    );
    let project = api.post(
        "/api/v4/projects",
        json!({
            "name":"work","namespace_id":group["id"],"visibility":"private",
            "initialize_with_readme":true,"default_branch":"main",
            "repository_access_level":"enabled","builds_access_level":"disabled"
        }),
    );
    let scope = format!("/api/v4/projects/{}", project["id"]);
    let branches = format!("{scope}/repository/branches");
    let branch = format!("{branches}/main");
    let expected = api.get(&branch);
    let tip = expected["commit"]["id"].as_str().unwrap();
    let members = format!("/api/v4/groups/{}/members", group["id"]);
    let grant = format!("{members}/{user}");
    api.post(&members, json!({"user_id":user,"access_level":10}));
    for level in [10, 15, 20, 15] {
        if level != 10 {
            api.put(&grant, json!({"access_level":level}));
        }
        let effective = api.get(&format!("{scope}/members/all/{user}"));
        assert_eq!(effective["access_level"], level);
        for path in [scope.as_str(), "/api/v4/projects/planning%2Fwork"] {
            let detail = peer.get(path);
            assert_eq!(detail["permissions"]["group_access"]["access_level"], level);
            assert!(detail["permissions"]["project_access"].is_null());
            let url = format!("{path}/repository/branches/main");
            if level == 10 {
                peer.expect("GET", &url, None, 403);
            } else {
                let result = peer.get(&url);
                assert_eq!(result["commit"]["id"], tip);
                assert_eq!(result["can_push"], false);
                assert_eq!(result["default"], true);
            }
        }
    }
    // Only the single-branch GET has this additional read policy.
    peer.expect("GET", &branches, None, 403);
    peer.expect("GET", &format!("{scope}/repository/tags"), None, 403);
    let head = request(&base, &branch, &["--head", "--header", &member.private]);
    assert_eq!(head.0, 403);
    api.put(
        &scope,
        json!({"repository_access_level":"disabled","merge_requests_access_level":"disabled"}),
    );
    peer.expect("GET", &branch, None, 404);
    api.put(&scope, json!({"repository_access_level":"private"}));
    peer.expect("GET", &branch, None, 403);
    api.put(&scope, json!({"repository_access_level":"enabled"}));
    assert_eq!(peer.get(&branch)["commit"]["id"], tip);
    api.expect("DELETE", &grant, None, 204);
    peer.expect("GET", &branch, None, 404);
    api.post(
        &format!("{scope}/members"),
        json!({"user_id":user,"access_level":15}),
    );
    peer.expect("GET", &branch, None, 403);
    api.expect("DELETE", &format!("{scope}/members/{user}"), None, 204);
    let other = api.post(
        "/api/v4/groups",
        json!({"name":"External","path":"outside","visibility":"private"}),
    );
    api.post(
        &format!("/api/v4/groups/{}/members", other["id"]),
        json!({"user_id":user,"access_level":20}),
    );
    api.post(
        &format!("{scope}/share"),
        json!({"group_id":other["id"],"group_access":15}),
    );
    let shared = peer.get(&scope);
    assert_eq!(shared["permissions"]["group_access"]["access_level"], 15);
    peer.expect("GET", &branch, None, 403);
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl or a disposable CE with two users"]
fn legacy_branch_protection_updates_the_exact_existing_branch() {
    use super::{deploy_keys::api, paired::with_project};
    with_project(
        json!({"visibility":"private","default_branch":"main","initialize_with_readme":true}),
        |base, owner, peer, project| {
            let path = format!("/api/v4/projects/{}", project["id"]);
            let branches = format!("{path}/repository/branches");
            let rules = format!("{path}/protected_branches");
            let branch =
                |name: &str| api(base, &format!("{branches}/{name}"), owner, "GET", None, 200);
            let protect = |args| {
                api(
                    base,
                    &format!("{branches}/copy/protect"),
                    owner,
                    "PUT",
                    Some(args),
                    200,
                )
            };
            for name in ["copy", "already", "topic/a"] {
                api(
                    base,
                    &branches,
                    owner,
                    "POST",
                    Some(json!({"branch":name,"ref":"main"})),
                    201,
                );
                assert_eq!(branch(&name.replace('/', "%2F"))["protected"], false);
            }
            let member = api(base, "/api/v4/user", peer, "GET", None, 200);
            api(
                base,
                &format!("{path}/members"),
                owner,
                "POST",
                Some(json!({"user_id":member["id"],"access_level":30})),
                201,
            );
            api(
                base,
                &format!("{branches}/copy/protect"),
                peer,
                "PUT",
                Some(json!({})),
                403,
            );
            assert_eq!(branch("copy")["protected"], false);

            let copy = protect(json!({}));
            assert_eq!(copy["name"], "copy");
            assert_eq!(copy["protected"], true);
            assert_eq!(branch("copy")["protected"], true);
            assert_eq!(copy["developers_can_push"], false);
            assert_eq!(copy["developers_can_merge"], false);

            api(
                base,
                &rules,
                owner,
                "POST",
                Some(json!({"name":"already"})),
                201,
            );
            assert_eq!(branch("already")["protected"], true);
            let unprotect = format!("{branches}/already/unprotect");
            api(base, &unprotect, peer, "PUT", Some(json!({})), 403);
            assert_eq!(branch("already")["protected"], true);
            let changed = api(base, &unprotect, owner, "PUT", Some(json!({})), 200);
            assert_eq!(changed["name"], "already");
            assert_eq!(changed["protected"], false);
            assert_eq!(branch("already")["protected"], false);
            api(base, &unprotect, owner, "PUT", None, 200);
            api(base, &format!("{rules}/already"), owner, "GET", None, 404);

            protect(json!({"developers_can_push":true,"developers_can_merge":true}));
            assert_eq!(branch("copy")["developers_can_push"], true);
            let updated = protect(json!({"developers_can_push":false}));
            assert_eq!(updated["developers_can_push"], false);
            assert_eq!(updated["developers_can_merge"], true);
            assert_eq!(branch("copy")["developers_can_merge"], true);
            api(
                base,
                &format!("{branches}/copy/protect"),
                owner,
                "PUT",
                Some(json!({"developers_can_merge":"invalid"})),
                400,
            );
            assert_eq!(branch("copy")["developers_can_merge"], true);
            for action in ["protect", "unprotect"] {
                api(
                    base,
                    &format!("{branches}/missing/{action}"),
                    owner,
                    "PUT",
                    Some(json!({})),
                    404,
                );
            }
            api(base, &format!("{rules}/missing"), owner, "GET", None, 404);
            api(
                base,
                &rules,
                owner,
                "POST",
                Some(json!({"name":"topic/*"})),
                201,
            );
            api(
                base,
                &format!("{branches}/topic%2Fa/unprotect"),
                owner,
                "PUT",
                Some(json!({})),
                200,
            );
            assert_eq!(branch("topic%2Fa")["protected"], true);
        },
    );
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl or a disposable CE with two users"]
fn commit_history_pages_match_the_branch_and_preserve_parents() {
    use super::{deploy_keys::api, paired::with_project};
    with_project(
        json!({"visibility":"private","default_branch":"main","initialize_with_readme":true}),
        |base, owner, outsider, project| {
            let path = format!("/api/v4/projects/{}/repository/commits", project["id"]);
            let first = api(
                base,
                &path,
                owner,
                "POST",
                Some(json!({
                    "branch":"topic", "start_branch":"main", "commit_message":"Add café\n\nFirst file",
                    "actions":[{"action":"create","file_path":"one.txt","content":"Fixture\n"}]
                })),
                201,
            );
            let second = api(
                base,
                &path,
                owner,
                "POST",
                Some(json!({
                    "branch":"topic", "commit_message":"Second file",
                    "actions":[{"action":"create","file_path":"two.txt","content":"Two\n"}]
                })),
                201,
            );
            let list = |options: &str| {
                api(
                    base,
                    &format!("{path}?ref_name=topic&{options}"),
                    owner,
                    "GET",
                    None,
                    200,
                )
            };
            let rows = list("per_page=20");
            assert_eq!(rows.as_array().unwrap().len(), 3);
            assert_eq!(rows[0]["id"], second["id"]);
            assert_eq!(rows[1]["id"], first["id"]);
            assert_eq!(rows[0]["parent_ids"], json!([first["id"]]));
            assert_eq!(rows[1]["parent_ids"], json!([rows[2]["id"]]));
            assert_eq!(rows[1]["title"], "Add café");
            assert_eq!(list("per_page=1&page=2")[0], rows[1]);
            assert_eq!(list("per_page=1&page=4"), json!([]));
            assert_eq!(list("path=one.txt&follow=false")[0]["id"], first["id"]);
            assert_eq!(list("path=one.txt&follow=true")[0]["id"], first["id"]);
            api(
                base,
                &format!("{path}?ref_name=topic"),
                outsider,
                "GET",
                None,
                404,
            );
        },
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn protected_branch_deletion_and_unprotected_merge_respect_roles() {
    let scratch = tempfile::tempdir().unwrap();
    let root = scratch.path();
    let postgres = Postgres::start(root);
    let account = |name| {
        let token = checked(postgres.forge().args(["create-user", name]));
        let token = std::str::from_utf8(&token).unwrap().trim();
        let basic = STANDARD.encode(format!("{name}:{token}"));
        let mut headers = tempfile::NamedTempFile::new_in(root).unwrap();
        writeln!(headers, "Authorization: Basic {basic}").unwrap();
        let argument = format!("@{}", headers.path().display());
        (headers, argument, basic)
    };
    let (_owner_file, owner, owner_basic) = account("owner");
    let (_maintainer_file, maintainer, _) = account("maintainer");
    let (_developer_file, developer, _) = account("developer");
    let (_reporter_file, reporter, _) = account("reporter");
    let (_app, base) = serve(postgres.forge(), root);
    let call = |actor: &str, method, route: &str, data: Option<Value>, expected| {
        let mut options = vec!["-H", actor, "-X", method];
        let payload = data.map(|value| value.to_string());
        if let Some(payload) = payload.as_deref() {
            options.extend(["--json", payload]);
        }
        let (status, body) = request(&base, route, &options);
        assert_eq!(status, expected, "{method} {route}: {body}");
        body
    };
    let json_call = |actor, method, route: &str, data, expected| {
        serde_json::from_str::<Value>(&call(actor, method, route, data, expected)).unwrap()
    };
    let post = |route: &str, data| json_call(&owner, "POST", route, Some(data), 201);
    let project = post(
        "/api/v4/projects",
        json!({"name":"branch-authority","initialize_with_readme":true,"merge_method":"ff"}),
    );
    let scope = format!("/api/v4/projects/{}", project["id"]);
    let branches = format!("{scope}/repository/branches");
    for (actor, level) in [(&maintainer, 40), (&developer, 30), (&reporter, 20)] {
        let user = json_call(actor, "GET", "/api/v4/user", None, 200);
        post(
            &format!("{scope}/members"),
            json!({"user_id":user["id"],"access_level":level}),
        );
    }
    for branch in ["protected-rest", "release/web", "feature", "review-target"] {
        post(&branches, json!({"branch":branch,"ref":"main"}));
    }
    let rules = format!("{scope}/protected_branches");
    let initial_rule = json_call(&owner, "GET", &format!("{rules}/main"), None, 200);
    assert_eq!(initial_rule["push_access_levels"][0]["access_level"], 40);
    assert_eq!(initial_rule["merge_access_levels"][0]["access_level"], 40);
    assert_eq!(initial_rule["allow_force_push"], false);
    let default = json_call(&developer, "GET", &format!("{branches}/main"), None, 200);
    assert_eq!(default["protected"], true);
    assert_eq!(default["can_push"], false);
    for pattern in ["protected-rest", "release/*"] {
        post(
            &rules,
            json!({"name":pattern,"push_access_level":0,"merge_access_level":0}),
        );
    }
    let protected = format!("{branches}/protected-rest");
    let initial = json_call(&owner, "GET", &protected, None, 200);
    let bare = std::fs::read_dir(root.join("repos"))
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .find(|path| path.extension().is_some_and(|ext| ext == "git"))
        .unwrap();
    checked(
        Command::new("git")
            .arg("--git-dir")
            .arg(bare)
            .args(["pack-refs", "--all", "--prune"]),
    );
    call(&developer, "DELETE", &protected, None, 400);
    let mut config = tempfile::NamedTempFile::new_in(root).unwrap();
    writeln!(
        config,
        "[http]\nextraHeader = Authorization: Basic {owner_basic}"
    )
    .unwrap();
    let url = project["http_url_to_repo"].as_str().unwrap();
    let client = root.join("client.git");
    checked(Command::new("git").args(["init", "--bare"]).arg(&client));
    let git = |args: &[&str]| {
        Command::new("git")
            .current_dir(&client)
            .args(args)
            .env("GIT_CONFIG_GLOBAL", config.path())
            .env("GIT_CONFIG_NOSYSTEM", "1")
            .env("GIT_TERMINAL_PROMPT", "0")
            .env_remove("GIT_CONFIG_COUNT")
            .env_remove("GIT_CONFIG_PARAMETERS")
            .output()
            .unwrap()
    };
    let denied = git(&["push", url, ":refs/heads/protected-rest"]);
    assert!(!denied.status.success());
    assert!(String::from_utf8_lossy(&denied.stderr).contains("pre-receive hook declined"));
    let ref_sha = initial["commit"]["id"].as_str().unwrap();
    let listed = git(&["ls-remote", url, "refs/heads/protected-rest"]);
    assert!(listed.status.success());
    assert_eq!(
        listed.stdout,
        format!("{ref_sha}\trefs/heads/protected-rest\n").as_bytes()
    );
    call(&maintainer, "DELETE", &protected, None, 204);
    call(&maintainer, "GET", &protected, None, 404);
    call(
        &maintainer,
        "GET",
        &format!("{rules}/protected-rest"),
        None,
        200,
    );
    let path = project["path_with_namespace"].as_str().unwrap();
    let web_delete = format!("/{path}/-/branches/release%2Fweb");
    let web_post = |actor| {
        request(
            &base,
            &web_delete,
            &["-H", actor, "--data", "_method=delete"],
        )
    };
    assert_eq!(web_post(&developer).0, 400);
    assert_eq!(web_post(&maintainer).0, 303);
    call(
        &maintainer,
        "GET",
        &format!("{branches}/release%2Fweb"),
        None,
        404,
    );
    call(&owner, "DELETE", &format!("{branches}/main"), None, 400);
    assert_eq!(
        json_call(&owner, "GET", &format!("{branches}/main"), None, 200)["commit"]["id"],
        ref_sha
    );

    let commit = json_call(
        &developer,
        "POST",
        &format!("{scope}/repository/files/specimen.txt"),
        Some(json!({
            "branch":"feature","content":"ordinary merge","commit_message":"Add specimen"
        })),
        201,
    );
    assert_eq!(commit["branch"], "feature");
    let feature = json_call(&developer, "GET", &format!("{branches}/feature"), None, 200);
    post(
        &rules,
        json!({"name":"merge-only/*","push_access_level":0,"merge_access_level":30}),
    );
    let safe = json_call(
        &developer,
        "POST",
        &branches,
        Some(json!({"branch":"merge-only/safe","ref":"main"})),
        201,
    );
    assert_eq!(safe["protected"], true);
    assert_eq!(safe["commit"]["id"], ref_sha);
    call(
        &developer,
        "POST",
        &branches,
        Some(json!({"branch":"merge-only/unsafe","ref":"feature"})),
        400,
    );
    assert!(git(&["fetch", url, "refs/heads/main"]).status.success());
    let git_target = format!("{ref_sha}:refs/heads/merge-only/git");
    let denied = git(&["push", url, &git_target]);
    assert!(!denied.status.success());
    assert!(String::from_utf8_lossy(&denied.stderr).contains("pre-receive hook declined"));
    let mr = json_call(
        &developer,
        "POST",
        &format!("{scope}/merge_requests"),
        Some(json!({
            "title":"Merge unprotected branches","source_branch":"feature","target_branch":"review-target"
        })),
        201,
    );
    let merge = format!("{scope}/merge_requests/{}/merge", mr["iid"]);
    let sha = &feature["commit"]["id"];
    call(&reporter, "PUT", &merge, Some(json!({"sha":sha})), 401);
    assert_eq!(
        json_call(
            &owner,
            "GET",
            &format!("{branches}/review-target"),
            None,
            200
        )["commit"]["id"],
        ref_sha
    );
    assert_eq!(
        json_call(&developer, "PUT", &merge, Some(json!({"sha":sha})), 200)["state"],
        "merged"
    );
    assert_eq!(
        json_call(
            &owner,
            "GET",
            &format!("{branches}/review-target"),
            None,
            200
        )["commit"]["id"],
        *sha
    );

    let update_default = |actor, branch, expected| {
        call(
            actor,
            "PUT",
            &scope,
            Some(json!({"default_branch":branch})),
            expected,
        )
    };
    update_default(&developer, "review-target", 403);
    update_default(&maintainer, "missing", 400);
    assert_eq!(
        json_call(&owner, "GET", &scope, None, 200)["default_branch"],
        "main"
    );
    let updated: Value =
        serde_json::from_str(&update_default(&maintainer, "review-target", 200)).unwrap();
    assert_eq!(updated["default_branch"], "review-target");
    let head = git(&["ls-remote", "--symref", url, "HEAD"]);
    assert!(head.status.success());
    assert_eq!(
        head.stdout,
        format!(
            "ref: refs/heads/review-target\tHEAD\n{}\tHEAD\n",
            sha.as_str().unwrap()
        )
        .as_bytes()
    );
    call(
        &owner,
        "DELETE",
        &format!("{branches}/review-target"),
        None,
        400,
    );

    post(&branches, json!({"branch":"tag-only","ref":"main"}));
    post(
        &format!("{scope}/repository/files/tag-only.txt"),
        json!({"branch":"tag-only","content":"tag-only content","commit_message":"Add tag-only content"}),
    );
    post(
        &format!("{scope}/repository/tags"),
        json!({"tag_name":"tag-only-source","ref":"tag-only"}),
    );
    post(
        &rules,
        json!({"name":"*","push_access_level":0,"merge_access_level":30}),
    );
    call(
        &maintainer,
        "DELETE",
        &format!("{branches}/tag-only"),
        None,
        204,
    );
    call(
        &developer,
        "POST",
        &branches,
        Some(json!({"branch":"without-protected-ancestor","ref":"tag-only-source"})),
        400,
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn repository_feature_access_controls_code_without_hiding_project_metadata() {
    let scratch = tempfile::tempdir().unwrap();
    let root = scratch.path();
    let postgres = Postgres::start(root);
    let account = |name| {
        let token = checked(postgres.forge().args(["create-user", name]));
        let token = std::str::from_utf8(&token).unwrap().trim();
        let basic = STANDARD.encode(format!("{name}:{token}"));
        let mut headers = tempfile::NamedTempFile::new_in(root).unwrap();
        writeln!(headers, "Authorization: Basic {basic}").unwrap();
        let argument = format!("@{}", headers.path().display());
        (headers, argument, basic)
    };
    let (_owner_file, owner, owner_basic) = account("owner");
    let (_reporter_file, reporter, reporter_basic) = account("reporter");
    let (_guest_file, guest, guest_basic) = account("guest");
    let (_outsider_file, outsider, outsider_basic) = account("outsider");
    let (_app, base) = serve(postgres.forge(), root);
    let call = |actor: Option<&str>, method, route: &str, data: Option<Value>, expected| {
        let mut options = vec!["-X", method];
        if let Some(actor) = actor {
            options.extend(["-H", actor]);
        }
        let payload = data.map(|value| value.to_string());
        if let Some(payload) = payload.as_deref() {
            options.extend(["--json", payload]);
        }
        let (status, body) = request(&base, route, &options);
        assert_eq!(status, expected, "{method} {route}: {body}");
        body
    };
    let json_call = |actor, method, route: &str, data, expected| {
        serde_json::from_str::<Value>(&call(actor, method, route, data, expected)).unwrap()
    };
    let owner = Some(owner.as_str());
    let post = |route: &str, value| json_call(owner, "POST", route, Some(value), 201);
    let project = post(
        "/api/v4/projects",
        json!({"name":"repository-access","visibility":"public","initialize_with_readme":true}),
    );
    assert_eq!(project["repository_access_level"], "enabled");
    let project_id = project["id"].as_i64().unwrap();
    let scope = format!("/api/v4/projects/{project_id}");
    let name = project["path_with_namespace"].as_str().unwrap();
    let url = project["http_url_to_repo"].as_str().unwrap();
    let member = json_call(Some(reporter.as_str()), "GET", "/api/v4/user", None, 200);
    post(
        &format!("{scope}/members"),
        json!({"user_id":member["id"],"access_level":20}),
    );
    let visitor = json_call(Some(guest.as_str()), "GET", "/api/v4/user", None, 200);
    post(
        &format!("{scope}/members"),
        json!({"user_id":visitor["id"],"access_level":10}),
    );
    post(
        &format!("{scope}/repository/branches"),
        json!({"branch":"sample","ref":"main"}),
    );
    let marker = "ordinary repository access fixture\n";
    post(
        &format!("{scope}/repository/files/specimen.txt"),
        json!({"branch":"sample","content":marker,"commit_message":"Add specimen"}),
    );
    let branch = format!("{scope}/repository/branches/sample");
    let initial = json_call(owner, "GET", &branch, None, 200);
    let tip = initial["commit"]["id"].as_str().unwrap();
    let issue = post(
        &format!("{scope}/issues"),
        json!({"title":"Repository access fixture issue"}),
    );
    let wiki = format!("{scope}/wikis");
    post(
        &wiki,
        json!({"title":"Original Wiki","content":"Independent content"}),
    );
    let issue_path = format!("{scope}/issues/{}", issue["iid"]);
    let graphql = json!({"query":"query($path: ID!) { project(fullPath: $path) { name repository { rootRef } } }", "variables":{"path":name}});
    let raw = format!("/{name}/-/raw/sample/specimen.txt");
    let blob = format!("/{name}/-/blob/sample/specimen.txt");
    let info_refs = format!("/{name}.git/info/refs?service=git-upload-pack");
    let tree = format!("{scope}/repository/tree?ref=sample");
    let file = format!("{scope}/repository/files/specimen.txt?ref=sample");
    let commit = format!("{scope}/repository/commits/{tip}");
    let compare = format!("/{name}/-/compare/main...sample?format=diff");
    let browser_branches = format!("/{name}/-/branches");
    let rest_compare = format!("{scope}/repository/compare?from=main&to=sample");
    let base_id = initial["commit"]["parent_ids"][0].as_str().unwrap();
    let short = format!("{}...{}", &base_id[..8], &tip[..8]);
    let diff = call(None, "GET", &compare, None, 200);
    assert!(diff.contains("specimen.txt"));
    assert_eq!(
        call(
            None,
            "GET",
            &format!("/{name}/-/compare/{short}?format=diff"),
            None,
            200
        ),
        diff
    );
    let full = json_call(owner, "GET", &rest_compare, None, 200);
    let changes = full["diffs"].as_array().unwrap();
    assert_eq!(changes.len(), 1);
    assert_eq!(changes[0]["new_path"], "specimen.txt");
    assert_eq!(changes[0].get("generated_file"), Some(&Value::Null));
    let abbreviated = json_call(
        owner,
        "GET",
        &format!(
            "{scope}/repository/compare?from={}&to={}",
            &base_id[..8],
            &tip[..8]
        ),
        None,
        200,
    );
    for key in ["commits", "diffs"] {
        assert_eq!(abbreviated[key], full[key]);
    }
    let code_routes = [
        (&tree, 403),
        (&file, 403),
        (&commit, 404),
        (&branch, 404),
        (&blob, 404),
        (&compare, 404),
        (&browser_branches, 404),
        (&rest_compare, 403),
    ];
    let expected_ref = format!("{tip}\trefs/heads/sample\n");
    let roles = [
        ("owner", owner, Some(owner_basic.as_str()), true),
        (
            "reporter",
            Some(reporter.as_str()),
            Some(reporter_basic.as_str()),
            true,
        ),
        (
            "guest",
            Some(guest.as_str()),
            Some(guest_basic.as_str()),
            true,
        ),
        (
            "outsider",
            Some(outsider.as_str()),
            Some(outsider_basic.as_str()),
            false,
        ),
        ("anonymous", None, None, false),
    ];
    let check_state = |state, run_git| {
        assert_eq!(
            json_call(owner, "GET", &wiki, None, 200)[0]["title"],
            "Original Wiki"
        );
        call(
            owner,
            "POST",
            &format!("/{name}.git/info/lfs/objects/batch"),
            Some(json!({"operation":"download","objects":[{"oid":"a".repeat(64),"size":1}]})),
            if state == "disabled" { 403 } else { 200 },
        );
        for (role, actor, basic, member) in roles {
            let allowed = matches!(state, "enabled" | "legacy") || (state == "private" && member);
            let project = json_call(actor, "GET", &scope, None, 200);
            assert_eq!(project["id"], project_id);
            assert_eq!(project["visibility"], "public");
            call(actor, "GET", &format!("/{name}"), None, 200);
            if actor.is_none() || state == "legacy" {
                assert!(
                    project["repository_access_level"].is_null(),
                    "{state} {role}"
                );
            } else {
                assert_eq!(project["repository_access_level"], state, "{state} {role}");
            }
            if allowed {
                assert_eq!(project["default_branch"], "main");
            } else {
                assert!(project["default_branch"].is_null(), "{state} {role}");
            }
            assert_eq!(
                json_call(actor, "GET", &issue_path, None, 200)["id"],
                issue["id"]
            );
            for (route, denied) in code_routes {
                let response = call(
                    actor,
                    "GET",
                    route,
                    None,
                    if allowed { 200 } else { denied },
                );
                if !allowed {
                    assert!(!response.contains(marker.trim()), "{state} {role} {route}");
                } else if route == &file {
                    let file: Value = serde_json::from_str(&response).unwrap();
                    assert_eq!(
                        STANDARD.decode(file["content"].as_str().unwrap()).unwrap(),
                        marker.as_bytes()
                    );
                } else if route == &compare {
                    assert!(response.contains(marker.trim()), "{state} {role} {route}");
                }
            }
            let text = call(actor, "GET", &raw, None, if allowed { 200 } else { 404 });
            if allowed {
                assert_eq!(text, marker, "{state} {role}");
            } else {
                assert!(!text.contains(marker.trim()), "{state} {role}");
            }
            let result = json_call(actor, "POST", "/api/graphql", Some(graphql.clone()), 200);
            let graph = &result["data"]["project"];
            assert_eq!(graph["name"], "repository-access");
            if allowed {
                assert_eq!(graph["repository"]["rootRef"], "main", "{state} {role}");
            } else {
                assert!(graph["repository"].is_null(), "{state} {role}");
            }
            call(
                actor,
                "GET",
                &info_refs,
                None,
                if allowed {
                    200
                } else if actor.is_some() {
                    403
                } else {
                    401
                },
            );
            if run_git {
                let mut config = tempfile::NamedTempFile::new_in(root).unwrap();
                if let Some(basic) = basic {
                    writeln!(config, "[http]\nextraHeader = Authorization: Basic {basic}").unwrap();
                }
                let refs = Command::new("git")
                    .args(["ls-remote", url, "refs/heads/sample"])
                    .env("GIT_CONFIG_GLOBAL", config.path())
                    .env("GIT_CONFIG_NOSYSTEM", "1")
                    .env("GIT_TERMINAL_PROMPT", "0")
                    .env_remove("GIT_CONFIG_COUNT")
                    .env_remove("GIT_CONFIG_PARAMETERS")
                    .output()
                    .unwrap();
                assert_eq!(refs.status.success(), allowed, "{state} {role}");
                if allowed {
                    assert_eq!(refs.stdout, expected_ref.as_bytes(), "{state} {role}");
                } else {
                    assert!(refs.stdout.is_empty(), "{state} {role}");
                }
            }
        }
    };
    check_state("enabled", true);
    for level in ["private", "disabled"] {
        let invalid = json_call(
            owner,
            "PUT",
            &scope,
            Some(json!({"repository_access_level":level,"topics":["uncommitted-topic"]})),
            400,
        );
        let failures = invalid["message"].as_object().unwrap();
        for field in [
            "project_feature.merge_requests_access_level",
            "project_feature.builds_access_level",
        ] {
            assert_eq!(
                failures[field],
                json!(["cannot have higher visibility level than repository access level"])
            );
        }
        let unchanged = json_call(owner, "GET", &scope, None, 200);
        for field in [
            "repository_access_level",
            "builds_access_level",
            "merge_requests_access_level",
            "topics",
        ] {
            assert_eq!(
                unchanged[field], project[field],
                "{field} changed on rejected update"
            );
        }
    }
    json_call(
        Some(reporter.as_str()),
        "PUT",
        &scope,
        Some(json!({"repository_access_level":"private"})),
        403,
    );
    for level in ["private", "disabled"] {
        let value = json!({"repository_access_level":level,"merge_requests_access_level":level,"builds_access_level":level});
        let updated = json_call(owner, "PUT", &scope, Some(value.clone()), 200);
        for field in [
            "repository_access_level",
            "merge_requests_access_level",
            "builds_access_level",
        ] {
            assert_eq!(updated[field], value[field]);
        }
        check_state(level, true);
    }
    post(
        &wiki,
        json!({"title":"Wiki during restriction","content":"Repository is disabled"}),
    );
    let reopened = json_call(
        owner,
        "PUT",
        &scope,
        Some(json!({"repository_access_level":"enabled"})),
        200,
    );
    for field in ["merge_requests_access_level", "builds_access_level"] {
        assert_eq!(reopened[field], "disabled");
    }
    check_state("enabled", true);
    checked(Command::new("psql").args([
        "-d",
        postgres.dsn.as_str(),
        "-Atq",
        "-c",
        &format!("UPDATE public.forge_projects SET repository_access_level=NULL WHERE api_id={project_id}"),
    ]));
    check_state("legacy", false);
    assert_eq!(
        json_call(owner, "GET", &branch, None, 200)["commit"]["id"],
        tip
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn default_branch_git_head_recovers_after_database_commit_failure_and_restart() {
    let scratch = tempfile::tempdir().unwrap();
    let root = scratch.path();
    let postgres = Postgres::start(root);
    let token = checked(postgres.forge().args(["create-user", "owner"]));
    let basic = STANDARD.encode(format!(
        "owner:{}",
        std::str::from_utf8(&token).unwrap().trim()
    ));
    let mut headers = tempfile::NamedTempFile::new_in(root).unwrap();
    writeln!(headers, "Authorization: Basic {basic}").unwrap();
    let credentials = format!("@{}", headers.path().display());
    let (app, base) = serve(postgres.forge(), root);
    let post = |path, data| {
        let (status, body) = request(&base, path, &["-H", &credentials, "--json", data]);
        assert_eq!(status, 201, "{body}");
        serde_json::from_str::<Value>(&body).unwrap()
    };
    let project = post(
        "/api/v4/projects",
        r#"{"name":"recovery","initialize_with_readme":true}"#,
    );
    let number = project["id"].as_i64().unwrap();
    let scope = format!("/api/v4/projects/{number}");
    post(
        &format!("{scope}/repository/branches"),
        r#"{"branch":"candidate","ref":"main"}"#,
    );
    let sql = |statement: &str| {
        checked(Command::new("psql").args([
            "-d",
            postgres.dsn.as_str(),
            "-Atq",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            statement,
        ]))
    };
    let id = String::from_utf8(sql(&format!(
        "SELECT id FROM public.forge_projects WHERE api_id={number}"
    )))
    .unwrap();
    let git_dir = root.join("repos").join(format!("{}.git", id.trim()));
    let pending = git_dir.join("forge-default-branch-pending");
    let git = |args: &[&str]| {
        checked(
            Command::new("git")
                .arg("--git-dir")
                .arg(&git_dir)
                .args(args),
        )
    };
    let read = |base, path| {
        let (status, body) = request(base, path, &["-H", &credentials]);
        assert_eq!(status, 200, "{body}");
        serde_json::from_str::<Value>(&body).unwrap()["default_branch"].clone()
    };
    sql(
        "CREATE FUNCTION reject_default_branch_commit() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'test commit failure'; END $$;
         CREATE CONSTRAINT TRIGGER reject_default_branch_commit AFTER UPDATE ON public.projects
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
            WHEN (OLD.default_branch IS DISTINCT FROM NEW.default_branch)
            EXECUTE FUNCTION reject_default_branch_commit()",
    );
    let update = |base| {
        request(
            base,
            &scope,
            &[
                "-H",
                &credentials,
                "-X",
                "PUT",
                "--json",
                r#"{"default_branch":"candidate"}"#,
            ],
        )
    };
    let (status, _) = update(&base);
    assert_eq!(status, 500);
    assert_eq!(read(&base, &scope), "main");
    assert_eq!(git(&["symbolic-ref", "HEAD"]), b"refs/heads/main\n");
    assert!(!pending.exists());
    sql("DROP TRIGGER reject_default_branch_commit ON public.projects");

    // Model loss of the database connection after Git published and before SQL committed.
    std::fs::write(&pending, []).unwrap();
    git(&["symbolic-ref", "HEAD", "refs/heads/candidate"]);
    let main = format!("{scope}/repository/branches/main");
    assert_eq!(
        request(&base, &main, &["-H", &credentials, "-X", "DELETE"]).0,
        400
    );
    assert_eq!(request(&base, &main, &["-H", &credentials]).0, 200);
    drop(app);

    let (_app, restarted) = serve(postgres.forge(), root);
    assert_eq!(read(&restarted, &scope), "main");
    assert_eq!(git(&["symbolic-ref", "HEAD"]), b"refs/heads/main\n");
    assert!(!pending.exists());
    assert_eq!(update(&restarted).0, 200);
    assert_eq!(read(&restarted, &scope), "candidate");
    assert_eq!(git(&["symbolic-ref", "HEAD"]), b"refs/heads/candidate\n");
    assert!(!pending.exists());
}
