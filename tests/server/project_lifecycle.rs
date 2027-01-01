use super::{
    Postgres, checked,
    deploy_keys::{api, auth_for},
    serve, wait_for,
};
use serde_json::json;
use std::process::Command;

#[test]
#[ignore = "requires local PostgreSQL, Git and curl"]
fn project_catalog_setting_persists_on_authenticated_detail_reads() {
    let dir = tempfile::tempdir().unwrap();
    let db = Postgres::start(dir.path());
    let owner = auth_for(&db, "owner");
    let reader = auth_for(&db, "reader");
    let (_app, base) = serve(db.forge(), dir.path());
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"catalog-check","visibility":"public","description":"Example catalog"})),
        201,
    );
    let path = format!("/api/v4/projects/{}", project["id"]);
    let user = api(&base, "/api/v4/user", &reader, "GET", None, 200);
    api(
        &base,
        &format!("{path}/members"),
        &owner,
        "POST",
        Some(json!({"user_id":user["id"],"access_level":20})),
        201,
    );
    let check = |expected: bool| {
        let by_name = api(
            &base,
            "/api/v4/projects/owner%2Fcatalog-check",
            &owner,
            "GET",
            None,
            200,
        );
        assert_eq!(by_name["cicd_catalog_enabled"], expected);
        let row = api(&base, &path, &reader, "GET", None, 200);
        assert_eq!(row["cicd_catalog_enabled"], expected);
        let list = api(
            &base,
            "/api/v4/projects?search=catalog-check",
            &owner,
            "GET",
            None,
            200,
        );
        assert_eq!(list[0]["id"], project["id"]);
        assert!(list[0].get("cicd_catalog_enabled").is_none());
        let (status, body) = super::request(&base, &path, &[]);
        assert_eq!(status, 200);
        let guest: serde_json::Value = serde_json::from_str(&body).unwrap();
        assert!(guest.get("cicd_catalog_enabled").is_none());
    };
    assert_eq!(project["cicd_catalog_enabled"], false);
    check(false);
    for enabled in [true, false] {
        let response = api(
            &base,
            &path,
            &owner,
            "PUT",
            Some(json!({"cicd_catalog_enabled":enabled})),
            200,
        );
        assert_eq!(response["cicd_catalog_enabled"], enabled);
        api(
            &base,
            &path,
            &reader,
            "PUT",
            Some(json!({"cicd_catalog_enabled":!enabled})),
            403,
        );
        check(enabled);
    }
    api(
        &base,
        &path,
        &owner,
        "PUT",
        Some(json!({"visibility":"private"})),
        200,
    );
    assert_eq!(super::request(&base, &path, &[]).0, 404);
}

