use super::{
    Api, GitAccount, Postgres, checked,
    deploy_keys::{api, auth_for},
    request, serve, wait_for,
};
use serde_json::{Value, json};
use std::process::Command;

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn shared_runner_settings_follow_group_ancestry() {
    const FIELD: &str = "shared_runners_setting";
    const ENABLED: &str = "enabled";
    const OVERRIDABLE: &str = "disabled_and_overridable";
    const STRICT: &str = "disabled_and_unoverridable";
    let root = tempfile::tempdir().expect("group test directory");
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "owner");
    let maintainer = GitAccount::create(&db, root.path(), &base, "peer");
    let api = Api::new(&base, &owner);
    let peer = Api::new(&base, &maintainer);
    let create = |path: &str, parent: Option<i64>, expected: &str| {
        let mut data = json!({"name": path, "path": path});
        if let Some(id) = parent {
            data["parent_id"] = json!(id);
            data[FIELD] = json!(ENABLED);
        }
        let group = api.post("/api/v4/groups", data);
        assert_eq!(group[FIELD], expected);
        let id = group["id"].as_i64().expect("group ID");
        (id, format!("/api/v4/groups/{id}"))
    };
    let set = |path: &str, value: &str| {
        let updated = api.put(path, json!({(FIELD): value}));
        assert_eq!(updated[FIELD], value);
        assert_eq!(api.get(path)[FIELD], value);
    };
    let (parent, top) = create("runner-parent", None, ENABLED);
    assert_eq!(api.get("/api/v4/groups/runner-parent")[FIELD], ENABLED);
    let (child, sub) = create("first", Some(parent), ENABLED);
    let (_, leaf) = create("nested", Some(child), ENABLED);
    let (_, sibling) = create("second", Some(parent), ENABLED);
    api.post(
        &format!("{top}/members"),
        json!({
            "user_id": peer.get("/api/v4/user")["id"], "access_level": 40
        }),
    );
    peer.expect("PUT", &top, Some(json!({(FIELD): STRICT})), 403);
    let invalid_value = "shared_runners_setting does not have a valid value";
    let invalid_type = "shared_runners_setting is invalid";
    for (invalid, expected) in [
        (json!("unknown"), invalid_value),
        (json!("Enabled"), invalid_value),
        (json!("enabled "), invalid_value),
        (json!(true), invalid_type),
        (json!([ENABLED]), invalid_type),
        (json!({"disabled_and_unoverridable": null}), invalid_type),
    ] {
        let error = api.expect(
            "PUT",
            &top,
            Some(json!({(FIELD): invalid, "name": "unapplied"})),
            400,
        );
        let body: Value = serde_json::from_str(&error).expect("group parameter error");
        assert_eq!(body["error"], expected);
    }
    let unchanged = api.get(&top);
    assert_eq!(unchanged[FIELD], ENABLED);
    assert_eq!(unchanged["name"], "runner-parent");

    set(&sub, OVERRIDABLE);
    set(&top, OVERRIDABLE);
    assert_eq!(api.get(&sub)[FIELD], OVERRIDABLE);
    assert_eq!(api.get(&sibling)[FIELD], STRICT);
    assert_eq!(api.get(&leaf)[FIELD], STRICT);
    let (_, late) = create("late", Some(parent), OVERRIDABLE);
    set(&sub, ENABLED);
    set(&top, OVERRIDABLE);
    assert_eq!(api.get(&leaf)[FIELD], ENABLED);

    set(&top, STRICT);
    assert_eq!(api.get(&late)[FIELD], STRICT);
    assert_eq!(api.get(&leaf)[FIELD], STRICT);
    for value in [ENABLED, OVERRIDABLE] {
        let error = api.expect(
            "PUT",
            &sub,
            Some(json!({(FIELD): value, "name": "unapplied"})),
            400,
        );
        let body: Value = serde_json::from_str(&error).expect("group validation error");
        assert!(body["message"]["update_shared_runners"][0].is_string());
    }
    assert_eq!(api.get(&sub)["name"], "first");
    assert_eq!(api.get(&sub)[FIELD], STRICT);
    set(&top, OVERRIDABLE);
    assert_eq!(api.get(&sub)[FIELD], STRICT);
    set(&top, ENABLED);
    assert_eq!(api.get(&leaf)[FIELD], ENABLED);
    set(&sub, STRICT);
    set(&top, ENABLED);
    assert_eq!(api.get(&leaf)[FIELD], ENABLED);

    let target = api.post(
        "/api/v4/groups",
        json!({
            "name": "Destination", "path": "runner-target", (FIELD): STRICT
        }),
    );
    assert_eq!(target[FIELD], ENABLED);
    let dest = format!("/api/v4/groups/{}", target["id"]);
    set(&dest, STRICT);
    api.post(
        &format!("{sub}/transfer"),
        json!({"group_id": target["id"]}),
    );
    wait_for(15, "runner setting after transfer", || {
        (api.get(&sub)["parent_id"] == target["id"]).then_some(())
    });
    assert_eq!(api.get(&sub)[FIELD], STRICT);
    assert_eq!(api.get(&leaf)[FIELD], STRICT);
    assert_eq!(api.get(&sibling)[FIELD], ENABLED);

    let check_inactive = || {
        for path in [&top, &sibling] {
            let error = api.expect("PUT", path, Some(json!({(FIELD): STRICT})), 400);
            let body: Value = serde_json::from_str(&error).expect("group authorization error");
            assert_eq!(
                body["message"]["update_shared_runners"],
                json!(["Operation not allowed"])
            );
            assert_eq!(api.get(path)[FIELD], ENABLED);
        }
    };
    api.expect("POST", &format!("{top}/archive"), None, 200);
    check_inactive();
    api.expect("POST", &format!("{top}/unarchive"), None, 200);
    api.expect("DELETE", &top, None, 202);
    check_inactive();
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn shared_runner_retry_after_grandparent_disable() {
    const FIELD: &str = "shared_runners_setting";
    const OVERRIDABLE: &str = "disabled_and_overridable";
    const STRICT: &str = "disabled_and_unoverridable";
    let root = tempfile::tempdir().expect("group test directory");
    let db = Postgres::start(root.path());
    let token = checked(db.forge().args(["create-user", "owner"]));
    let token = str::from_utf8(&token).expect("create-user must return a UTF-8 token");
    let (_app, base) = serve(db.forge(), root.path());
    let owner = GitAccount::with_token(root.path(), &base, "owner", token.trim());
    let api = Api::new(&base, &owner);
    let create = |path: &str, parent: Option<i64>| {
        let mut data = json!({"name": path, "path": path, "visibility": "private"});
        if let Some(id) = parent {
            data["parent_id"] = json!(id);
        }
        let group = api.post("/api/v4/groups", data);
        assert_eq!(group[FIELD], "enabled");
        let id = group["id"].as_i64().expect("group ID");
        (id, format!("/api/v4/groups/{id}"))
    };
    let (top_id, top) = create("runner-top", None);
    let (middle_id, middle) = create("runner-middle", Some(top_id));
    let (_, leaf) = create("runner-leaf", Some(middle_id));
    let settings = || [&top, &middle, &leaf].map(|path| api.get(path)[FIELD].clone());
    let set = |path: &str, value: &str| {
        assert_eq!(api.put(path, json!({(FIELD): value}))[FIELD], value);
    };

    set(&leaf, OVERRIDABLE);
    set(&top, OVERRIDABLE);
    let inherited = settings();
    assert_eq!(
        inherited,
        [json!(OVERRIDABLE), json!(STRICT), json!(OVERRIDABLE)]
    );
    set(&leaf, OVERRIDABLE);
    assert_eq!(settings(), inherited);

    set(&leaf, STRICT);
    let error = api.expect("PUT", &leaf, Some(json!({(FIELD): OVERRIDABLE})), 400);
    let body: Value = serde_json::from_str(&error).expect("group validation error");
    let field = "allow_descendants_override_disabled_shared_runners";
    assert!(body["message"][field][0].is_string());
    assert!(body["message"]["update_shared_runners"][0].is_string());
    assert_eq!(
        settings(),
        [json!(OVERRIDABLE), json!(STRICT), json!(STRICT)]
    );
}

