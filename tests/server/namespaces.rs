use super::{
    Postgres,
    deploy_keys::{api, auth_for},
    request_with_headers, serve,
};
use serde_json::{Value, json};
use tempfile::NamedTempFile;

fn group(base: &str, owner: &NamedTempFile, path: &str, parent: Option<i64>) -> i64 {
    let mut body = json!({"name":path,"path":path,"visibility":"private"});
    if let Some(id) = parent {
        body["parent_id"] = json!(id);
    }
    api(base, "/api/v4/groups", owner, "POST", Some(body), 201)["id"]
        .as_i64()
        .unwrap()
}

fn fixture(check: impl FnOnce(&str, &NamedTempFile, i64, i64)) {
    let dir = tempfile::tempdir().unwrap();
    let pg = Postgres::start(dir.path());
    let owner = auth_for(&pg, "owner");
    let (_app, base) = serve(pg.forge(), dir.path());
    let parent = group(&base, &owner, "scopedqa123", None);
    let child = group(&base, &owner, "crab-child", Some(parent));
    check(&base, &owner, parent, child);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn group_without_an_avatar_returns_an_explicit_null_url() {
    let dir = tempfile::tempdir().unwrap();
    let pg = Postgres::start(dir.path());
    let owner = auth_for(&pg, "owner");
    let outsider = auth_for(&pg, "outsider");
    let (_app, base) = serve(pg.forge(), dir.path());
    let created = api(
        &base,
        "/api/v4/groups",
        &owner,
        "POST",
        Some(json!({"name":"No avatar","path":"no-avatar","visibility":"private"})),
        201,
    );
    let id = created["id"].as_i64().unwrap();
    assert_eq!(created.get("avatar_url"), Some(&Value::Null));
    let path = format!("/api/v4/groups/{id}");
    api(&base, &path, &outsider, "GET", None, 404);
    for route in [
        path,
        "/api/v4/groups/no-avatar".to_owned(),
        format!("/api/v4/namespaces/{id}"),
    ] {
        let detail = api(&base, &route, &owner, "GET", None, 200);
        assert_eq!(detail["id"], id);
        assert_eq!(detail.get("avatar_url"), Some(&Value::Null));
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn created_group_includes_the_same_share_list_as_the_detail_response() {
    let dir = tempfile::tempdir().unwrap();
    let pg = Postgres::start(dir.path());
    let owner = auth_for(&pg, "owner");
    let (_app, base) = serve(pg.forge(), dir.path());
    let created = api(
        &base,
        "/api/v4/groups",
        &owner,
        "POST",
        Some(json!({"name":"Share check","path":"share-check","visibility":"private"})),
        201,
    );
    let id = created["id"].as_i64().unwrap();
    assert_eq!(created.get("shared_with_groups"), Some(&json!([])));
    for selector in [id.to_string(), "share-check".to_string()] {
        let path = format!("/api/v4/groups/{selector}");
        let detail = api(&base, &path, &owner, "GET", None, 200);
        assert_eq!(detail["id"], id);
        assert_eq!(
            detail.get("shared_with_groups"),
            created.get("shared_with_groups")
        );
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn private_group_fields_keep_branch_separate_from_membership() -> std::io::Result<()> {
    let dir = tempfile::tempdir()?;
    let pg = Postgres::start(dir.path());
    let owner = auth_for(&pg, "owner");
    let reader = auth_for(&pg, "reader");
    let (_app, base) = serve(pg.forge(), dir.path());
    let get = |path: &str| api(&base, path, &owner, "GET", None, 200);
    let user = get("/api/v4/user");
    for (name, branch) in [("swap-lab", Value::Null), ("configured", json!("trunk"))] {
        let mut input = json!({"name":name,"path":name,"visibility":"private"});
        if !branch.is_null() {
            input["default_branch"] = branch.clone();
        }
        let created = api(&base, "/api/v4/groups", &owner, "POST", Some(input), 201);
        assert!(created["id"].as_i64().is_some_and(|id| id > 0));
        let path = format!("/api/v4/groups/{name}");
        let check = |group: &Value, expected: &Value| {
            assert_eq!(group["id"], created["id"]);
            assert_eq!(group["full_path"], name);
            assert_eq!(group["visibility"], "private");
            assert_eq!(group.get("default_branch"), Some(expected));
            assert!(group.get("access_level").is_none());
        };
        for group in [&created, &get(&path)] {
            check(group, &branch);
            for key in ["kind", "pending_deletion", "permanent_deletion_date"] {
                assert!(group.get(key).is_none(), "unexpected group field {key}");
            }
        }
        let namespace = get(&format!("/api/v4/namespaces/{}", created["id"]));
        let inherited = "require_two_factor_authentication_from_ancestor";
        assert!(namespace.get(inherited).is_none());
        assert_eq!(namespace["kind"], "group");
        assert_eq!(namespace["pending_deletion"], false);
        assert_eq!(namespace.get("permanent_deletion_date"), Some(&Value::Null));
        let members = get(&format!("{path}/members"));
        assert_eq!(members[0]["id"], user["id"]);
        assert_eq!(members[0]["access_level"], 50);
        api(&base, &path, &reader, "GET", None, 404);
        let put = |actor: &NamedTempFile, body, status, expected: &Value| {
            let updated = api(&base, &path, actor, "PUT", Some(body), status);
            if status == 200 {
                check(&updated, expected);
            }
            let detail = get(&path);
            check(&detail, expected);
            detail
        };
        if !branch.is_null() {
            let detail = put(&owner, json!({"description":"edited"}), 200, &branch);
            assert_eq!(detail["description"], "edited");
            let listed = &get("/api/v4/groups?search=configured")[0];
            check(listed, &branch);
            assert!(listed.get("kind").is_none());
            assert!(listed.get(inherited).is_none());
            put(&reader, json!({"default_branch":"other"}), 404, &branch);
            let limit = json!("я".repeat(255));
            put(&owner, json!({"default_branch":limit}), 200, &limit);
            put(
                &owner,
                json!({"default_branch":"ю".repeat(256)}),
                400,
                &limit,
            );
            put(&owner, json!({"default_branch":null}), 200, &Value::Null);
        }
        put(&owner, json!({"default_branch":"new"}), 200, &json!("new"));
        put(&owner, json!({"default_branch":""}), 200, &Value::Null);
    }
    Ok(())
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn group_archive_settings_distinguish_own_and_inherited_flags() -> std::io::Result<()> {
    let dir = tempfile::tempdir()?;
    let pg = Postgres::start(dir.path());
    let owner = auth_for(&pg, "owner");
    let (_app, base) = serve(pg.forge(), dir.path());
    let parent = group(&base, &owner, "team", None);
    group(&base, &owner, "labs", Some(parent));
    let get = |path: &str| api(&base, path, &owner, "GET", None, 200);
    for archived in [true, false] {
        let sql = format!(
            "UPDATE namespace_settings SET archived={archived} WHERE namespace_id={parent}"
        );
        let mut psql = std::process::Command::new("psql");
        psql.args(["-Xq", "-v", "ON_ERROR_STOP=1", pg.dsn.as_str()]);
        super::checked(psql.args(["-c", &sql]));
        for (route, path, own) in [
            ("/dashboard/groups.json", "team", archived),
            ("/groups/team/-/children.json", "team/labs", false),
        ] {
            let rows = get(&format!("{route}?active={}", !archived));
            assert_eq!(rows[0]["full_path"], path);
            assert_eq!(rows[0]["archived"], archived);
            assert_eq!(rows[0]["is_self_archived"], own);
            assert_eq!(get(&format!("{route}?active={archived}")), json!([]));
            let query = json!({
                "query":"query($path: ID!) { group(fullPath: $path) { archived isSelfArchived } }",
                "variables":{"path":path}
            });
            let reply = api(&base, "/api/graphql", &owner, "POST", Some(query), 200);
            assert!(reply.get("errors").is_none());
            assert_eq!(
                reply["data"]["group"],
                json!({"archived":archived,"isSelfArchived":own})
            );
        }
    }
    Ok(())
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn group_default_branch_tracks_namespace_settings_across_restart() -> anyhow::Result<()> {
    let dir = tempfile::tempdir()?;
    let pg = Postgres::start(dir.path());
    let owner = auth_for(&pg, "owner");
    let reporter = auth_for(&pg, "reporter");
    let (app, base) = serve(pg.forge(), dir.path());
    let subject = group(&base, &owner, "branch-subject", None);
    let control = group(&base, &owner, "branch-control", None);
    let path = format!("/api/v4/groups/{subject}");
    let user = api(&base, "/api/v4/user", &reporter, "GET", None, 200);
    api(
        &base,
        &format!("{path}/members"),
        &owner,
        "POST",
        Some(json!({"user_id":user["id"],"access_level":20})),
        201,
    );
    let sql = |statement: &str| {
        super::checked(std::process::Command::new("psql").args([
            "-XAtqw",
            "-v",
            "ON_ERROR_STOP=1",
            "-d",
            pg.dsn.as_str(),
            "-c",
            statement,
        ]))
    };
    let check = |base: &str, expected: Value| -> anyhow::Result<()> {
        let get = |route: &str| api(base, route, &owner, "GET", None, 200);
        let listed = get("/api/v4/groups?search=branch-");
        let rows = listed
            .as_array()
            .ok_or_else(|| anyhow::anyhow!("group list"))?;
        assert_eq!(rows.len(), 2);
        let stored: Value = serde_json::from_slice(&sql(&format!(
            "SELECT json_object_agg(namespace_id,default_branch_name)
             FROM public.namespace_settings WHERE namespace_id IN ({subject},{control})"
        )))?;
        for (id, value) in [(subject, expected), (control, json!("stable"))] {
            let detail = get(&format!("/api/v4/groups/{id}"));
            assert_eq!(detail["id"], id);
            assert_eq!(detail.get("default_branch"), Some(&value));
            let item = rows.iter().find(|row| row["id"] == id);
            assert_eq!(item.and_then(|row| row.get("default_branch")), Some(&value));
            assert_eq!(stored.get(id.to_string()), Some(&value));
        }
        Ok(())
    };
    for (id, branch) in [(subject, "native"), (control, "stable")] {
        api(
            &base,
            &format!("/api/v4/groups/{id}"),
            &owner,
            "PUT",
            Some(json!({"default_branch":branch})),
            200,
        );
    }
    check(&base, json!("native"))?;
    sql(&format!(
        "UPDATE public.namespace_settings SET default_branch_name='external', updated_at=clock_timestamp()
         WHERE namespace_id={subject}"
    ));
    check(&base, json!("external"))?;
    drop(app);
    let (_app, base) = serve(pg.forge(), dir.path());
    check(&base, json!("external"))?;
    let denied = json!({"default_branch":"denied"});
    api(&base, &path, &reporter, "PUT", Some(denied), 403);
    check(&base, json!("external"))?;
    let put = |body: Value, expected: Value| {
        let updated = api(&base, &path, &owner, "PUT", Some(body), 200);
        assert_eq!(updated.get("default_branch"), Some(&expected));
        check(&base, expected)
    };
    put(json!({"description":"edited"}), json!("external"))?;
    let native = json!({"default_branch":"native"});
    put(native.clone(), json!("native"))?;
    let timestamp = || {
        sql(&format!(
            "SELECT updated_at FROM public.namespace_settings WHERE namespace_id={subject}"
        ))
    };
    let before = timestamp();
    put(native.clone(), json!("native"))?;
    assert_eq!(timestamp(), before);
    put(json!({"default_branch":null}), Value::Null)?;
    put(native, json!("native"))?;

    sql(&format!(
        "DELETE FROM public.namespace_settings WHERE namespace_id={subject}"
    ));
    let invalid = json!({"description":"must roll back","default_branch":"native"});
    api(&base, &path, &owner, "PUT", Some(invalid), 500);
    let unchanged = sql(&format!(
        "SELECT n.description,s.namespace_id IS NULL FROM public.namespaces n
         LEFT JOIN public.namespace_settings s ON s.namespace_id=n.id WHERE n.id={subject}"
    ));
    assert_eq!(unchanged, b"edited|t\n");
    let other = api(
        &base,
        &format!("/api/v4/groups/{control}"),
        &owner,
        "GET",
        None,
        200,
    );
    assert_eq!(other["default_branch"], "stable");
    Ok(())
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn group_description_tracks_namespace_details_by_id() -> anyhow::Result<()> {
    let dir = tempfile::tempdir()?;
    let pg = Postgres::start(dir.path());
    let owner = auth_for(&pg, "owner");
    let outsider = auth_for(&pg, "outsider");
    let (app, base) = serve(pg.forge(), dir.path());
    let control = group(&base, &owner, "control", None);
    let subject = group(&base, &owner, "subject", Some(control));
    let path = |id| format!("/api/v4/groups/{id}");
    let sql = |statement: &str| {
        let mut psql = std::process::Command::new("psql");
        psql.args(["-XAtqw", "-v", "ON_ERROR_STOP=1", "-d", pg.dsn.as_str()]);
        super::checked(psql.args(["-c", statement]))
    };
    let check = |base: &str, description: Value| -> anyhow::Result<()> {
        let stored: Value = serde_json::from_slice(&sql(&format!(
            "SELECT json_object_agg(namespace_id, description) FROM public.namespace_details
             WHERE namespace_id IN ({subject},{control})"
        )))?;
        for (id, expected) in [(subject, description), (control, json!("unchanged"))] {
            let group = api(base, &path(id), &owner, "GET", None, 200);
            assert_eq!(group["id"], id);
            assert_eq!(group.get("description"), Some(&expected));
            assert_eq!(stored.get(id.to_string()), Some(&expected));
        }
        Ok(())
    };
    let put = |base: &str, id, description: &str| {
        let body = json!({"description":description});
        let group = api(base, &path(id), &owner, "PUT", Some(body), 200);
        assert_eq!(group["id"], id);
        assert_eq!(group["description"], description);
    };
    put(&base, control, "unchanged");
    put(&base, subject, "native");
    check(&base, json!("native"))?;
    let ce_time = "2024-01-02 03:04:05+00";
    let external = || {
        let updated = sql(&format!(
            "UPDATE public.namespace_details SET description='external', updated_at='{ce_time}',
                description_html='<p>external</p>', cached_markdown_version=7,
                state_metadata=jsonb_build_object('source','ce'),
                creator_id=(SELECT api_id FROM accounts WHERE username='owner')
             WHERE namespace_id={subject} RETURNING namespace_id"
        ));
        assert_eq!(updated, format!("{subject}\n").as_bytes());
    };
    let metadata = || -> serde_json::Result<Value> {
        serde_json::from_slice(&sql(&format!(
            "SELECT json_build_array(description_html,cached_markdown_version,state_metadata,
                creator_id=(SELECT api_id FROM accounts WHERE username='owner'),
                CASE WHEN updated_at='{ce_time}' THEN 'same'
                     WHEN updated_at>'{ce_time}' THEN 'later' END)
             FROM public.namespace_details WHERE namespace_id={subject}"
        )))
    };
    let cached = json!(["<p>external</p>",7,{"source":"ce"},true,"same"]);
    let cleared = json!([null,null,{"source":"ce"},true,"later"]);
    external();
    check(&base, json!("external"))?;
    assert_eq!(metadata()?, cached);
    drop(app);
    let (_app, base) = serve(pg.forge(), dir.path());
    let denied = json!({"description":"denied"});
    api(&base, &path(subject), &outsider, "PUT", Some(denied), 404);
    check(&base, json!("external"))?;
    let edit = json!({"default_branch":"main"});
    let group = api(&base, &path(subject), &owner, "PUT", Some(edit), 200);
    assert_eq!(group["description"], "external");
    check(&base, json!("external"))?;
    assert_eq!(metadata()?, cached);
    for _ in 0..2 {
        put(&base, subject, "native");
        check(&base, json!("native"))?;
        assert_eq!(metadata()?, cleared);
    }
    external();
    assert_eq!(metadata()?, cached);
    put(&base, subject, "external");
    check(&base, json!("external"))?;
    assert_eq!(metadata()?, cached);
    for (value, expected) in [("NULL", Value::Null), ("''", json!(""))] {
        sql(&format!(
            "UPDATE public.namespace_details SET description={value} WHERE namespace_id={subject}"
        ));
        check(&base, expected)?;
    }
    put(&base, subject, "native");
    check(&base, json!("native"))?;
    sql(&format!(
        "DELETE FROM public.namespace_details WHERE namespace_id={subject}"
    ));
    let state = || {
        sql(&format!(
            "SELECT n.name,n.description,d.namespace_id IS NULL FROM public.namespaces n
             LEFT JOIN public.namespace_details d ON d.namespace_id=n.id WHERE n.id={subject}"
        ))
    };
    assert_eq!(state(), b"subject|native|t\n");
    for description in ["native", "changed"] {
        let invalid = json!({"name":"must roll back","description":description});
        api(&base, &path(subject), &owner, "PUT", Some(invalid), 500);
        assert_eq!(state(), b"subject|native|t\n");
    }
    Ok(())
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn group_detail_distinguishes_own_and_inherited_two_factor_requirements() {
    fixture(|base, owner, parent, child| {
        let get = |path: &str| api(base, path, owner, "GET", None, 200);
        let own = "require_two_factor_authentication";
        let inherited = "require_two_factor_authentication_from_ancestor";
        let set = |path: &str, required: bool| {
            let body = json!({(own):required});
            let updated = api(base, path, owner, "PUT", Some(body), 200);
            assert_eq!(updated[own], required);
        };
        let root = format!("/api/v4/groups/{parent}");
        set(&root, true);
        assert_eq!(get(&root)[inherited], false);
        let body = json!({"name":"Leaf","path":"leaf","parent_id":child,"visibility":"private"});
        let created = api(base, "/api/v4/groups", owner, "POST", Some(body), 201);
        let leaf = format!("/api/v4/groups/{}", created["id"]);
        for group in [created, get(&leaf)] {
            assert_eq!(group[own], false);
            assert_eq!(group[inherited], true);
        }
        set(&root, false);
        assert_eq!(get(&leaf)[inherited], false);
        set(&leaf, true);
        assert_eq!(get(&leaf)[inherited], false);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn private_group_detail_tracks_projects_and_honors_with_projects() {
    let dir = tempfile::tempdir().unwrap();
    let pg = Postgres::start(dir.path());
    let owner = auth_for(&pg, "owner");
    let outsider = auth_for(&pg, "outsider");
    let (_app, base) = serve(pg.forge(), dir.path());
    let gid = group(&base, &owner, "team-one", None);
    let path = format!("/api/v4/groups/{gid}");
    let get = |suffix: &str| api(&base, &format!("{path}{suffix}"), &owner, "GET", None, 200);
    let before = get("");
    assert_eq!(before["id"], gid);
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({
            "name":"single","path":"single","namespace_id":gid,"visibility":"private",
            "initialize_with_readme":false,"default_branch":"main",
            "auto_devops_enabled":false,"builds_access_level":"disabled"
        })),
        201,
    );
    let pid = project["id"].as_i64().unwrap();
    assert_eq!(project["path_with_namespace"], "team-one/single");
    let default = get("");
    let enabled = get("?with_projects=true");
    let disabled = get("?with_projects=false");
    assert_eq!(disabled["id"], gid);
    assert!(disabled.get("projects").is_none());
    assert!(disabled.get("shared_projects").is_none());
    for flag in ["1", "yes", "TRUE", ""] {
        let detail = get(&format!("?with_projects={flag}"));
        assert_eq!(detail["projects"], default["projects"], "{flag:?}");
        assert_eq!(detail["shared_projects"], json!([]));
    }
    for flag in ["0", "off", "FALSE"] {
        let detail = get(&format!("?with_projects={flag}"));
        assert!(detail.get("projects").is_none());
        assert!(detail.get("shared_projects").is_none());
    }
    for flag in ["invalid", "fAlSe"] {
        let (status, body) = super::request(
            &base,
            &format!("{path}?with_projects={flag}"),
            &["-H", &format!("@{}", owner.path().display())],
        );
        assert_eq!(status, 400);
        assert_eq!(
            serde_json::from_str::<Value>(&body).unwrap(),
            json!({"error":"with_projects is invalid"})
        );
    }
    api(&base, &path, &outsider, "GET", None, 404);
    for detail in [&default, &enabled] {
        assert_eq!(detail["id"], gid);
        let rows = detail["projects"]
            .as_array()
            .expect("group detail after project creation must include projects");
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0]["id"], pid);
        assert_eq!(rows[0]["namespace"]["id"], gid);
        assert_eq!(rows[0]["path_with_namespace"], "team-one/single");
        assert_eq!(rows[0]["visibility"], "private");
        assert_eq!(detail.get("shared_projects"), Some(&json!([])));
    }
    assert_eq!(before.get("projects"), Some(&json!([])));
    assert_eq!(before.get("shared_projects"), Some(&json!([])));
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_namespaces_stay_out_of_namespace_and_subgroup_results() -> anyhow::Result<()> {
    let dir = tempfile::tempdir()?;
    let pg = Postgres::start(dir.path());
    let owner = auth_for(&pg, "owner");
    let outsider = auth_for(&pg, "outsider");
    let (_app, base) = serve(pg.forge(), dir.path());
    let parent = group(&base, &owner, "team", None);
    let child = group(&base, &owner, "labs", Some(parent));
    let personal = api(&base, "/api/v4/namespaces/owner", &owner, "GET", None, 200);
    let personal: i64 = serde_json::from_value(personal["id"].clone())?;

    for namespace in [personal, child] {
        let input = json!({"name":"example","namespace_id":namespace,"visibility":"private"});
        let project = api(&base, "/api/v4/projects", &owner, "POST", Some(input), 201);
        assert_eq!(project["namespace"]["id"], namespace);
        let id: i64 = serde_json::from_value(project["id"].clone())?;
        let sql = format!(
            "SELECT p.project_namespace_id FROM public.projects p
             JOIN public.namespaces n ON n.id=p.project_namespace_id
             WHERE p.id={id} AND n.parent_id={namespace}"
        );
        let mut psql = std::process::Command::new("psql");
        psql.args(["-XAtqw", "-v", "ON_ERROR_STOP=1", "-d", pg.dsn.as_str()]);
        let hidden: i64 = serde_json::from_slice(&super::checked(psql.args(["-c", &sql])))?;
        assert_ne!(hidden, namespace);
        for resource in ["namespaces", "groups"] {
            let path = format!("/api/v4/{resource}/{hidden}");
            api(&base, &path, &owner, "GET", None, 404);
        }
        let path = format!("/api/v4/projects/{id}");
        api(&base, &path, &outsider, "GET", None, 404);
    }

    let list = |path: &str, expected: &[i64]| -> anyhow::Result<()> {
        let (status, headers, body) = request_with_headers(
            &base,
            path,
            &["-H", &format!("@{}", owner.path().display())],
            &dir.path().join("headers"),
        );
        assert_eq!(status, 200, "{path}");
        let rows: Vec<Value> = serde_json::from_str(&body)?;
        assert_eq!(rows.len(), expected.len(), "{path}");
        for &id in expected {
            assert!(
                rows.iter().any(|row| row["id"] == id),
                "{path} missing {id}"
            );
        }
        let total = expected.len().to_string();
        assert_eq!(
            super::header_value(&headers, "X-Total"),
            Some(total.as_str()),
            "{path}"
        );
        Ok(())
    };
    list("/api/v4/namespaces", &[personal, parent, child])?;
    list("/api/v4/groups", &[parent, child])?;
    list(&format!("/api/v4/groups/{parent}/subgroups"), &[child])?;
    list(&format!("/api/v4/groups/{child}/subgroups"), &[])?;
    list(
        &format!("/api/v4/groups/{parent}/descendant_groups"),
        &[child],
    )?;
    Ok(())
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn ancestor_search_is_opt_in_for_both_results_and_totals() {
    fixture(|base, owner, parent, child| {
        let search = |query: &str, flags: &str, expected: &[i64]| {
            let path = format!("/api/v4/namespaces?search={query}{flags}");
            let header = NamedTempFile::new().unwrap();
            let (status, headers, body) = request_with_headers(
                base,
                &path,
                &["-H", &format!("@{}", owner.path().display())],
                header.path(),
            );
            assert_eq!(status, 200);
            let rows: Vec<Value> = serde_json::from_str(&body).unwrap();
            let ids: Vec<_> = rows.iter().map(|n| n["id"].as_i64().unwrap()).collect();
            assert_eq!(ids, expected);
            assert!(
                headers
                    .to_ascii_lowercase()
                    .lines()
                    .any(|line| line == format!("x-total: {}", expected.len()))
            );
        };
        for flags in ["", "&full_path_search=false"] {
            search("scopedqa123%2Fcrab-child", flags, &[]);
            search("scopedqa123", flags, &[parent]);
            search("crab-child", flags, &[child]);
        }
        search(
            "scopedqa123%2Fcrab-child",
            "&full_path_search=true",
            &[child],
        );
        search("scopedqa123", "&full_path_search=true", &[parent, child]);
    })
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn personal_namespace_web_url_matches_the_user_profile() {
    fixture(|base, owner, parent, _| {
        let get = |path: &str| api(base, path, owner, "GET", None, 200);
        let me = get("/api/v4/user");
        assert_eq!(me["username"], "owner");
        let profile = me["web_url"].as_str().unwrap();
        assert!(profile.ends_with("/owner"));

        let personal = get("/api/v4/namespaces?search=owner");
        let rows = personal.as_array().unwrap();
        assert_eq!(rows.len(), 1);
        let id = rows[0]["id"].as_i64().unwrap();
        assert_ne!(id, parent);
        let by_id = get(&format!("/api/v4/namespaces/{id}"));
        let by_path = get("/api/v4/namespaces/owner");
        for ns in [&rows[0], &by_id, &by_path] {
            assert_eq!(ns["id"], id);
            assert_eq!(ns["kind"], "user");
            assert_eq!(ns["path"], "owner");
            assert_eq!(ns["full_path"], "owner");
            assert_eq!(ns["web_url"], profile);
        }

        let group = get(&format!("/api/v4/namespaces/{parent}"));
        assert_eq!(group["kind"], "group");
        assert!(
            group["web_url"]
                .as_str()
                .unwrap()
                .ends_with("/groups/scopedqa123")
        );
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn existence_suggests_only_available_sibling_paths() {
    fixture(|base, owner, parent, _| {
        let check = |path: &str| {
            api(
                base,
                &format!("/api/v4/namespaces/{path}"),
                owner,
                "GET",
                None,
                200,
            )
        };
        let free = json!({"exists":false,"suggests":[]});
        assert_eq!(
            check("scopedqa123/exists"),
            json!({"exists":true,"suggests":["scopedqa1231"]})
        );
        assert_eq!(check("scopedqa123-free/exists"), free);
        assert_eq!(check("crab-child/exists"), free);
        assert_eq!(
            check(&format!("crab-child-free/exists?parent_id={parent}")),
            free
        );
        let child = format!("crab-child/exists?parent_id={parent}");
        group(base, owner, "crab-child1", None);
        assert_eq!(
            check(&child),
            json!({"exists":true,"suggests":["crab-child1"]})
        );
        group(base, owner, "crab-child1", Some(parent));
        assert_eq!(
            check(&child),
            json!({"exists":true,"suggests":["crab-child2"]})
        );
    })
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn personal_namespace_has_only_basic_fields_and_the_owners_avatar() {
    let dir = tempfile::tempdir().unwrap();
    let pg = Postgres::start(dir.path());
    let owner = auth_for(&pg, "owner");
    let (_app, base) = serve(pg.forge(), dir.path());
    // Allocate a group first so the next user's namespace and account IDs differ.
    let parent = group(&base, &owner, "scopedqa123", None);
    let person = auth_for(&pg, "person");
    let get = |path: &str| api(&base, path, &person, "GET", None, 200);
    let me = get("/api/v4/user");
    assert_eq!(me["username"], "person");
    let account = me["id"].as_i64().unwrap();
    let avatar = me["avatar_url"].as_str().unwrap();
    assert!(avatar.ends_with(&format!("/api/v4/users/{account}/avatar")));

    let rows = get("/api/v4/namespaces?search=person");
    assert_eq!(rows.as_array().unwrap().len(), 1);
    let id = rows[0]["id"].as_i64().unwrap();
    assert_ne!(id, account);
    let by_id = get(&format!("/api/v4/namespaces/{id}"));
    let by_path = get("/api/v4/namespaces/person");
    for ns in [&rows[0], &by_id, &by_path] {
        assert_eq!(ns["id"], id);
        assert_eq!(ns["kind"], "user");
        assert_eq!(ns["path"], "person");
        assert_eq!(ns["full_path"], "person");
        assert_eq!(ns["name"], "person");
        assert_eq!(ns.get("parent_id"), Some(&Value::Null));
        assert!(ns["web_url"].is_string());
        assert_eq!(ns["avatar_url"], avatar);
        assert_eq!(ns.as_object().unwrap().len(), 8);
    }

    let group = api(
        &base,
        &format!("/api/v4/namespaces/{parent}"),
        &owner,
        "GET",
        None,
        200,
    );
    assert_eq!(group["kind"], "group");
    assert_eq!(group["full_name"], "scopedqa123");
    assert_eq!(group["access_level"], 50);
    assert_eq!(group["visibility"], "private");
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn empty_member_and_invitation_lists_have_a_first_page() {
    fixture(|base, owner, parent, _| {
        let project = api(
            base,
            "/api/v4/projects",
            owner,
            "POST",
            Some(json!({"name":"example","namespace_id":parent})),
            201,
        );
        for scope in [
            format!("groups/{parent}"),
            format!("projects/{}", project["id"]),
        ] {
            for (query, total) in [
                ("members?query=absent", 0),
                ("invitations", 0),
                ("members/all?per_page=1", 1),
            ] {
                let file = NamedTempFile::new().unwrap();
                let (status, headers, body) = request_with_headers(
                    base,
                    &format!("/api/v4/{scope}/{query}"),
                    &["-H", &format!("@{}", owner.path().display())],
                    file.path(),
                );
                assert_eq!(status, 200);
                assert_eq!(
                    serde_json::from_str::<Vec<Value>>(&body).unwrap().len(),
                    total
                );
                let headers = headers.to_ascii_lowercase();
                assert!(headers.lines().any(|line| line == "x-total-pages: 1"));
                assert!(
                    headers
                        .lines()
                        .any(|line| line == format!("x-total: {total}"))
                );
            }
        }
    })
}

fn with_shares(check: impl FnOnce(&str, &NamedTempFile, &NamedTempFile, i64, i64, i64)) {
    let dir = tempfile::tempdir().unwrap();
    let pg = Postgres::start(dir.path());
    let owner = auth_for(&pg, "owner");
    let other = auth_for(&pg, "outsider");
    let (_app, base) = serve(pg.forge(), dir.path());
    let source = group(&base, &owner, "source-team", None);
    let target = group(&base, &owner, "target-team", None);
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"book","namespace_id":source,"visibility":"private"})),
        201,
    );
    check(
        &base,
        &owner,
        &other,
        source,
        target,
        project["id"].as_i64().unwrap(),
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn access_request_queues_resolve_an_authorized_source() {
    with_shares(|base, owner, other, source, _, project| {
        for scope in [format!("groups/{source}"), format!("projects/{project}")] {
            let route = format!("/api/v4/{scope}/access_requests");
            api(base, &route, other, "GET", None, 404);
            api(base, &route, other, "POST", None, 404);
            for _ in 0..2 {
                assert_eq!(api(base, &route, owner, "GET", None, 200), json!([]));
            }
        }
    });
}

fn invite(base: &str, owner: &NamedTempFile, scope: &str, target: i64) {
    api(
        base,
        &format!("/api/v4/{scope}/share"),
        owner,
        "POST",
        Some(json!({"group_id":target,"group_access":20})),
        201,
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn group_detail_separates_shared_projects_and_filters_project_only_guests() {
    with_shares(|base, owner, other, source, target, shared| {
        let path = format!("/api/v4/groups/{target}");
        let get = |actor: &NamedTempFile, url: &str| api(base, url, actor, "GET", None, 200);
        let create = |name: &str| {
            api(
                base,
                "/api/v4/projects",
                owner,
                "POST",
                Some(json!({"name":name,"namespace_id":target,"visibility":"private"})),
                201,
            )["id"]
                .as_i64()
                .unwrap()
        };
        let direct = create("direct");
        let sibling = create("sibling");
        invite(base, owner, &format!("projects/{shared}"), target);
        let ids = |rows: &Value| {
            let mut ids = rows
                .as_array()
                .unwrap()
                .iter()
                .map(|p| p["id"].as_i64().unwrap())
                .collect::<Vec<_>>();
            ids.sort_unstable();
            ids
        };
        let mut both = [direct, sibling];
        both.sort_unstable();
        let full = get(owner, &path);
        assert_eq!(ids(&full["projects"]), both);
        assert_eq!(full["projects"][0]["id"], sibling);
        assert_eq!(full["projects"][1]["id"], direct);
        assert_eq!(ids(&full["shared_projects"]), [shared]);
        assert_eq!(full["shared_projects"][0]["namespace"]["id"], source);
        assert!(full["shared_projects"][0].get("permissions").is_none());
        let direct_path = format!("{path}/projects?with_shared=false");
        let shared_path = format!("{path}/projects/shared");
        assert_eq!(ids(&get(owner, &direct_path)), both);
        assert_eq!(ids(&get(owner, &shared_path)), [shared]);
        api(base, &path, other, "GET", None, 404);

        // A direct project Guest can navigate the group without inheriting its other projects.
        let user = get(other, "/api/v4/user");
        let grant = api(
            base,
            &format!("/api/v4/projects/{direct}/members"),
            owner,
            "POST",
            Some(json!({"user_id":user["id"],"access_level":10})),
            201,
        );
        assert_eq!(grant["access_level"], 10);
        let guest = get(other, &format!("{path}?with_projects=true"));
        assert_eq!(ids(&guest["projects"]), [direct]);
        assert_eq!(guest.get("shared_projects"), Some(&json!([])));
        for field in ["permissions", "default_branch", "readme_url"] {
            assert!(guest["projects"][0].get(field).is_none());
        }
        assert_eq!(ids(&get(other, &direct_path)), [direct]);
        assert_eq!(get(other, &shared_path), json!([]));
        for id in [sibling, shared] {
            api(
                base,
                &format!("/api/v4/projects/{id}"),
                other,
                "GET",
                None,
                404,
            );
        }

        api(
            base,
            &format!("/api/v4/projects/{shared}/share/{target}"),
            owner,
            "DELETE",
            None,
            204,
        );
        let revoked = get(owner, &path);
        assert_eq!(ids(&revoked["projects"]), both);
        assert_eq!(revoked.get("shared_projects"), Some(&json!([])));
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn shared_runner_setting_is_only_in_full_group_responses() {
    const FIELD: &str = "shared_runners_setting";
    with_shares(|base, owner, _, source, target, project| {
        let get = |path: &str| api(base, &format!("/api/v4/{path}"), owner, "GET", None, 200);
        let summary = |row: &Value, id: i64| {
            assert_eq!(row["id"], id);
            assert!(row.get(FIELD).is_none());
        };
        let group = format!("groups/{source}");
        let project = format!("projects/{project}");
        summary(&get("namespaces/source-team"), source);
        summary(&get("namespaces?search=source-team")[0], source);
        summary(
            &get(&format!("{group}/transfer_locations?search=target-team"))[0],
            target,
        );
        summary(&get(&format!("{project}/groups"))[0], source);
        summary(
            &get(&format!("{project}/share_locations?search=target-team"))[0],
            target,
        );

        invite(base, owner, &project, target);
        summary(&get(&format!("{project}/invited_groups"))[0], target);
        invite(base, owner, &group, target);
        assert_eq!(get("groups?search=source-team")[0][FIELD], "enabled");
        assert_eq!(get(&format!("{group}/invited_groups"))[0][FIELD], "enabled");
        assert_eq!(
            get(&format!("groups/{target}/groups/shared"))[0][FIELD],
            "enabled"
        );
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_ancestors_only_include_shares_on_request() {
    with_shares(|base, owner, other, source, target, project| {
        let path = format!("/api/v4/projects/{project}/groups");
        let groups = |filter: &str| api(base, &format!("{path}{filter}"), owner, "GET", None, 200);
        api(base, &path, other, "GET", None, 404);
        assert_eq!(groups("")[0]["id"], source);
        assert_eq!(groups("?search=absent"), json!([]));
        invite(base, owner, &format!("projects/{project}"), target);
        assert_eq!(groups("").as_array().unwrap().len(), 1);
        let all = groups("?with_shared=true");
        assert_eq!(all.as_array().unwrap().len(), 2);
        assert_eq!(all[1]["id"], target);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn group_invitations_cap_member_grants_and_revoke_them_on_both_sides() {
    with_shares(|base, owner, other, source, target, project| {
        let get = |path: &str| api(base, path, owner, "GET", None, 200);
        let user = api(base, "/api/v4/user", other, "GET", None, 200);
        api(
            base,
            &format!("/api/v4/groups/{target}/members"),
            owner,
            "POST",
            Some(json!({"user_id":user["id"],"access_level":30})),
            201,
        );
        let invited = format!("/api/v4/groups/{source}/invited_groups");
        let received = format!("/api/v4/groups/{target}/groups/shared");
        let project_path = format!("/api/v4/projects/{project}");
        assert_eq!(get(&invited), json!([]));
        assert_eq!(get(&received), json!([]));
        api(base, &project_path, other, "GET", None, 404);
        invite(base, owner, &format!("groups/{source}"), target);
        assert_eq!(get(&invited)[0]["id"], target);
        assert_eq!(get(&received)[0]["id"], source);
        assert_eq!(
            get(&format!("/api/v4/groups/{source}"))["shared_with_groups"][0]["group_access_level"],
            20
        );
        api(base, &project_path, other, "GET", None, 200);
        let source_path = format!("/api/v4/groups/{source}");
        let detail = api(base, &source_path, other, "GET", None, 200);
        assert!(detail.get("access_level").is_none());
        let member_path = format!("{source_path}/members/all/{}", user["id"]);
        let member = api(base, &member_path, other, "GET", None, 200);
        assert_eq!(member["id"], user["id"]);
        assert_eq!(member["access_level"], 20);
        let delete = format!("{source_path}/share/{target}");
        api(base, &delete, other, "DELETE", None, 403);
        api(base, &delete, owner, "DELETE", None, 204);
        assert_eq!(get(&invited), json!([]));
        assert_eq!(get(&received), json!([]));
        api(base, &project_path, other, "GET", None, 404);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_invitations_track_current_direct_links() {
    with_shares(|base, owner, other, _, target, project| {
        let path = format!("/api/v4/projects/{project}/invited_groups");
        let list = |filter: &str| api(base, &format!("{path}{filter}"), owner, "GET", None, 200);
        api(base, &path, other, "GET", None, 404);
        assert_eq!(list(""), json!([]));
        invite(base, owner, &format!("projects/{project}"), target);
        assert_eq!(list("")[0]["id"], target);
        assert_eq!(list("?search=target-team")[0]["id"], target);
        assert_eq!(list("?search=source-team"), json!([]));
        api(
            base,
            &format!("/api/v4/projects/{project}/share/{target}"),
            owner,
            "DELETE",
            None,
            204,
        );
        assert_eq!(list(""), json!([]));
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn receiving_owner_can_remove_a_shared_project() {
    with_shares(|base, owner, other, _, target, project| {
        let path = format!("/api/v4/groups/{target}/shared_projects/{project}");
        let get = |url: &str| api(base, url, owner, "GET", None, 200);
        let shared = format!("/api/v4/groups/{target}/projects/shared");
        invite(base, owner, &format!("projects/{project}"), target);
        api(base, &path, other, "DELETE", None, 404);
        assert_eq!(get(&shared)[0]["id"], project);
        api(base, &path, owner, "DELETE", None, 204);
        assert_eq!(get(&shared), json!([]));
        assert_eq!(
            get(&format!("/api/v4/projects/{project}"))["shared_with_groups"],
            json!([])
        );
        api(base, &path, owner, "DELETE", None, 404);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_share_destinations_filter_unavailable_and_linked_groups() {
    with_shares(|base, owner, other, _, target, project| {
        group(base, other, "private-team", None);
        let path = format!("/api/v4/projects/{project}/share_locations");
        let list = |search: &str| {
            api(
                base,
                &format!("{path}?search={search}"),
                owner,
                "GET",
                None,
                200,
            )
        };
        api(base, &path, other, "GET", None, 404);
        assert_eq!(list("target-team")[0]["id"], target);
        for search in ["absent", "source-team", "private-team"] {
            assert_eq!(list(search), json!([]));
        }
        invite(base, owner, &format!("projects/{project}"), target);
        assert_eq!(list("target-team"), json!([]));
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn new_group_creation_levels_persist_defaults_and_explicit_restrictions() {
    let dir = tempfile::tempdir().expect("group test directory");
    let pg = Postgres::start(dir.path());
    let owner = auth_for(&pg, "owner");
    let (_app, base) = serve(pg.forge(), dir.path());
    let user = api(&base, "/api/v4/user", &owner, "GET", None, 200);
    for (name, projects, subgroups) in [
        ("defaults", "developer", "maintainer"),
        ("restricted", "maintainer", "owner"),
    ] {
        let mut input = json!({"name":name,"path":name,"visibility":"private"});
        if name == "restricted" {
            input["project_creation_level"] = json!(projects);
            input["subgroup_creation_level"] = json!(subgroups);
        }
        let created = api(&base, "/api/v4/groups", &owner, "POST", Some(input), 201);
        assert!(created.get("access_level").is_none());
        let member_path = format!("/api/v4/groups/{}/members/{}", created["id"], user["id"]);
        let member = api(&base, &member_path, &owner, "GET", None, 200);
        assert_eq!(member["id"], user["id"]);
        assert_eq!(member["access_level"], 50);
        for selector in [created["id"].to_string(), name.to_owned()] {
            let path = format!("/api/v4/groups/{selector}?with_projects=false");
            let detail = api(&base, &path, &owner, "GET", None, 200);
            assert_eq!(detail["id"], created["id"]);
            assert!(detail.get("access_level").is_none());
            assert_eq!(detail["project_creation_level"], projects);
            assert_eq!(detail["subgroup_creation_level"], subgroups);
        }
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn access_requests_survive_restart_and_require_an_authorized_decision() {
    let dir = tempfile::tempdir().expect("test directory");
    let pg = Postgres::start(dir.path());
    let owner = auth_for(&pg, "owner");
    let first = auth_for(&pg, "first");
    let second = auth_for(&pg, "second");
    let (app, base) = serve(pg.forge(), dir.path());
    let resources = ["groups", "projects"].map(|kind| {
        let collection = format!("/api/v4/{kind}");
        let name = format!("public-{kind}");
        let created = api(
            &base,
            &collection,
            &owner,
            "POST",
            Some(json!({"name":name,"path":name,"visibility":"public"})),
            201,
        );
        let path = format!("{collection}/{}", created["id"]);
        let visible = api(&base, &path, &first, "GET", None, 200);
        assert_eq!(visible["visibility"], "public");
        assert_eq!(visible["request_access_enabled"], true);
        let route = format!("{path}/access_requests");
        assert_eq!(api(&base, &route, &owner, "GET", None, 200), json!([]));
        api(&base, &route, &owner, "POST", None, 403);
        api(&base, &route, &first, "GET", None, 403);
        let pending = [&first, &second].map(|user| {
            let uid = api(&base, "/api/v4/user", user, "GET", None, 200)["id"].clone();
            let request = api(&base, &route, user, "POST", None, 201);
            assert_eq!(request["id"], uid);
            assert!(request["requested_at"].is_string());
            api(&base, &route, user, "POST", None, 409);
            api(
                &base,
                &format!("{path}/members/{uid}"),
                &owner,
                "GET",
                None,
                404,
            );
            request
        });
        assert_eq!(api(&base, &route, &owner, "GET", None, 200), json!(pending));
        assert_eq!(
            api(
                &base,
                &format!("{route}?page=2&per_page=1"),
                &owner,
                "GET",
                None,
                200
            ),
            json!([pending[1]])
        );
        (path, pending)
    });
    drop(app);
    let (_app, base) = serve(pg.forge(), dir.path());
    for (path, pending) in resources {
        let route = format!("{path}/access_requests");
        let read = || api(&base, &route, &owner, "GET", None, 200);
        let rows = read();
        assert_eq!(rows.as_array().map(Vec::len), Some(2));
        for (i, row) in pending.iter().enumerate() {
            for field in ["id", "username", "requested_at"] {
                assert_eq!(rows[i][field], row[field]);
            }
        }
        api(&base, &route, &first, "GET", None, 403);
        let id = &pending[0]["id"];
        let peer = &pending[1]["id"];
        let approve = format!("{route}/{id}/approve");
        let decline = format!("{route}/{peer}");
        api(&base, &approve, &first, "PUT", None, 403);
        api(&base, &decline, &first, "DELETE", None, 403);
        api(
            &base,
            &approve,
            &owner,
            "PUT",
            Some(json!({"access_level":99})),
            400,
        );
        assert_eq!(read(), rows);
        let approved = api(
            &base,
            &approve,
            &owner,
            "PUT",
            Some(json!({"access_level":20})),
            200,
        );
        assert_eq!(approved["id"], *id);
        assert_eq!(approved["access_level"], 20);
        assert_eq!(
            api(
                &base,
                &format!("{path}/members/{id}"),
                &owner,
                "GET",
                None,
                200
            )["access_level"],
            20
        );
        api(&base, &approve, &owner, "PUT", None, 404);
        api(&base, &route, &first, "POST", None, 403);
        assert_eq!(read(), json!([rows[1]]));
        api(&base, &decline, &owner, "DELETE", None, 204);
        api(
            &base,
            &format!("{path}/members/{peer}"),
            &owner,
            "GET",
            None,
            404,
        );
        assert_eq!(read(), json!([]));
        let toggle = |enabled| {
            api(
                &base,
                &path,
                &owner,
                "PUT",
                Some(json!({"request_access_enabled":enabled})),
                200,
            )
        };
        assert_eq!(toggle(false)["request_access_enabled"], false);
        api(&base, &route, &second, "POST", None, 403);
        assert_eq!(read(), json!([]));
        assert_eq!(toggle(true)["request_access_enabled"], true);
        api(&base, &route, &second, "POST", None, 201);
        let granted = api(
            &base,
            &format!("{decline}/approve"),
            &owner,
            "PUT",
            None,
            200,
        );
        assert_eq!(granted["access_level"], 30);
        assert_eq!(read(), json!([]));
    }
}
