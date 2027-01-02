use super::{
    Postgres, checked,
    deploy_keys::{api, auth_for},
    request, serve,
};
use serde_json::json;
use std::{net::TcpListener, process::Command};

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn integrations_mask_endpoints_check_roles_and_allow_archived_disable() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "integration-owner");
    let developer = auth_for(&db, "integration-developer");
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let origin = format!("http://{}", listener.local_addr().unwrap());
    let mut command = db.forge();
    command.env_remove("FORGE_IRKER_SERVERS");
    command.env("FORGE_WEBHOOK_LOCAL_ORIGINS", &origin);
    let (_app, base) = serve(command, root.path());
    let user = api(&base, "/api/v4/user", &developer, "GET", None, 200);
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"notifications","visibility":"public"})),
        201,
    );
    let path = format!("/api/v4/projects/{}", project["id"]);
    let list = format!("{path}/integrations");
    let slack = format!("{path}/services/slack");
    assert_eq!(request(&base, &list, &[]).0, 401);
    api(
        &base,
        &format!("{path}/members"),
        &owner,
        "POST",
        Some(json!({"user_id":user["id"],"access_level":30})),
        201,
    );
    api(&base, &list, &developer, "GET", None, 403);
    api(&base, &slack, &developer, "PUT", Some(json!({})), 403);
    api(&base, &slack, &owner, "GET", None, 404);
    api(&base, &slack, &owner, "PUT", Some(json!({})), 400);
    api(&base, &format!("{list}/unknown"), &owner, "GET", None, 400);
    api(
        &base,
        &format!("{list}/unknown"),
        &owner,
        "PUT",
        Some(json!({})),
        404,
    );
    api(
        &base,
        &format!("{list}/irker"),
        &owner,
        "PUT",
        Some(json!({"recipients":"test"})),
        400,
    );
    let endpoint = format!("{origin}/synthetic-token");
    api(
        &base,
        &format!("{list}/discord"),
        &owner,
        "PUT",
        Some(json!({"webhook":endpoint})),
        400,
    );
    let saved = api(
        &base,
        &slack,
        &owner,
        "PUT",
        Some(
            json!({"webhook":endpoint,"username":"bot","push_channel":"#notify","push_events":false,"unexpected":"ignored"}),
        ),
        200,
    );
    assert_eq!(saved["slug"], "slack");
    assert_eq!(saved["push_events"], false);
    assert_eq!(saved["properties"]["notify_only_broken_pipelines"], true);
    assert_eq!(saved["properties"]["push_channel"], "#notify");
    assert!(saved["properties"].get("webhook").is_none());
    assert!(saved["properties"].get("unexpected").is_none());
    assert!(!saved.to_string().contains("synthetic-token"));
    assert_eq!(
        saved,
        api(&base, &format!("{list}/slack"), &owner, "GET", None, 200)
    );
    let active = api(&base, &list, &owner, "GET", None, 200);
    assert_eq!(active[0]["id"], saved["id"]);
    assert!(active[0].get("properties").is_none());
    let encrypted=checked(Command::new("psql").args(["-d",db.dsn.as_str(),"-Anqt","-c",
        "SELECT properties IS NOT NULL AND position(convert_to('synthetic-token','UTF8') IN properties)=0 FROM integrations"]));
    assert_eq!(encrypted, b"t\n");
    let header = format!("@{}", owner.path().display());
    assert_eq!(
        request(
            &base,
            &slack,
            &[
                "-H",
                &header,
                "-X",
                "DELETE",
                "-H",
                "If-Unmodified-Since: Sat, 01 Jan 2000 00:00:00 GMT"
            ]
        )
        .0,
        412
    );
    api(&base, &format!("{path}/archive"), &owner, "POST", None, 201);
    api(&base, &list, &owner, "GET", None, 403);
    api(&base, &slack, &developer, "DELETE", None, 403);
    api(&base, &slack, &owner, "DELETE", None, 204);
    api(
        &base,
        &format!("{path}/unarchive"),
        &owner,
        "POST",
        None,
        201,
    );
    assert_eq!(api(&base, &list, &owner, "GET", None, 200), json!([]));
    let inactive = api(&base, &slack, &owner, "GET", None, 200);
    assert_eq!(inactive["active"], false);
    assert_eq!(inactive["id"], saved["id"]);
    assert_eq!(inactive["push_events"], false);
    assert!(inactive["properties"]["username"].is_null());
    api(&base, &slack, &owner, "DELETE", None, 204);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn integrations_group_defaults_and_local_overrides() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "integration-owner");
    let maintainer = auth_for(&db, "integration-maintainer");
    let outsider = auth_for(&db, "integration-outsider");
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let origin = format!("http://{}", listener.local_addr().unwrap());
    let start = || {
        let mut command = db.forge();
        command.env("FORGE_WEBHOOK_LOCAL_ORIGINS", &origin);
        serve(command, root.path())
    };
    let (app, base) = start();
    let sql = |query: &str| {
        checked(Command::new("psql").args([
            "-XqAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-d",
            db.dsn.as_str(),
            "-c",
            query,
        ]))
    };
    let group = api(
        &base,
        "/api/v4/groups",
        &owner,
        "POST",
        Some(json!({"name":"team","path":"team","visibility":"private"})),
        201,
    );
    let user = api(&base, "/api/v4/user", &maintainer, "GET", None, 200);
    api(
        &base,
        "/api/v4/groups/team/members",
        &owner,
        "POST",
        Some(json!({"user_id":user["id"],"access_level":40})),
        201,
    );
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"demo","namespace_id":group["id"],"visibility":"private"})),
        201,
    );
    let group_path = "/api/v4/groups/team/integrations/mattermost";
    let project_path = "/api/v4/projects/team%2Fdemo/integrations/mattermost";
    for slug in ["apple-app-store", "google-play", "jenkins"] {
        let invalid = format!("/api/v4/groups/team/integrations/{slug}");
        assert_eq!(request(&base, &invalid, &["-X", "PUT"]).0, 401);
        for method in ["GET", "PUT", "DELETE"] {
            api(&base, &invalid, &owner, method, None, 400);
        }
    }
    api(
        &base,
        "/api/v4/projects/team%2Fdemo/integrations/zentao",
        &owner,
        "PUT",
        Some(json!({"url": origin, "api_token":"synthetic", "zentao_product_xid":"123"})),
        400,
    );
    let endpoint = format!("{origin}/group-secret");
    let custom = format!("{origin}/project-secret");
    api(&base, group_path, &maintainer, "GET", None, 403);
    api(
        &base,
        project_path,
        &maintainer,
        "PUT",
        Some(json!({"webhook":custom,"use_inherited_settings":true})),
        400,
    );
    let parent = api(
        &base,
        group_path,
        &owner,
        "PUT",
        Some(json!({"webhook":endpoint,"username":"shared"})),
        200,
    );
    assert_eq!(parent["inherited"], false);
    assert!(parent["properties"].get("group_mention_channel").is_none());
    // CE registers literal PUT routes. GET still matches the generic slug route.
    for prefix in [
        "/api/v4/groups/team/integrations",
        "/api/v4/projects/team%2Fdemo/integrations",
        "/api/v4/projects/team%2Fdemo/services",
    ] {
        let unknown = format!("{prefix}/not-a-fixture-integration");
        let (status, body) = request(&base, &unknown, &["-X", "PUT"]);
        assert_eq!(status, 404);
        assert_eq!(
            serde_json::from_str::<serde_json::Value>(&body).unwrap(),
            json!({"error": "404 Not Found"})
        );
        api(&base, &unknown, &owner, "PUT", Some(json!({})), 404);
        api(&base, &unknown, &owner, "GET", None, 400);
        assert_eq!(request(&base, &unknown, &[]).0, 401);
        let known = format!("{prefix}/asana");
        assert_eq!(request(&base, &known, &["-X", "PUT"]).0, 401);
    }
    assert_eq!(parent, api(&base, group_path, &owner, "GET", None, 200));
    let inherited = api(&base, project_path, &maintainer, "GET", None, 200);
    assert_eq!(inherited["inherited"], true);
    assert_eq!(inherited["properties"]["username"], "shared");
    assert!(!inherited.to_string().contains("group-secret"));
    let own = api(
        &base,
        project_path,
        &maintainer,
        "PUT",
        Some(json!({"webhook":custom,"username":"local","use_inherited_settings":false})),
        200,
    );
    assert_eq!(own["inherited"], false);
    assert_eq!(own["properties"]["username"], "local");
    // The PUT returns the local public values with the inheritance flag set.
    // A new request resolves the effective parent immediately.
    let response = api(
        &base,
        project_path,
        &maintainer,
        "PUT",
        Some(json!({"webhook":custom,"use_inherited_settings":true})),
        200,
    );
    assert_eq!(response["inherited"], true);
    assert_eq!(response["properties"], own["properties"]);
    assert!(!response.to_string().contains("project-secret"));
    let effective = api(&base, project_path, &maintainer, "GET", None, 200);
    assert_eq!(effective["properties"]["username"], "shared");
    api(
        &base,
        project_path,
        &maintainer,
        "PUT",
        Some(json!({"webhook":custom,"username":"local","use_inherited_settings":false})),
        200,
    );
    api(&base, project_path, &maintainer, "DELETE", None, 204);
    assert_eq!(
        api(&base, project_path, &maintainer, "GET", None, 200)["active"],
        false
    );
    api(
        &base,
        project_path,
        &maintainer,
        "PUT",
        Some(json!({"webhook":custom,"use_inherited_settings":true})),
        200,
    );
    let restored = api(&base, project_path, &maintainer, "GET", None, 200);
    assert_eq!(restored["properties"]["username"], "shared");
    assert_eq!(restored["inherited"], true);
    api(&base, project_path, &maintainer, "DELETE", None, 204);
    assert_eq!(
        api(&base, project_path, &maintainer, "GET", None, 200)["active"],
        false
    );
    api(
        &base,
        group_path,
        &owner,
        "PUT",
        Some(json!({"webhook":endpoint,"username":"updated"})),
        200,
    );
    let updated = api(&base, project_path, &maintainer, "GET", None, 200);
    assert_eq!(updated["properties"]["username"], "updated");
    assert_eq!(updated["inherited"], true);
    assert_eq!(updated["active"], true);

    let child = api(
        &base,
        "/api/v4/groups",
        &owner,
        "POST",
        Some(json!({"name":"child","path":"child","parent_id":group["id"]})),
        201,
    );
    sql("SELECT setval(pg_get_serial_sequence('public.projects','id'), 2147483649, false)");
    let nested = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"nested","namespace_id":child["id"],"visibility":"private"})),
        201,
    );
    assert_eq!(nested["id"], 2_147_483_649_i64);
    let local_path = format!("/api/v4/projects/{}/integrations/mattermost", nested["id"]);
    api(
        &base,
        &local_path,
        &owner,
        "PUT",
        Some(json!({"webhook":custom,"username":"local","use_inherited_settings":false})),
        200,
    );
    assert_eq!(
        sql(&format!(
            "SELECT pg_typeof(project_id),
                    count(*) FILTER (WHERE group_id={} AND project_id IS NULL),
                    count(*) FILTER (WHERE group_id IS NULL AND project_id::text='{}')
             FROM integrations GROUP BY 1",
            group["id"], nested["id"]
        )),
        b"bigint|1|1\n"
    );
    // Scheduling deletion changes the path. Exercise both groups by stable ID.
    let team = format!("/api/v4/groups/{}", group["id"]);
    let list = format!("{team}/integrations");
    let detail = format!("{list}/mattermost");
    api(&base, &list, &owner, "GET", None, 200);
    api(&base, &team, &owner, "DELETE", None, 202);
    let auth = format!("@{}", owner.path().display());
    for path in [list, format!("/api/v4/groups/{}/integrations", child["id"])] {
        let (status, body) = request(&base, &path, &["-H", &auth]);
        assert_eq!(status, 403);
        assert_eq!(
            serde_json::from_str::<serde_json::Value>(&body).unwrap(),
            json!({"message":"403 Forbidden"})
        );
        api(&base, &path, &outsider, "GET", None, 404);
    }
    api(&base, &detail, &owner, "GET", None, 403);
    api(
        &base,
        &detail,
        &owner,
        "PUT",
        Some(json!({"webhook":endpoint})),
        403,
    );
    api(&base, &detail, &maintainer, "DELETE", None, 403);
    api(&base, &detail, &owner, "DELETE", None, 204);
    api(&base, &format!("{team}/restore"), &owner, "POST", None, 201);
    assert_eq!(
        api(&base, &detail, &owner, "GET", None, 200)["active"],
        false
    );
    let inherited_path = format!("/api/v4/projects/{}/integrations/mattermost", project["id"]);
    let verify = |base: &str| {
        let inherited = api(base, &inherited_path, &owner, "GET", None, 200);
        assert_eq!(inherited["active"], false);
        let local = api(base, &local_path, &owner, "GET", None, 200);
        assert_eq!(local["active"], true);
        assert_eq!(local["inherited"], false);
        assert_eq!(local["properties"]["username"], "local");
    };
    verify(&base);
    drop(app);
    let (_app, base) = start();
    verify(&base);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn wiki_links_follow_project_visibility_and_never_receive_events() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "wiki-owner");
    let outsider = auth_for(&db, "wiki-outsider");
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let origin = format!("http://{}", listener.local_addr().unwrap());
    let mut command = db.forge();
    command.env("FORGE_WEBHOOK_LOCAL_ORIGINS", &origin);
    let (_app, base) = serve(command, root.path());
    let create = |name: &str, visibility: &str| {
        api(
            &base,
            "/api/v4/projects",
            &owner,
            "POST",
            Some(json!({
                "name":name, "visibility":visibility, "wiki_access_level":"disabled"
            })),
            201,
        )
    };
    let public = create("public-docs", "public");
    let private = create("private-docs", "private");
    let external = format!("{origin}/wiki?doc=welcome#intro");
    let cloud = "https://docs.atlassian.net/wiki/spaces/project";
    let links = "/api/project-navigation/wiki/wiki-owner%2Fpublic-docs";
    let page = "/wiki-owner/public-docs/-/wikis/-/confluence";
    let integrations = format!("/api/v4/projects/{}/integrations", public["id"]);
    let cf = format!("{integrations}/confluence");
    let wiki = format!("{integrations}/external-wiki");
    assert_eq!(request(&base, page, &[]).0, 404);
    for rejected in [
        "javascript:alert(1)",
        "https://docs.atlassian.net.invalid/wiki",
        "https://docs.atlassian.net/wikipedia",
        "https://user@docs.atlassian.net/wiki",
    ] {
        api(
            &base,
            &cf,
            &owner,
            "PUT",
            Some(json!({"confluence_url":rejected})),
            400,
        );
    }
    api(
        &base,
        &wiki,
        &owner,
        "PUT",
        Some(json!({"external_wiki_url":"data:text/html,test"})),
        400,
    );
    let saved = api(
        &base,
        &wiki,
        &owner,
        "PUT",
        Some(json!({"external_wiki_url":external,"webhook":"ignored","push_events":true})),
        200,
    );
    assert_eq!(saved["properties"], json!({"external_wiki_url":external}));
    assert_eq!(saved["push_events"], true);
    api(
        &base,
        &cf,
        &owner,
        "PUT",
        Some(json!({"confluence_url":cloud})),
        200,
    );
    api(&base, &cf, &outsider, "GET", None, 403);
    let menu = api(&base, links, &outsider, "GET", None, 200);
    assert_eq!(
        menu,
        json!({"external":external,"confluence":true,"builtin":false})
    );
    let (status, html) = request(&base, page, &[]);
    assert_eq!(status, 200);
    assert!(html.contains(r#"data-page="projects:confluences:show""#));
    assert!(html.contains(r#"data-testid="wiki-empty-state""#));
    assert!(html.contains("/assets/page_bundles/wiki-"));
    assert!(html.contains("/assets/illustrations/empty-state/empty-wiki-md-"));
    assert!(html.contains("Confluence Workspace integration"));
    assert!(html.contains("Go to Confluence") && html.contains(cloud));
    let internal = format!("/api/v4/projects/{}/integrations/confluence", private["id"]);
    api(
        &base,
        &internal,
        &owner,
        "PUT",
        Some(json!({"confluence_url":cloud})),
        200,
    );
    for route in [
        "/api/project-navigation/wiki/wiki-owner%2Fprivate-docs",
        "/wiki-owner/private-docs/-/wikis/-/confluence",
    ] {
        assert_eq!(request(&base, route, &[]).0, 404);
        api(&base, route, &outsider, "GET", None, 404);
    }
    let none=checked(Command::new("psql").args(["-d",db.dsn.as_str(),"-Anqt","-c",
        "SELECT count(*) FROM public.forge_projects p CROSS JOIN LATERAL project_event_integrations(p.id,'push')"]));
    assert_eq!(none, b"0\n");
    api(&base, &cf, &owner, "DELETE", None, 204);
    assert_eq!(request(&base, page, &[]).0, 404);
    api(&base, &wiki, &owner, "DELETE", None, 204);
    assert_eq!(
        api(&base, links, &outsider, "GET", None, 200),
        json!({"external":null,"confluence":false,"builtin":false})
    );
}