fn namespace_settings(db: &Postgres, group: &Value) -> serde_json::Result<Value> {
    let query = format!(
        "SELECT coalesce((SELECT json_build_array(archived,default_branch_name,
                allow_mfa_for_subgroups,setup_for_company,jobs_to_be_done)
             FROM public.namespace_settings WHERE namespace_id={}), 'null'::json)",
        group["id"]
    );
    namespace_sql(db, &query)
}

fn namespace_sql(db: &Postgres, query: &str) -> serde_json::Result<Value> {
    let row = checked(Command::new("psql").args([
        "-XAtq",
        "-v",
        "ON_ERROR_STOP=1",
        db.dsn.as_str(),
        "-c",
        query,
    ]));
    serde_json::from_slice::<Value>(&row)
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn group_archive_reads_namespace_settings_and_requires_a_complete_subtree() -> anyhow::Result<()> {
    let dir = tempfile::tempdir()?;
    let db = Postgres::start(dir.path());
    let (app, base) = serve(db.forge(), dir.path());
    let account = |name| GitAccount::create(&db, dir.path(), &base, name);
    let owner = account("owner");
    let reader = account("reader");
    let outsider = account("outsider");
    let api = Api::new(&base, &owner);
    let create = |path: &str, parent: Option<i64>| {
        let group = api.post(
            "/api/v4/groups",
            json!({
                "name":path,"path":path,"parent_id":parent,"visibility":"private"
            }),
        );
        group["id"]
            .as_i64()
            .ok_or_else(|| anyhow::anyhow!("group ID"))
    };
    let top = create("archive-root", None)?;
    let sub = create("sub", Some(top))?;
    let control = create("control", None)?;
    let path = |id| format!("/api/v4/groups/{id}");
    let member = Api::new(&base, &reader).get("/api/v4/user");
    api.post(
        &format!("{}/members", path(top)),
        json!({"user_id":member["id"],"access_level":20}),
    );
    let sql = |statement: &str| namespace_sql(&db, statement);
    let snapshot = format!(
        "SELECT json_object_agg(n.id,json_build_array(s.archived,forge_group_archived(n.id)))
         FROM public.namespaces n LEFT JOIN public.namespace_settings s ON s.namespace_id=n.id
         WHERE n.id IN ({top},{sub},{control})"
    );
    let check = |client: Api, archived: bool| -> anyhow::Result<()> {
        assert_eq!(
            sql(&snapshot)?,
            json!({
                (top.to_string()): [archived, archived],
                (sub.to_string()): [false, archived],
                (control.to_string()): [false, false],
            })
        );
        let list = client.get("/api/v4/groups?archived=true");
        let rows = list
            .as_array()
            .ok_or_else(|| anyhow::anyhow!("group list"))?;
        assert_eq!(rows.len(), if archived { 2 } else { 0 });
        for (id, expected) in [(top, archived), (sub, archived), (control, false)] {
            assert_eq!(client.get(&path(id))["archived"], expected);
            assert_eq!(
                rows.iter()
                    .any(|row| row["id"] == id && row["archived"] == true),
                expected
            );
        }
        Ok(())
    };
    check(api, false)?;
    assert_eq!(
        sql(&format!(
            "UPDATE public.namespace_settings SET archived=true,updated_at=clock_timestamp()
             WHERE namespace_id={top} RETURNING to_json(archived)"
        ))?,
        true
    );
    check(api, true)?;
    drop(app);
    let (app, base) = serve(db.forge(), dir.path());
    let api = Api::new(&base, &owner);
    check(api, true)?;
    let unarchive = format!("{}/unarchive", path(top));
    Api::new(&base, &reader).expect("POST", &unarchive, None, 403);
    Api::new(&base, &outsider).expect("POST", &unarchive, None, 404);
    let error = api.expect("POST", &format!("{}/unarchive", path(sub)), None, 422);
    assert!(error.contains("ancestor"));
    check(api, true)?;
    api.expect("POST", &unarchive, None, 200);
    check(api, false)?;
    let retry = api.expect("POST", &unarchive, None, 422);
    assert!(retry.contains("already unarchived"));
    drop(app);
    let (_app, base) = serve(db.forge(), dir.path());
    let api = Api::new(&base, &owner);
    check(api, false)?;
    assert_eq!(
        sql(&format!(
            "DELETE FROM public.namespace_settings WHERE namespace_id={sub} RETURNING to_json(namespace_id)"
        ))?,
        sub
    );
    api.expect("POST", &format!("{}/archive", path(top)), None, 500);
    let remaining = sql(&format!(
        "SELECT json_object_agg(namespace_id,archived) FROM public.namespace_settings
         WHERE namespace_id IN ({top},{sub},{control})"
    ))?;
    assert_eq!(
        remaining,
        json!({ (top.to_string()): false, (control.to_string()): false })
    );
    assert_eq!(api.get(&path(top))["archived"], false);
    Ok(())
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn group_lifecycle_moves_routes_and_permissions_together() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let peer = auth_for(&db, "peer");
    let outsider = auth_for(&db, "outsider");
    let (_app, base) = serve(db.forge(), root.path());
    let call = |path: &str, method: &str, data: Option<Value>, status| {
        api(
            &base,
            &format!("/api/v4{path}"),
            &owner,
            method,
            data,
            status,
        )
    };
    let get = |path: &str| call(path, "GET", None, 200);
    let create = |path: &str, data: Value| call(path, "POST", Some(data), 201);
    let peer_call = |path: &str, method: &str, status| {
        api(
            &base,
            &format!("/api/v4{path}"),
            &peer,
            method,
            None,
            status,
        )
    };
    let status = |path: &str| {
        request(
            &base,
            &format!("/api/v4{path}"),
            &["-H", &format!("@{}", owner.path().display())],
        )
        .0
    };
    let group = |path: &str| create("/groups", json!({"name":path,"path":path}));
    let parent = group("source");
    let child = create(
        "/groups",
        json!({
            "name":"Child","path":"child","parent_id":parent["id"],
            "default_branch":"trunk","setup_for_company":true,"jobs_to_be_done":"ci"
        }),
    );
    assert_eq!(
        namespace_settings(&db, &child)?,
        json!([false, "trunk", true, null, null])
    );
    let dest = group("target");
    let nested = create(
        "/projects",
        json!({"name":"unit","namespace_id":child["id"],"initialize_with_readme":true}),
    );
    let source = format!("/groups/{}", parent["id"]);
    let sub = format!("/groups/{}", child["id"]);
    let project = format!("/projects/{}", nested["id"]);
    let peer_id = peer_call("/user", "GET", 200)["id"].clone();
    peer_call(&source, "DELETE", 404);
    create(
        &format!("{source}/members"),
        json!({"user_id":peer_id,"access_level":40}),
    );
    peer_call(&source, "DELETE", 403);
    peer_call(&format!("{sub}/archive"), "POST", 403);
    peer_call(&format!("{sub}/transfer"), "POST", 403);
    call(&source, "PUT", Some(json!({"path":"target"})), 400);
    call(&sub, "PUT", Some(json!({"visibility":"public"})), 400);
    assert_eq!(
        request(
            &base,
            &format!("/api/v4{source}"),
            &[
                "-X",
                "DELETE",
                "-H",
                &format!("@{}", owner.path().display()),
                "-H",
                "If-Unmodified-Since: Sun, 01 Jan 2006 00:00:00 GMT"
            ]
        )
        .0,
        412
    );
    assert_eq!(get(&source)["path"], "source");
    let stranger = api(&base, "/api/v4/user", &outsider, "GET", None, 200);
    let check_inactive = || {
        call(
            &format!("{source}/members"),
            "POST",
            Some(json!({"user_id":stranger["id"],"access_level":30})),
            403,
        );
        call(&source, "PUT", Some(json!({"visibility":"public"})), 400);
        let project_path = get(&project)["path_with_namespace"].clone();
        let child_path = get(&sub)["full_path"].clone();
        let perms = api(
            &base,
            "/api/graphql",
            &owner,
            "POST",
            Some(json!({
                "query":"query ($fullPath: ID!) { project(fullPath: $fullPath) { userPermissions { createDesign updateDesign moveDesign } } }",
                "variables":{"fullPath":project_path}
            })),
            200,
        );
        assert_eq!(
            perms["data"]["project"]["userPermissions"],
            json!({"createDesign":false,"updateDesign":false,"moveDesign":false})
        );
        let packages = api(
            &base,
            "/api/graphql",
            &owner,
            "POST",
            Some(json!({
                "query":"mutation ($input: UpdateNamespacePackageSettingsInput!) { updateNamespacePackageSettings(input: $input) { errors packageSettings { genericDuplicatesAllowed } } }",
                "variables":{"input":{"namespacePath":child_path,"genericDuplicatesAllowed":false}}
            })),
            200,
        );
        assert!(
            packages["errors"]
                .as_array()
                .is_some_and(|errors| !errors.is_empty())
        );
        assert!(packages["data"]["updateNamespacePackageSettings"].is_null());
    };
    let edited = call(&sub, "PUT", Some(json!({"default_branch":"stable"})), 200);
    assert_eq!(edited["default_branch"], "stable");
    let stored = json!([false, "stable", true, null, null]);
    assert_eq!(namespace_settings(&db, &child)?, stored);
    call(&format!("{sub}/archive"), "POST", None, 200);
    assert_eq!(
        namespace_settings(&db, &child)?,
        json!([true, "stable", true, null, null])
    );
    call(&format!("{sub}/unarchive"), "POST", None, 200);
    assert_eq!(namespace_settings(&db, &child)?, stored);
    call(&format!("{source}/archive"), "POST", None, 200);
    check_inactive();
    assert_eq!(namespace_settings(&db, &child)?, stored);
    assert_eq!(get(&sub)["archived"], true);
    assert_eq!(get(&project)["archived"], true);
    call(&format!("{sub}/unarchive"), "POST", None, 422);
    call(&format!("{source}/unarchive"), "POST", None, 200);
    call(&source, "DELETE", Some(Value::Null), 202);
    let marked = get(&source);
    check_inactive();
    assert_eq!(
        marked["path"],
        format!("source-deletion_scheduled-{}", parent["id"])
    );
    assert!(marked["marked_for_deletion_on"].is_string());
    assert_eq!(marked["archived"], false);
    assert_eq!(get(&sub)["pending_deletion"], true);
    assert!(get(&sub)["marked_for_deletion_on"].is_null());
    assert_eq!(
        get(&project)["path_with_namespace"],
        format!("{}/child/unit", marked["path"].as_str().unwrap())
    );
    assert_eq!(status("/groups/source"), 404);
    assert_eq!(status("/projects/source%2Fchild%2Funit"), 301);
    let inactive = get("/groups?active=false");
    assert_eq!(inactive.as_array().unwrap().len(), 2);
    call(&source, "DELETE", None, 400);
    call(&format!("{source}/archive"), "POST", None, 422);
    call(&format!("{sub}/restore"), "POST", None, 400);
    call(
        &format!("{project}/issues"),
        "POST",
        Some(json!({"title":"blocked"})),
        403,
    );
    peer_call(&format!("{source}/restore"), "POST", 403);
    let capture = group("source");
    let restored = call(&format!("{source}/restore"), "POST", None, 201);
    assert!(restored["path"].as_str().unwrap().starts_with("source-"));
    assert_eq!(get("/groups/source")["id"], capture["id"]);
    assert_eq!(status("/projects/source%2Fchild%2Funit"), 404);
    let changed = call(
        &source,
        "PUT",
        Some(json!({"path":"renamed","name":"Renamed","description":"Text"})),
        200,
    );
    assert_eq!(changed["description"], "Text");
    assert_eq!(get(&project)["path_with_namespace"], "renamed/child/unit");
    call(
        &format!("{source}/transfer"),
        "POST",
        Some(json!({"group_id":child["id"]})),
        400,
    );
    let locations = get(&format!("{sub}/transfer_locations?search=target"));
    assert_eq!(locations[0]["id"], dest["id"]);
    peer_call(&project, "GET", 200);
    create(&format!("{sub}/transfer"), json!({"group_id":dest["id"]}));
    wait_for(15, "the subgroup transfer", || {
        (get(&sub)["parent_id"] == dest["id"]).then_some(())
    });
    assert_eq!(get(&project)["path_with_namespace"], "target/child/unit");
    peer_call(&project, "GET", 404);
    peer_call("/projects/renamed%2Fchild%2Funit", "GET", 404);
    call(&sub, "DELETE", None, 202);
    assert_eq!(namespace_settings(&db, &child)?, stored);
    let path = get(&sub)["full_path"].as_str().unwrap().replace('/', "%2F");
    call(
        &format!("{sub}?permanently_remove=true&full_path=target%2Fchild"),
        "DELETE",
        None,
        400,
    );
    call(
        &format!("{sub}?permanently_remove=true&full_path={path}"),
        "DELETE",
        None,
        202,
    );
    wait_for(15, "permanent subgroup deletion", || {
        (status(&sub) == 404).then_some(())
    });
    assert_eq!(namespace_settings(&db, &child)?, Value::Null);
    assert_eq!(status(&project), 404);
    assert_eq!(status("/projects/renamed%2Fchild%2Funit"), 404);
    assert_eq!(get("/groups/source")["id"], capture["id"]);
    Ok(())
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn web_group_creation_persists_company_and_purpose() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "owner");
    let api = Api::new(&base, &owner);
    let submit = |path: &str, purpose: &str, company: bool| {
        let body = url::form_urlencoded::Serializer::new(String::new())
            .extend_pairs([
                ("group[name]", path),
                ("group[path]", path),
                ("group[visibility_level]", "0"),
                (
                    "group[setup_for_company]",
                    if company { "true" } else { "false" },
                ),
                ("group[jobs_to_be_done]", purpose),
            ])
            .finish();
        request(&base, "/groups", &["-H", &owner.basic, "--data", &body]).0
    };
    let purposes = [
        ("basics", Some(0)),
        ("move_repository", Some(1)),
        ("code_storage", Some(2)),
        ("exploring", Some(3)),
        ("ci", Some(4)),
        ("other", Some(5)),
        ("", None),
    ];
    for (index, (purpose, code)) in purposes.into_iter().enumerate() {
        let path = format!("purpose-{index}");
        let company = code.is_some();
        assert_eq!(submit(&path, purpose, company), 303);
        let row = api.get(&format!("/api/v4/groups/{path}"));
        assert_eq!(
            namespace_settings(&db, &row)?,
            json!([false, null, true, company, code])
        );
    }
    assert_eq!(submit("invalid-purpose", "unknown", true), 400);
    api.expect("GET", "/api/v4/groups/invalid-purpose", None, 404);
    Ok(())
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn expiry_rechecks_marking_owner_after_restart() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let peer = auth_for(&db, "peer");
    let (app, base) = serve(db.forge(), root.path());
    let create = |path: &str, data: Value| api(&base, path, &owner, "POST", Some(data), 201);
    let member = api(&base, "/api/v4/user", &peer, "GET", None, 200);
    let groups = "/api/v4/groups";
    let kept = create(groups, json!({"name":"Kept","path":"kept"}));
    let removed = create(groups, json!({"name":"Expired","path":"expired"}));
    let later = create(groups, json!({"name":"Later","path":"later"}));
    let later_path = format!("{groups}/{}", later["id"]);
    let kept_path = format!("{groups}/{}", kept["id"]);
    let removed_path = format!("{groups}/{}", removed["id"]);
    let user_path = format!("{kept_path}/members");
    create(
        &user_path,
        json!({"user_id":member["id"],"access_level":50}),
    );
    let child = create(
        groups,
        json!({"name":"Child","path":"child","parent_id":removed["id"]}),
    );
    let project = create(
        "/api/v4/projects",
        json!({"name":"repo","namespace_id":child["id"]}),
    );
    api(&base, &kept_path, &peer, "DELETE", None, 202);
    api(
        &base,
        &format!("{user_path}/{}", member["id"]),
        &owner,
        "DELETE",
        None,
        204,
    );
    api(&base, &removed_path, &owner, "DELETE", None, 202);
    api(&base, &later_path, &owner, "DELETE", None, 202);
    drop(app);
    checked(Command::new("psql").args(["-Xq","-v","ON_ERROR_STOP=1",db.dsn.as_str(),"-c",
        "UPDATE namespaces SET deletion_marked_at=
            (((now() AT TIME ZONE 'UTC')::date - 1)::timestamp AT TIME ZONE 'UTC')
             + CASE WHEN deletion_original_path='later' THEN interval '12 hours' ELSE interval '0' END
          WHERE deletion_marked_at IS NOT NULL;
         UPDATE instance_settings SET deletion_adjourned_period=1;
         INSERT INTO public.forge_projects(id,name,owner,ready) SELECT gen_random_uuid(),'reserved',full_path,false
         FROM namespaces WHERE deletion_original_path='expired'"]));
    let (_app, base) = serve(db.forge(), root.path());
    let status = |path: &str| {
        request(
            &base,
            path,
            &["-H", &format!("@{}", owner.path().display())],
        )
        .0
    };
    wait_for(15, "automatic restore", || {
        (status("/api/v4/groups/kept") == 200).then_some(())
    });
    wait_for(15, "the expiry worker", || {
        (status(&removed_path) == 404).then_some(())
    });
    let restored = api(&base, &kept_path, &owner, "GET", None, 200);
    assert_eq!(restored["path"], "kept");
    assert!(restored["marked_for_deletion_on"].is_null());
    let pending = api(&base, &later_path, &owner, "GET", None, 200);
    assert!(pending["marked_for_deletion_on"].is_string());
    api(
        &base,
        &format!("{later_path}/restore"),
        &owner,
        "POST",
        None,
        201,
    );
    assert_eq!(status(&format!("{groups}/{}", child["id"])), 404);
    assert_eq!(status(&format!("/api/v4/projects/{}", project["id"])), 404);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_runner_settings_persist_and_follow_group_policy() {
    const FIELD: &str = "shared_runners_enabled";
    const GROUP: &str = "shared_runners_setting";
    const PROJECTS: &str = "/api/v4/projects";
    let root = tempfile::tempdir().expect("project runner directory");
    let db = Postgres::start(root.path());
    let (app, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "owner");
    let developer = GitAccount::create(&db, root.path(), &base, "peer");
    let api = Api::new(&base, &owner);
    let group = api.post(
        "/api/v4/groups",
        json!({"name":"Runner", "path":"runner-demo","visibility":"private"}),
    );
    let top = format!("/api/v4/groups/{}", group["id"]);
    let child = api.post(
        "/api/v4/groups",
        json!({"name":"Child","path":"child","parent_id":group["id"]}),
    );
    let project = api.post(
        PROJECTS,
        json!({
            "name":"sample", "path":"sample","namespace_id":group["id"],"description":"QA fixture",
            "visibility":"private","default_branch":"main", "initialize_with_readme":false,
            "auto_devops_enabled":false,"builds_access_level":"disabled"
        }),
    );
    assert_eq!(project[FIELD], true);
    assert_eq!(project["jobs_enabled"], false);
    let path = format!("{PROJECTS}/{}", project["id"]);
    let by_name = format!("{PROJECTS}/runner-demo%2Fsample");
    let detail = api.get(&by_name);
    assert_eq!(detail["id"], project["id"]);
    assert_eq!(detail[FIELD], true);
    let nested = api.post(
        PROJECTS,
        json!({"name":"nested","namespace_id":child["id"],(FIELD):false}),
    );
    assert_eq!(nested[FIELD], false);
    let sub = format!("{PROJECTS}/{}", nested["id"]);
    drop(app);
    let (_app, base) = serve(db.forge(), root.path());
    let api = Api::new(&base, &owner);
    assert_eq!(api.get(&by_name)[FIELD], true);
    assert_eq!(api.get(&sub)[FIELD], false);

    let peer = Api::new(&base, &developer);
    api.post(
        &format!("{top}/members"),
        json!({"user_id":peer.get("/api/v4/user")["id"],"access_level":30}),
    );
    peer.expect("PUT", &path, Some(json!({(FIELD):false})), 403);
    assert_eq!(api.get(&path)[FIELD], true);
    assert_eq!(api.put(&sub, json!({(FIELD):true}))[FIELD], true);
    assert_eq!(api.get(&sub)[FIELD], true);
    let soft = json!({(GROUP):"disabled_and_overridable"});
    let saved = api.get(&path)["updated_at"].clone();
    assert!(saved.is_string());
    api.put(&top, soft.clone());
    assert_eq!(api.get(&path)["updated_at"], saved);
    assert_eq!(api.get(&path)[FIELD], false);
    assert_eq!(api.get(&sub)[FIELD], false);
    let late = api.post(PROJECTS, json!({"name":"late","namespace_id":group["id"]}));
    assert_eq!(late[FIELD], false);
    let explicit = api.post(
        PROJECTS,
        json!({"name":"explicit","namespace_id":group["id"],(FIELD):true}),
    );
    assert_eq!(explicit[FIELD], true);
    let explicit_path = format!("{PROJECTS}/{}", explicit["id"]);
    api.put(&top, soft);
    assert_eq!(api.get(&explicit_path)[FIELD], true);
    api.put(&top, json!({(GROUP):"disabled_and_unoverridable"}));
    assert_eq!(api.get(&explicit_path)[FIELD], false);
    let denied = json!({"name":"denied","namespace_id":group["id"],(FIELD):true});
    for error in [
        api.expect("POST", PROJECTS, Some(denied), 400),
        api.expect(
            "PUT",
            &path,
            Some(json!({(FIELD):true,"description":"changed"})),
            400,
        ),
    ] {
        let body: Value = serde_json::from_str(&error).expect("project validation error");
        assert_eq!(
            body["message"][FIELD],
            json!(["cannot be enabled because parent group does not allow it"])
        );
    }
    let unchanged = api.get(&path);
    assert_eq!(unchanged[FIELD], false);
    assert_eq!(unchanged["description"], "QA fixture");
    assert_eq!(
        api.post(
            PROJECTS,
            json!({"name":"denied","namespace_id":group["id"]})
        )[FIELD],
        false
    );
    api.put(&top, json!({(GROUP):"enabled"}));
    assert_eq!(api.get(&sub)[FIELD], true);
    for _ in 0..2 {
        assert_eq!(api.put(&path, json!({(FIELD):false}))[FIELD], false);
    }
    assert_eq!(
        api.put(&path, json!({"description":"updated"}))[FIELD],
        false
    );
    api.put(&top, json!({(GROUP):"enabled"}));
    assert_eq!(api.get(&path)[FIELD], true);

    let source = api.post(
        PROJECTS,
        json!({
            "name":"origin","visibility":"public","initialize_with_readme":true,(FIELD):false
        }),
    );
    let origin = format!("{PROJECTS}/{}", source["id"]);
    let (status, body) = request(&base, &origin, &[]);
    assert_eq!(status, 200);
    let public: Value = serde_json::from_str(&body).expect("anonymous project details");
    assert!(public.get(FIELD).is_none());
    let fork = peer.post(
        &format!("{origin}/fork"),
        json!({"name":"copy","path":"copy"}),
    );
    assert_eq!(fork[FIELD], false);
    assert_eq!(
        peer.get(&format!("{PROJECTS}/{}", fork["id"]))[FIELD],
        false
    );

    let personal = api.post(PROJECTS, json!({"name":"moved", "visibility":"private"}));
    let moved = format!("{PROJECTS}/{}", personal["id"]);
    assert_eq!(personal[FIELD], true);
    api.put(&top, json!({(GROUP):"disabled_and_unoverridable"}));
    api.put(
        &format!("{moved}/transfer"),
        json!({"namespace":"runner-demo"}),
    );
    assert_eq!(api.get(&moved)[FIELD], false);
}
