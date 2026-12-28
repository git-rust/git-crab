use super::{Postgres, checked, request, serve};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use std::{io::Write, process::Command};

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn external_account_visibility_follows_flag_and_membership() {
    let scratch = tempfile::tempdir().unwrap();
    let root = scratch.path();
    let postgres = Postgres::start(root);
    let bytes = checked(postgres.forge().args(["create-user", "owner"]));
    let admin_token = std::str::from_utf8(&bytes).unwrap().trim();
    checked(postgres.forge().args(["grant-instance-admin", "owner"]));
    let headers = |token| {
        let mut file = tempfile::NamedTempFile::new_in(root).unwrap();
        writeln!(file, "Authorization: Bearer {token}").unwrap();
        let option = format!("@{}", file.path().display());
        (file, option)
    };
    let (_admin_headers, admin) = headers(admin_token);
    let (_app, base) = serve(postgres.forge(), root);
    let api = |actor: &str, method: &str, path: &str, payload: Option<Value>, expected| {
        let mut options = vec!["-H", actor, "-X", method];
        let body = payload.map(|payload| payload.to_string());
        if let Some(body) = body.as_deref() {
            options.extend(["--json", body]);
        }
        let (status, body) = request(&base, &format!("/api/v4{path}"), &options);
        assert_eq!(status, expected, "{method} {path}: {body}");
        serde_json::from_str::<Value>(&body).unwrap_or(Value::Null)
    };
    let created = api(
        &admin,
        "POST",
        "/users",
        Some(json!({
            "username":"visitor", "name":"Test visitor", "email":"visitor@example.invalid",
            "password":"Synthetic test password", "skip_confirmation":true, "external":true,
        })),
        201,
    );
    assert_eq!(created["external"], true);
    let user_path = format!("/users/{}", created["id"]);
    let issued = api(
        &admin,
        "POST",
        &format!("{user_path}/personal_access_tokens"),
        Some(json!({"name":"Synthetic visibility check","scopes":["api","read_repository"]})),
        201,
    );
    let token = issued["token"].as_str().unwrap();
    let (_visitor_headers, visitor) = headers(token);
    assert_eq!(api(&visitor, "GET", "/user", None, 200)["external"], true);
    assert!(
        api(&visitor, "GET", &user_path, None, 200)
            .get("external")
            .is_none()
    );
    assert_eq!(api(&admin, "GET", &user_path, None, 200)["external"], true);
    let external_search = "/users?username=visitor&external=true";
    assert_eq!(
        api(&admin, "GET", external_search, None, 200)[0]["external"],
        true
    );
    let public_listing = api(&visitor, "GET", external_search, None, 200);
    assert_eq!(public_listing[0]["username"], "visitor");
    assert!(public_listing[0].get("external").is_none());
    api(
        &visitor,
        "PUT",
        &user_path,
        Some(json!({"external":false})),
        403,
    );
    let invalid = api(
        &admin,
        "PUT",
        &user_path,
        Some(json!({"external":"bogus"})),
        400,
    );
    assert_eq!(invalid["error"], "external is invalid");

    let create_project = |visibility: &str| {
        let group = api(
            &admin,
            "POST",
            "/groups",
            Some(
                json!({"name":format!("{visibility} group"),"path":format!("{visibility}-access"),
                        "visibility":visibility}),
            ),
            201,
        );
        let child = api(
            &admin,
            "POST",
            "/groups",
            Some(
                json!({"name":"Nested group","path":"nested","visibility":visibility,
                        "parent_id":group["id"]}),
            ),
            201,
        );
        let project = api(
            &admin,
            "POST",
            "/projects",
            Some(
                json!({"name":"code","namespace_id":child["id"],"visibility":visibility,
                       "initialize_with_readme":true,"default_branch":"main"}),
            ),
            201,
        );
        (group, child, project)
    };
    let internal = create_project("internal");
    let private = create_project("private");
    let package = format!(
        "/api/v4/projects/{}/packages/generic/visibility/1/report.txt",
        internal.2["id"]
    );
    assert_eq!(
        request(
            &base,
            &package,
            &["-H", &admin, "-X", "PUT", "--data-binary", "report"]
        )
        .0,
        201
    );
    let download = || request(&base, &package, &["-H", &visitor]);
    let basic = STANDARD.encode(format!("visitor:{token}"));
    let mut access = tempfile::NamedTempFile::new_in(root).unwrap();
    writeln!(access, "Authorization: Basic {basic}").unwrap();
    let browser = format!("@{}", access.path().display());
    let mut git_config = tempfile::NamedTempFile::new_in(root).unwrap();
    writeln!(
        git_config,
        "[http \"{base}/\"]\n    extraHeader = Authorization: Basic {basic}"
    )
    .unwrap();
    let verify_access = |fixture: &(Value, Value, Value), metadata: bool, code: bool| {
        let (group, child, project) = fixture;
        let scope = format!("/projects/{}", project["id"]);
        let project_path = project["path_with_namespace"].as_str().unwrap();
        let child_path = child["full_path"].as_str().unwrap();
        let metadata_status = if metadata { 200 } else { 404 };
        let code_status = if code {
            200
        } else if metadata {
            403
        } else {
            404
        };
        for group in [group, child] {
            api(
                &visitor,
                "GET",
                &format!("/groups/{}", group["id"]),
                None,
                metadata_status,
            );
        }
        let detail = api(&visitor, "GET", &scope, None, metadata_status);
        assert_eq!(detail["default_branch"].as_str(), code.then_some("main"));
        api(
            &visitor,
            "GET",
            &format!("{scope}/repository/tree"),
            None,
            code_status,
        );
        api(
            &visitor,
            "GET",
            &format!("{scope}/packages"),
            None,
            code_status,
        );
        assert_eq!(
            request(&base, &format!("/groups/{child_path}"), &["-H", &browser]).0,
            metadata_status,
        );
        let home = format!("/{project_path}");
        let (home_status, home_html) = request(&base, &home, &["-H", &browser]);
        assert_eq!(home_status, metadata_status);
        assert_eq!(
            home_html.contains(r#"data-can-read-code="false""#),
            metadata && !code,
        );
        if metadata && !code {
            for path in [
                format!("{home}?view=settings"),
                format!("{home}/edit"),
                format!("{home}/-/settings/merge_requests"),
                format!("{home}/-/settings/repository"),
                format!("{home}/-/branches"),
            ] {
                assert_eq!(request(&base, &path, &["-H", &browser]).0, 404);
            }
        }
        let blob = request(
            &base,
            &format!("{home}/-/blob/main/README.md"),
            &["-H", &browser],
        )
        .0;
        assert_eq!(blob, if code { 200 } else { 404 });
        let payload = json!({
            "query":"query($path: ID!) { project(fullPath: $path) {
                id repository {rootRef} userPermissions { downloadCode }
            } }",
            "variables":{"path":project_path},
        })
        .to_string();
        let (status, body) = request(&base, "/api/graphql", &["-H", &visitor, "--json", &payload]);
        assert_eq!(status, 200);
        let data: Value = serde_json::from_str(&body).unwrap();
        assert!(data.get("errors").is_none(), "{data}");
        let graphql = &data["data"]["project"];
        assert_eq!(!graphql.is_null(), metadata);
        if metadata {
            assert_eq!(graphql["userPermissions"]["downloadCode"], code);
            assert_eq!(
                graphql["repository"]["rootRef"].as_str(),
                code.then_some("main")
            );
        }
        let git = Command::new("git")
            .args([
                "ls-remote",
                "--exit-code",
                project["http_url_to_repo"].as_str().unwrap(),
                "refs/heads/main",
            ])
            .env("GIT_CONFIG_GLOBAL", git_config.path())
            .env("GIT_CONFIG_NOSYSTEM", "1")
            .env("GIT_TERMINAL_PROMPT", "0")
            .env_remove("GIT_CONFIG_COUNT")
            .env_remove("GIT_CONFIG_PARAMETERS")
            .output()
            .unwrap();
        assert_eq!(git.status.success(), code);
        assert_eq!(!git.stdout.is_empty(), code);
    };
    verify_access(&internal, false, false);
    assert_eq!(download().0, 404);
    api(
        &admin,
        "PUT",
        &user_path,
        Some(json!({"external":false})),
        200,
    );
    verify_access(&internal, true, true);
    assert_eq!(download(), (200, "report".to_owned()));
    for (level, status) in [("private", 200), ("disabled", 403), ("enabled", 200)] {
        api(
            &admin,
            "PUT",
            &format!("/projects/{}", internal.2["id"]),
            Some(json!({"package_registry_access_level":level})),
            200,
        );
        assert_eq!(download().0, status, "{level}");
    }
    let changed = api(
        &admin,
        "PUT",
        &user_path,
        Some(json!({"external":null})),
        200,
    );
    assert_eq!(changed.get("external"), Some(&Value::Null));
    for filter in ["external=true", "exclude_external=true"] {
        let path = format!("/users?username=visitor&{filter}");
        assert_eq!(api(&admin, "GET", &path, None, 200), json!([]));
    }
    verify_access(&internal, true, true);
    assert_eq!(download(), (200, "report".to_owned()));
    api(
        &admin,
        "PUT",
        &user_path,
        Some(json!({"external":"true"})),
        200,
    );
    verify_access(&internal, false, false);
    assert_eq!(download().0, 404);

    for fixture in [&internal, &private] {
        let members = format!("/groups/{}/members", fixture.0["id"]);
        let member = format!("{members}/{}", created["id"]);
        verify_access(fixture, false, false);
        api(
            &admin,
            "POST",
            &members,
            Some(json!({"user_id":created["id"],"access_level":10})),
            201,
        );
        verify_access(fixture, true, false);
        api(
            &admin,
            "PUT",
            &member,
            Some(json!({"access_level":20})),
            200,
        );
        verify_access(fixture, true, true);
        api(&admin, "DELETE", &member, None, 204);
        verify_access(fixture, false, false);
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn external_account_import_preserves_visibility_and_rejects_mismatched_mappings() {
    let scratch = tempfile::tempdir().unwrap();
    let root = scratch.path();
    let postgres = Postgres::start(root);
    let owner = checked(postgres.forge().args(["create-user", "owner"]));
    checked(postgres.forge().args(["create-user", "native"]));
    let source = root.join("accounts.ndjson");
    let mapping = root.join("existing.tsv");
    let normal = json!({"id":1,"username":"imported-normal","state":"active","user_type":0});
    let external = |id, username, flag| json!({"id":id,"username":username,"state":"active","user_type":0,"external":flag});
    let legacy_null =
        json!({"id":3,"username":"imported-null","state":"active","user_type":0,"external":null});
    let restricted =
        json!({"id":4,"username":"imported-bot","state":"active","user_type":6,"external":true});
    let write_source = |external: Value| {
        std::fs::write(
            &source,
            format!("{normal}\n{external}\n{legacy_null}\n{restricted}\n"),
        )
        .unwrap();
    };
    write_source(external(2, "imported-external", true));
    std::fs::write(&mapping, "2\tnative\n").unwrap();
    let importer = || {
        let mut command = postgres.forge();
        command
            .args([
                "import-accounts",
                "--source-instance",
                "ce-external",
                "--source",
            ])
            .arg(&source);
        command
    };
    let sql = |statement: &str| {
        let output = checked(Command::new("psql").args([
            "-d",
            postgres.dsn.as_str(),
            "-XqAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            statement,
        ]));
        std::str::from_utf8(&output).unwrap().trim().to_owned()
    };
    let rejected = |command: &mut Command| {
        let result = command.output().unwrap();
        assert!(!result.status.success());
        assert!(result.stdout.is_empty());
        assert!(String::from_utf8_lossy(&result.stderr).contains("different external flag"));
    };
    rejected(importer().arg("--existing").arg(&mapping));
    assert_eq!(sql("SELECT count(*) FROM gitlab_account_imports"), "0");
    assert_eq!(
        sql("SELECT count(*) FROM accounts WHERE username LIKE 'imported-%'"),
        "0"
    );

    assert_eq!(
        sql("SELECT external FROM accounts WHERE username='native'"),
        "f"
    );
    let expected = b"1\timported-normal\n2\timported-external\n3\timported-null\n4\timported-bot\n";
    assert_eq!(checked(&mut importer()).as_slice(), expected);
    assert_eq!(checked(&mut importer()).as_slice(), expected);
    assert_eq!(sql("SELECT count(*) FROM gitlab_account_imports"), "4");
    assert_eq!(
        sql("SELECT count(*) FROM accounts WHERE username LIKE 'imported-%'"),
        "4"
    );
    assert_eq!(
        sql("SELECT external FROM accounts WHERE username='imported-external'"),
        "t"
    );
    assert_eq!(
        sql("SELECT external FROM accounts WHERE username='imported-normal'"),
        "f"
    );

    assert_eq!(
        sql("SELECT external IS NULL FROM accounts WHERE username='imported-null'"),
        "t"
    );
    write_source(external(2, "imported-external", false));
    rejected(&mut importer());
    assert_eq!(sql("SELECT count(*) FROM gitlab_account_imports"), "4");
    assert_eq!(
        sql("SELECT external FROM accounts WHERE username='imported-external'"),
        "t"
    );
    write_source(external(2, "imported-external", true));
    sql("UPDATE accounts SET external=false WHERE username='imported-external'");
    rejected(&mut importer());
    assert_eq!(
        sql("SELECT external FROM accounts WHERE username='imported-external'"),
        "f"
    );
    sql("UPDATE accounts SET external=true WHERE username='imported-external'");
    assert_eq!(checked(&mut importer()).as_slice(), expected);

    let token = checked(postgres.forge().args(["rotate-token", "imported-external"]));
    let authorization = |name, bytes: &[u8]| {
        let token = std::str::from_utf8(bytes).unwrap().trim();
        STANDARD.encode(format!("{name}:{token}"))
    };
    let owner_basic = authorization("owner", &owner);
    let imported_basic = authorization("imported-external", &token);
    let mut admin = tempfile::NamedTempFile::new_in(root).unwrap();
    let mut visitor = tempfile::NamedTempFile::new_in(root).unwrap();
    writeln!(admin, "Authorization: Basic {owner_basic}").unwrap();
    writeln!(visitor, "Authorization: Basic {imported_basic}").unwrap();
    let admin = format!("@{}", admin.path().display());
    let visitor = format!("@{}", visitor.path().display());
    let (_app, base) = serve(postgres.forge(), root);
    let api = |actor: &str, method: &str, path: &str, payload: Option<Value>, expected| {
        let mut options = vec!["-H", actor, "-X", method];
        let body = payload.map(|payload| payload.to_string());
        if let Some(body) = body.as_deref() {
            options.extend(["--json", body]);
        }
        let (status, body) = request(&base, &format!("/api/v4{path}"), &options);
        assert_eq!(status, expected, "{method} {path}: {body}");
        serde_json::from_str::<Value>(&body).unwrap_or(Value::Null)
    };
    let project = |visibility: &str| {
        api(
            &admin,
            "POST",
            "/projects",
            Some(json!({
                "name":format!("import-{visibility}"),"visibility":visibility,
                "initialize_with_readme":true,"default_branch":"main",
            })),
            201,
        )
    };
    let public = project("public");
    let internal = project("internal");
    let scope = |project: &Value| format!("/projects/{}", project["id"]);
    let public_scope = scope(&public);
    let internal_scope = scope(&internal);
    let tree = |scope: &str| format!("{scope}/repository/tree");
    let viewer = api(&visitor, "GET", "/user", None, 200);
    assert_eq!(viewer["external"], true);
    let mut git_config = tempfile::NamedTempFile::new_in(root).unwrap();
    writeln!(
        git_config,
        "[http \"{base}/\"]\n    extraHeader = Authorization: Basic {imported_basic}"
    )
    .unwrap();
    let git_read = |project: &Value| {
        Command::new("git")
            .args([
                "ls-remote",
                "--exit-code",
                project["http_url_to_repo"].as_str().unwrap(),
                "refs/heads/main",
            ])
            .env("GIT_CONFIG_GLOBAL", git_config.path())
            .env("GIT_CONFIG_NOSYSTEM", "1")
            .env("GIT_TERMINAL_PROMPT", "0")
            .env_remove("GIT_CONFIG_COUNT")
            .env_remove("GIT_CONFIG_PARAMETERS")
            .output()
            .unwrap()
            .status
            .success()
    };
    api(&visitor, "GET", &tree(&public_scope), None, 200);
    assert!(git_read(&public));
    api(&visitor, "GET", &tree(&internal_scope), None, 404);
    assert!(!git_read(&internal));
    let members = format!("{internal_scope}/members");
    api(
        &admin,
        "POST",
        &members,
        Some(json!({"user_id":viewer["id"],"access_level":20})),
        201,
    );
    api(&visitor, "GET", &tree(&internal_scope), None, 200);
    assert!(git_read(&internal));
    api(
        &admin,
        "DELETE",
        &format!("{members}/{}", viewer["id"]),
        None,
        204,
    );
    api(&visitor, "GET", &tree(&internal_scope), None, 404);
    assert!(!git_read(&internal));
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn current_user_identities_for_local_accounts_only() {
    use super::deploy_keys::{api, auth_for};

    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let reader = auth_for(&db, "reader");
    let operator = auth_for(&db, "operator");
    checked(db.forge().args(["grant-instance-admin", "operator"]));

    // An explicit CE mapping also leaves the original login providers unknown.
    let mapped = auth_for(&db, "mapped");
    let source = root.path().join("accounts.ndjson");
    let aliases = root.path().join("existing.tsv");
    let row = json!({"id":923,"username":"source","state":"active","user_type":0,"external":false});
    std::fs::write(&source, format!("{row}\n")).unwrap();
    std::fs::write(&aliases, "923\tmapped\n").unwrap();
    checked(
        db.forge()
            .args(["import-accounts", "--source-instance", "ce-lab", "--source"])
            .arg(&source)
            .arg("--existing")
            .arg(&aliases),
    );

    let (_app, base) = serve(db.forge(), root.path());
    let current =
        |auth: &tempfile::NamedTempFile| api(&base, "/api/v4/user", auth, "GET", None, 200);
    for (name, actor) in [
        ("owner", &owner),
        ("reader", &reader),
        ("operator", &operator),
    ] {
        let own = current(actor);
        assert_eq!(own["username"], name);
        assert_eq!(own.get("identities"), Some(&json!([])));
        assert_eq!(own.get("two_factor_enabled"), Some(&json!(false)));
    }
    let imported = current(&mapped);
    assert_eq!(imported["username"], "mapped");
    assert!(imported.get("identities").is_none());
    assert!(imported.get("two_factor_enabled").is_none());

    // Only the owner completed setup. The reader's pending row must still report false.
    checked(Command::new("psql").args([
        "-XAtqw",
        "-v",
        "ON_ERROR_STOP=1",
        "-d",
        db.dsn.as_str(),
        "-c",
        "INSERT INTO account_totp(id,secret,last_counter)
         SELECT api_id,decode(repeat('00',48),'hex'),CASE WHEN username='owner' THEN 0 END
         FROM accounts WHERE username IN ('owner','reader')",
    ]));
    assert_eq!(current(&owner)["two_factor_enabled"], true);
    assert_eq!(current(&reader)["two_factor_enabled"], false);
    let id = current(&owner)["id"].as_i64().unwrap();
    let detail = api(
        &base,
        &format!("/api/v4/users/{id}"),
        &reader,
        "GET",
        None,
        200,
    );
    assert_eq!(detail["id"], id);
    assert!(detail.get("identities").is_none());
    assert!(detail.get("two_factor_enabled").is_none());
    let directory = api(
        &base,
        "/api/v4/users?username=owner",
        &reader,
        "GET",
        None,
        200,
    );
    assert_eq!(directory[0]["id"], id);
    assert!(directory[0].get("identities").is_none());
    assert!(directory[0].get("two_factor_enabled").is_none());
}