#[test]
#[ignore = "requires local PostgreSQL, Git and curl"]
fn purge_preserves_reclaimed_routes_and_rechecks_ownership_after_restart() -> anyhow::Result<()> {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path();
    let db = Postgres::start(root);
    let owner = auth_for(&db, "owner");
    let developer = auth_for(&db, "developer");
    let sql = |query: &str| {
        String::from_utf8(checked(Command::new("psql").args([
            "-XAtq",
            "-v",
            "ON_ERROR_STOP=1",
            "-d",
            db.dsn.as_str(),
            "-c",
            query,
        ])))
        .unwrap()
        .trim()
        .to_owned()
    };
    let (app, base) = serve(db.forge(), root);
    let create = |name: &str| {
        let project = api(
            &base,
            "/api/v4/projects",
            &owner,
            "POST",
            Some(json!({"name":name,"initialize_with_readme":true})),
            201,
        );
        format!("/api/v4/projects/{}", project["id"])
    };
    let path = create("original");
    api(&base, "/owner/original/edit", &developer, "GET", None, 404);
    let header = format!("@{}", owner.path().display());
    let (status, page) = super::request(&base, "/owner/original/edit", &["-H", &header]);
    assert_eq!(status, 200);
    assert!(page.contains(r#"data-page="projects:edit""#));
    assert!(page.contains(r#"id="js-project-general-settings""#));
    let template = r#"<template class="js-project-permissions-form-data" type="application/json">"#;
    let (data, _) = page
        .split_once(template)
        .and_then(|(_, body)| body.split_once("</template>"))
        .ok_or_else(|| anyhow::anyhow!("missing project permissions template"))?;
    let permissions: serde_json::Value = serde_json::from_str(data)?;
    assert_eq!(permissions["registryAvailable"], false);
    let detail = api(&base, &path, &owner, "GET", None, 200);
    assert_eq!(detail["container_registry_access_level"], "enabled");
    let repo = sql("SELECT id FROM public.forge_projects WHERE name='original'");
    let storage = root.join("repos").join(format!("{repo}.git"));
    api(
        &base,
        &format!("{path}/snippets"),
        &owner,
        "POST",
        Some(json!({
            "title":"example", "visibility":"private",
            "files":[{"file_path":"demo.txt","content":"project snippet"}]
        })),
        201,
    );
    let snippet = sql("SELECT repo_id FROM snippets WHERE project_id IS NOT NULL");
    let snippet_storage = root.join("repos").join(format!("{snippet}.git"));
    let delete = |url: &str, body, status| api(&base, url, &owner, "DELETE", body, status);
    api(
        &base,
        &format!("{path}/issues"),
        &owner,
        "POST",
        Some(json!({"title":"kept across restore"})),
        201,
    );
    delete(
        &format!("{path}?permanently_remove=true&full_path=owner/original"),
        None,
        400,
    );
    api(&base, &format!("{path}/archive"), &owner, "POST", None, 201);
    api(&base, &format!("{path}/archive"), &owner, "POST", None, 400);
    api(
        &base,
        &format!("{path}/unarchive"),
        &owner,
        "POST",
        None,
        201,
    );
    delete(&path, None, 202);
    let replacement = create("original");
    let restored = api(&base, &format!("{path}/restore"), &owner, "POST", None, 201);
    assert!(restored["path"].as_str().unwrap().starts_with("original-"));
    api(&base, &format!("{path}/issues/1"), &owner, "GET", None, 200);
    delete(&path, None, 202);
    let current = api(&base, &path, &owner, "GET", None, 200);
    delete(&format!("{path}?permanently_remove=true"), None, 400);
    delete(
        &path,
        Some(json!({"permanently_remove":true,"full_path":"owner/original"})),
        400,
    );
    let confirmation =
        json!({"permanently_remove":true,"full_path":current["path_with_namespace"]});
    api(
        &base,
        &path,
        &developer,
        "DELETE",
        Some(confirmation.clone()),
        404,
    );
    assert!(storage.is_dir());
    assert!(snippet_storage.is_dir());
    delete(&path, Some(confirmation), 202);
    wait_for(18, "project storage cleanup", || {
        (!storage.exists() && !snippet_storage.exists()).then_some(())
    });
    api(&base, &path, &owner, "GET", None, 404);
    assert_eq!(
        api(&base, &replacement, &owner, "GET", None, 200)["path"],
        "original"
    );
    let expired = create("expired");
    let revoked = create("revoked");
    let recent = create("recent");
    for path in [&expired, &revoked, &recent] {
        delete(path, None, 202);
    }
    drop(app);
    sql("UPDATE public.forge_projects SET deletion_marked_at=now()-interval '31 days',
        deletion_marked_by=CASE WHEN original_slug='revoked' THEN 'developer' ELSE deletion_marked_by END
        WHERE original_slug IN ('expired','revoked')");
    let (_app, base) = serve(db.forge(), root);
    wait_for(18, "expired retention and loss of deletion rights", || {
        (sql("SELECT count(*) FROM public.forge_projects WHERE original_slug IN ('expired','revoked')") == "0")
            .then_some(())
    });
    api(&base, &expired, &owner, "GET", None, 404);
    let kept = api(&base, &revoked, &owner, "GET", None, 200);
    assert_eq!(kept["path"], "revoked");
    assert!(kept["marked_for_deletion_on"].is_null());
    assert!(api(&base, &recent, &owner, "GET", None, 200)["marked_for_deletion_on"].is_string());
    api(&base, &replacement, &owner, "GET", None, 200);
    Ok(())
}

#[test]
#[ignore = "requires local PostgreSQL, Git and curl"]
fn project_creation_omits_permissions_but_authenticated_reads_include_them() {
    let dir = tempfile::tempdir().unwrap();
    let db = Postgres::start(dir.path());
    let owner = auth_for(&db, "owner");
    let (_app, base) = serve(db.forge(), dir.path());
    let group = api(
        &base,
        "/api/v4/groups",
        &owner,
        "POST",
        Some(json!({"name":"Team", "path":"team", "visibility":"private"})),
        201,
    );
    let created = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"sample", "namespace_id":group["id"], "visibility":"private"})),
        201,
    );
    assert!(created.get("permissions").is_none());
    let path = format!("/api/v4/projects/{}", created["id"]);
    let detail = api(&base, &path, &owner, "GET", None, 200);
    let list = api(
        &base,
        "/api/v4/projects?search=sample",
        &owner,
        "GET",
        None,
        200,
    );
    for row in [&detail, &list[0]] {
        assert_eq!(row["id"], created["id"]);
        assert_eq!(row["permissions"]["group_access"]["access_level"], 50);
        assert_eq!(
            row["permissions"].get("project_access"),
            Some(&serde_json::Value::Null)
        );
    }
    assert_eq!(super::request(&base, &path, &[]).0, 404);
}
