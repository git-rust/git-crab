use super::{
    Postgres,
    deploy_keys::{api, auth_for},
    request, serve,
};
use serde_json::{Value, json};

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn namespace_locks_and_upload_policy_follow_the_owning_group() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "registry-owner");
    let (_app, base) = serve(db.forge(), root.path());
    let create = |path, data| api(&base, path, &owner, "POST", Some(data), 201);
    let group = create(
        "/api/v4/groups",
        json!({"name":"tools","path":"tools","visibility":"private"}),
    );
    let project = create(
        "/api/v4/projects",
        json!({"name":"releases","namespace_id":group["id"],"visibility":"private"}),
    );
    let update = |input: Value| {
        let payload = json!({
            "query": "mutation ($input: UpdateNamespacePackageSettingsInput!) {
                updateNamespacePackageSettings(input: $input) {
                    errors packageSettings {
                        npmPackageRequestsForwarding genericDuplicatesAllowed
                    }
                }
            }",
            "variables":{"input":input},
        });
        let result = api(&base, "/api/graphql", &owner, "POST", Some(payload), 200);
        assert!(result.get("errors").is_none(), "{result}");
        result["data"]["updateNamespacePackageSettings"].clone()
    };
    let parent = update(json!({
        "namespacePath":"tools", "lockNpmPackageRequestsForwarding":true,
        "npmPackageRequestsForwarding":false, "genericDuplicatesAllowed":false,
        "genericDuplicateExceptionRegex":"assets|allowed",
    }));
    assert_eq!(parent["errors"], json!([]));
    let override_input = json!({
        "namespacePath":"tools/releases","npmPackageRequestsForwarding":true,
        "genericDuplicatesAllowed":true,
    });
    let denied = update(override_input.clone());
    assert!(denied["packageSettings"].is_null());
    assert!(!denied["errors"].as_array().unwrap().is_empty());
    let unlocked =
        update(json!({"namespacePath":"tools","lockNpmPackageRequestsForwarding":false}));
    assert_eq!(unlocked["errors"], json!([]));
    let saved = update(override_input);
    assert_eq!(
        saved["packageSettings"]["npmPackageRequestsForwarding"],
        true
    );
    let payload = json!({
        "query": "query { namespace(fullPath: \"tools/releases\") {
            packageSettings { npmPackageRequestsForwarding genericDuplicatesAllowed }
        } }",
    });
    let read = api(&base, "/api/graphql", &owner, "POST", Some(payload), 200);
    assert_eq!(
        read["data"]["namespace"]["packageSettings"],
        saved["packageSettings"]
    );

    // CE stores overrides on the project namespace, but the registry uses its parent.
    let packages = format!("/api/v4/projects/{}/packages", project["id"]);
    let auth = format!("@{}", owner.path().display());
    assert_eq!(
        request(&base, &format!("{packages}/npm/absent"), &["-H", &auth]).0,
        404
    );
    let upload = |name, filename| {
        let path = format!("{packages}/generic/{name}/1.0/{filename}");
        request(
            &base,
            &path,
            &["-H", &auth, "-X", "PUT", "--data-binary", "bytes"],
        )
        .0
    };
    assert_eq!(upload("assets-extra", "release.zip"), 201);
    assert_eq!(upload("assets-extra", "release.zip"), 400);
    assert_eq!(upload("assets-extra", "other.zip"), 201);
    assert_eq!(upload("assets", "release.zip"), 201);
    assert_eq!(upload("assets", "release.zip"), 201);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn reporter_reads_package_settings_without_project_write_access() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let reader = auth_for(&db, "reader");
    let (_app, base) = serve(db.forge(), root.path());
    let user = api(&base, "/api/v4/user", &reader, "GET", None, 200);
    let create = |path, data| api(&base, path, &owner, "POST", Some(data), 201);
    let group = create(
        "/api/v4/groups",
        json!({"name":"Team","path":"team","visibility":"private"}),
    );
    let project = create(
        "/api/v4/projects",
        json!({"name":"sample","namespace_id":group["id"],"visibility":"private"}),
    );
    let path = format!("/api/v4/projects/{}", project["id"]);
    create(
        &format!("{path}/members"),
        json!({"user_id":user["id"],"access_level":20}),
    );
    let get = |url: &str| api(&base, url, &reader, "GET", None, 200);
    let check = |enabled: bool, level: &str| {
        let owner_detail = api(&base, &path, &owner, "GET", None, 200);
        assert_eq!(owner_detail["packages_enabled"], enabled);
        assert_eq!(owner_detail["package_registry_access_level"], level);
        let detail = get(&path);
        let list = get("/api/v4/projects?search=sample");
        for row in [&detail, &list[0]] {
            assert_eq!(row["id"], project["id"]);
            assert_eq!(row["packages_enabled"], enabled);
            assert_eq!(row["package_registry_access_level"], level);
            assert!(row.get("build_timeout").is_none());
        }
    };
    check(true, "enabled");
    api(
        &base,
        &path,
        &reader,
        "PUT",
        Some(json!({"packages_enabled":false})),
        403,
    );
    check(true, "enabled");
    api(
        &base,
        &path,
        &owner,
        "PUT",
        Some(json!({"packages_enabled":false})),
        200,
    );
    check(false, "disabled");
    api(
        &base,
        &path,
        &reader,
        "PUT",
        Some(json!({"package_registry_access_level":"public"})),
        403,
    );
    check(false, "disabled");
    api(
        &base,
        &path,
        &owner,
        "PUT",
        Some(json!({"package_registry_access_level":"private"})),
        200,
    );
    check(false, "private");
    let simple = get("/api/v4/projects?search=sample&simple=true");
    assert_eq!(simple[0]["id"], project["id"]);
    assert!(simple[0].get("package_registry_access_level").is_none());
    assert!(simple[0].get("packages_enabled").is_none());
    assert_eq!(request(&base, &path, &[]).0, 404);
}
