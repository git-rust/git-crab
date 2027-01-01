use super::{
    Postgres, checked,
    deploy_keys::{api, auth_for},
    integration_commands::{body, field, login},
    request, serve, wait_for,
};
use serde_json::json;
use std::{io::Write, process::Command};

const SETTINGS: &str = "/api/v4/application/settings";
const USERS: &str = "/api/v4/users";

fn sql(db: &Postgres, statement: &str) -> String {
    let output = checked(Command::new("psql").args([
        "-X",
        "-v",
        "ON_ERROR_STOP=1",
        "-d",
        db.dsn.as_str(),
        "-Atq",
        "-c",
        statement,
    ]));
    String::from_utf8(output).unwrap().trim().to_owned()
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables and curl"]
async fn self_color_scheme_captures_the_instance_default_on_creation() {
    use sqlx::{Connection, PgConnection};

    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let mut conn = PgConnection::connect(db.dsn.as_str()).await.unwrap();
    let mut older = gitcrab_schema::migrator();
    older.migrations.to_mut().retain(|m| m.version < 403);
    older.run(&mut conn).await.unwrap();
    sqlx::query(
        "INSERT INTO accounts(username,token_digest,projects_limit,can_create_group,color_scheme_id)
         VALUES ('existing',sha256(gen_random_uuid()::text::bytea),10,true,NULL)",
    )
    .execute(&mut conn)
    .await
    .unwrap();
    gitcrab_schema::migrator().run(&mut conn).await.unwrap();
    drop(conn);

    let token = checked(db.forge().args(["rotate-token", "existing"]));
    let mut existing = tempfile::NamedTempFile::new().unwrap();
    writeln!(
        existing,
        "Private-Token: {}",
        std::str::from_utf8(&token).unwrap().trim()
    )
    .unwrap();
    let owner = auth_for(&db, "owner");
    let me = "/api/v4/user";
    {
        let (_app, base) = serve(db.forge(), root.path());
        let initial = api(&base, me, &owner, "GET", None, 200);
        assert_eq!(initial["color_scheme_id"], 1);
    }
    sql(
        &db,
        "UPDATE instance_settings SET default_syntax_highlighting_theme=5",
    );
    let reader = auth_for(&db, "reader");
    sql(
        &db,
        "UPDATE instance_settings SET default_syntax_highlighting_theme=2",
    );
    let snapshot = root.path().join("old-snapshot.ndjson");
    std::fs::write(
        &snapshot,
        r#"{"id":42,"username":"legacy","name":"Legacy","state":"active","external":false}"#,
    )
    .unwrap();
    checked(
        db.forge()
            .args(["import-accounts", "--source-instance", "ce-lab", "--source"])
            .arg(&snapshot),
    );
    assert_eq!(
        sql(
            &db,
            "SELECT count(*) FROM accounts WHERE username IN ('existing','legacy') AND color_scheme_id IS NULL"
        ),
        "2"
    );
    let (_app, base) = serve(db.forge(), root.path());
    let read = |who: &tempfile::NamedTempFile| api(&base, me, who, "GET", None, 200);
    assert_eq!(read(&owner)["color_scheme_id"], 1);
    let account = read(&reader);
    assert_eq!(account["color_scheme_id"], 5);
    assert_eq!(read(&reader)["color_scheme_id"], 5);
    let path = format!("{USERS}/{}", account["id"]);
    let detail = api(&base, &path, &owner, "GET", None, 200);
    let entries = api(
        &base,
        "/api/v4/users?username=reader",
        &owner,
        "GET",
        None,
        200,
    );
    assert_eq!(detail["id"], account["id"]);
    assert_eq!(entries[0]["id"], account["id"]);
    assert!(detail.get("color_scheme_id").is_none());
    assert!(entries[0].get("color_scheme_id").is_none());
    assert!(read(&existing).get("color_scheme_id").is_none());
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn admin_can_change_the_default_syntax_highlighting_theme_for_new_users() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let admin = auth_for(&db, "operator");
    let existing = auth_for(&db, "existing");
    checked(db.forge().args(["grant-instance-admin", "operator"]));
    let (_app, base) = serve(db.forge(), root.path());
    let theme = "default_syntax_highlighting_theme";
    let settings = || api(&base, SETTINGS, &admin, "GET", None, 200);
    let update = |who: &tempfile::NamedTempFile, fields, status| {
        api(&base, SETTINGS, who, "PUT", Some(fields), status)
    };
    let me = |who: &tempfile::NamedTempFile| api(&base, "/api/v4/user", who, "GET", None, 200);
    assert_eq!(settings()[theme], 1);
    assert_eq!(me(&existing)["color_scheme_id"], 1);
    for _ in 0..2 {
        let updated = update(&admin, json!({(theme):2}), 200);
        assert_eq!(updated[theme], 2);
        assert_eq!(settings()[theme], 2);
    }
    let before = settings();
    assert_ne!(before["default_projects_limit"], 3);
    for invalid in [Some(0), Some(8), None] {
        let changes = json!({(theme):invalid,"default_projects_limit":3});
        update(&admin, changes, 400);
        assert_eq!(settings(), before);
    }
    update(&existing, json!({(theme):5}), 403);
    assert_eq!(settings(), before);
    let new_user = auth_for(&db, "new-user");
    assert_eq!(me(&new_user)["color_scheme_id"], 2);
    assert_eq!(me(&existing)["color_scheme_id"], 1);

    let limits = update(&admin, json!({"default_projects_limit":3}), 200);
    assert_eq!(limits["default_projects_limit"], 3);
    assert_eq!(limits[theme], 2);
    assert_eq!(settings(), limits);

    let upper = update(&admin, json!({(theme):7}), 200);
    assert_eq!(upper[theme], 7);
    assert_eq!(upper["default_projects_limit"], 3);
    assert_eq!(settings(), upper);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn admin_limits_blocking_and_recovery_follow_live_credentials() {
    let scratch = tempfile::tempdir().unwrap();
    let root = scratch.path();
    let db = Postgres::start(root);
    let admin = auth_for(&db, "operator");
    let owner = auth_for(&db, "owner");
    checked(db.forge().args(["grant-instance-admin", "operator"]));
    let (_app, base) = serve(db.forge(), root);
    let get = |path: &str| api(&base, path, &admin, "GET", None, 200);
    let settings = get(SETTINGS);
    assert_eq!(settings["deletion_adjourned_period"], 30);
    assert_eq!(settings["default_project_creation"].as_i64(), Some(2));
    api(&base, SETTINGS, &owner, "GET", None, 403);
    api(
        &base,
        SETTINGS,
        &owner,
        "PUT",
        Some(json!({"signup_enabled":false})),
        403,
    );
    let self_view = api(&base, "/api/v4/user", &owner, "GET", None, 200);
    assert!(self_view.get("is_admin").is_none());
    let owner_id = &self_view["id"];
    let own = format!("{USERS}/{owner_id}");
    for actor in [&owner, &admin] {
        api(&base, &own, actor, "PUT", Some(json!({"admin":true})), 403);
    }
    assert_eq!(get(&own)["is_admin"], false);
    let operator = get("/api/v4/user");
    assert_eq!(operator["is_admin"], true);
    let admin_id = &operator["id"];
    api(
        &base,
        &format!("{USERS}/{admin_id}/block"),
        &admin,
        "POST",
        None,
        403,
    );
    for value in [0, 91] {
        api(
            &base,
            SETTINGS,
            &admin,
            "PUT",
            Some(json!({"deletion_adjourned_period":value,"signup_enabled":false})),
            400,
        );
        assert_eq!(get(SETTINGS), settings);
    }
    let edited = api(
        &base,
        SETTINGS,
        &admin,
        "PUT",
        Some(json!({
        "deletion_adjourned_period":7,"signup_enabled":false,"default_projects_limit":0,
        "can_create_group":false,"minimum_password_length":16})),
        200,
    );
    assert_eq!(edited["deletion_adjourned_period"], 7);
    assert_eq!(sql(&db, "SELECT forge_deletion_days()"), "7");
    assert_eq!(request(&base, "/users/sign_up", &[]).0, 404);
    assert!(
        !request(&base, "/users/sign_in", &[])
            .1
            .contains("register-link")
    );
    assert_eq!(
        get(&own)["projects_limit"],
        settings["default_projects_limit"]
    );
    let mut payload = json!({"name":"Synthetic user","username":"learner","email":"learner@example.invalid","skip_confirmation":true,"password":"too-short"});
    api(&base, USERS, &admin, "POST", Some(payload.clone()), 400);
    payload["password"] = json!("Synthetic test password");
    api(&base, USERS, &owner, "POST", Some(payload.clone()), 403);
    payload["admin"] = json!(true);
    api(&base, USERS, &admin, "POST", Some(payload.clone()), 403);
    payload["admin"] = json!(false);
    let account = api(&base, USERS, &admin, "POST", Some(payload), 201);
    assert_eq!(account["is_admin"], false);
    assert_eq!(account["projects_limit"], 0);
    assert_eq!(account["can_create_group"], false);
    let path = format!("{USERS}/{}", account["id"]);
    let credential = api(
        &base,
        &format!("{path}/personal_access_tokens"),
        &admin,
        "POST",
        Some(json!({"name":"live","scopes":["api"]})),
        201,
    );
    let mut learner = tempfile::NamedTempFile::new().unwrap();
    writeln!(
        learner,
        "Private-Token: {}",
        credential["token"].as_str().unwrap()
    )
    .unwrap();
    let create = |name: &str, status| {
        api(
            &base,
            "/api/v4/projects",
            &learner,
            "POST",
            Some(json!({"name":name})),
            status,
        )
    };
    create("over-quota", 403);
    api(
        &base,
        "/api/v4/groups",
        &learner,
        "POST",
        Some(json!({"path":"no-group","name":"No group"})),
        403,
    );
    api(
        &base,
        &path,
        &admin,
        "PUT",
        Some(json!({"projects_limit":-1})),
        400,
    );
    api(
        &base,
        &path,
        &admin,
        "PUT",
        Some(json!({"projects_limit":1,"can_create_group":true})),
        200,
    );
    create("personal", 201);
    create("second", 403);
    assert_eq!(get(&path)["can_create_project"], false);
    let public = api(&base, &path, &owner, "GET", None, 200);
    assert!(public.get("projects_limit").is_none());
    sql(&db,"WITH project AS (SELECT id FROM public.forge_projects WHERE name='personal'),
        pipeline AS (INSERT INTO ci_pipelines (iid,project_id,sha,branch,actor,status,source,checkout_id)
            SELECT 1,id,repeat('a',40),'main','learner','pending','api',gen_random_uuid() FROM project RETURNING id),
        job AS (INSERT INTO ci_jobs(pipeline_id,name,stage,stage_index,script,after_script,tags,status)
            SELECT id,'probe','test',0,ARRAY['echo fixture'],'{}','{}','pending' FROM pipeline)
        INSERT INTO ci_pipeline_schedules(project_id,owner,description,reference,cron,next_run_at)
            SELECT id,'learner','test','main','0 0 * * *',now()+interval '1 day' FROM project");
    let jar = root.join("learner.cookies");
    let jar = jar.to_str().unwrap();
    login(&db, &base, "learner", jar);
    let block = format!("{path}/block");
    api(&base, &block, &owner, "POST", None, 403);
    assert_eq!(api(&base, &block, &admin, "POST", None, 201), true);
    api(&base, &block, &admin, "POST", None, 201);
    assert_eq!(get(&path)["state"], "blocked");
    assert_eq!(get("/api/v4/users?username=learner&active=true"), json!([]));
    let by_name = |exclude: bool, total: &str| {
        let path =
            format!("/api/v4/users?username=learner&exclude_active={exclude}&per_page=1&page=1");
        let (status, headers, body) = super::request_with_headers(
            &base,
            &path,
            &["--header", &format!("@{}", owner.path().display())],
            &root.join("directory.headers"),
        );
        assert_eq!(status, 200);
        assert_eq!(super::header_value(&headers, "x-total"), Some(total));
        serde_json::from_str::<serde_json::Value>(&body).unwrap()
    };
    let blocked = by_name(true, "1");
    assert_eq!(blocked.as_array().unwrap().len(), 1);
    assert_eq!(blocked[0]["id"], account["id"]);
    assert_eq!(blocked[0]["state"], "blocked");
    assert_eq!(by_name(false, "1"), blocked);
    assert_eq!(
        get("/api/v4/users?username=learner&blocked=true")[0]["state"],
        "blocked"
    );
    api(&base, "/api/v4/user", &learner, "GET", None, 403);
    let token_path = format!("/api/v4/personal_access_tokens/{}", credential["id"]);
    assert_eq!(get(&token_path)["active"], true);
    wait_for(30, "blocked user's pipelines and schedules", || {
        (sql(&db,"SELECT status||':'||failure_reason FROM ci_jobs WHERE name='probe' AND NOT EXISTS(SELECT FROM ci_pipeline_schedules WHERE owner='learner' AND active)")=="failed:user_blocked").then_some(())
    });
    let unblock = format!("{path}/unblock");
    assert_eq!(api(&base, &unblock, &admin, "POST", None, 201), true);
    assert_eq!(api(&base, &unblock, &admin, "POST", None, 201), false);
    let active = by_name(false, "1");
    assert_eq!(active.as_array().unwrap().len(), 1);
    assert_eq!(active[0]["id"], account["id"]);
    assert_eq!(active[0]["state"], "active");
    assert_eq!(by_name(true, "0"), json!([]));
    assert_eq!(
        api(&base, "/api/v4/user", &learner, "GET", None, 200)["state"],
        "active"
    );
    assert_eq!(request(&base, "/admin/users", &["-b", jar]).0, 302);
    let attrs = format!("{path}/custom_attributes");
    api(&base, &attrs, &owner, "GET", None, 403);
    let logged = get(&attrs);
    assert_eq!(logged[0]["key"], "blocked_by");
    assert_eq!(logged[1]["key"], "unblocked_by");
    assert!(
        logged[1]["value"]
            .as_str()
            .unwrap()
            .starts_with("operator/")
    );
    assert_eq!(
        sql(
            &db,
            "SELECT count(*) FROM instance_admin_events WHERE action IN ('blocked_by','unblocked_by')"
        ),
        "2"
    );
    assert_eq!(
        sql(
            &db,
            "SELECT count(*) FROM ci_pipeline_schedules WHERE owner='learner' AND active"
        ),
        "0"
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn user_syntax_highlighting_survives_an_unrelated_account_edit() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let admin = auth_for(&db, "operator");
    let owner = auth_for(&db, "owner");
    checked(db.forge().args(["grant-instance-admin", "operator"]));
    let me = "/api/v4/user";
    {
        let (_app, base) = serve(db.forge(), root.path());
        let current = || api(&base, me, &owner, "GET", None, 200);
        let initial = current();
        let path = format!("{USERS}/{}", initial["id"]);
        let change = |data, status| api(&base, &path, &admin, "PUT", Some(data), status);
        assert_eq!(initial["color_scheme_id"], 1);
        for scheme in [7, 1, 5] {
            let saved = change(json!({"color_scheme_id":scheme}), 200);
            assert_eq!(saved["id"], initial["id"]);
            assert_eq!(saved["color_scheme_id"], scheme);
            assert_eq!(current()["color_scheme_id"], scheme);
        }
        let renamed = change(json!({"name":"Example User"}), 200);
        assert_eq!(renamed["color_scheme_id"], 5);
        assert_eq!(current()["color_scheme_id"], 5);
        change(json!({"name":"Discard", "color_scheme_id":50}), 400);
        let after = current();
        assert_eq!(after["color_scheme_id"], 5);
        assert_eq!(after["theme_id"], initial["theme_id"]);
        assert_eq!(after["name"], "Example User");
        assert_eq!(
            sql(
                &db,
                "SELECT count(*) FROM instance_admin_events WHERE action='updated' AND fields=ARRAY['color_scheme_id']"
            ),
            "3"
        );
    }
    let (_app, base) = serve(db.forge(), root.path());
    assert_eq!(
        api(&base, me, &owner, "GET", None, 200)["color_scheme_id"],
        5
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn browser_admin_forms_require_same_origin_session_and_a_current_instance_grant() {
    let scratch = tempfile::tempdir().unwrap();
    let root = scratch.path();
    let db = Postgres::start(root);
    let admin = auth_for(&db, "operator");
    checked(db.forge().args(["grant-instance-admin", "operator"]));
    let (_app, base) = serve(db.forge(), root);
    let jar = root.join("admin.cookies");
    let jar = jar.to_str().unwrap();
    login(&db, &base, "operator", jar);
    let page = |path: &str| request(&base, path, &["-b", jar]);
    let (status, new) = page("/admin/users/new");
    assert_eq!(status, 200);
    let csrf = field(&new, r#"name="csrf-token" content=""#);
    let submit = |path: &str, origin: &str, values: &[(&str, &str)]| {
        let file = body(values);
        request(
            &base,
            path,
            &[
                "-b",
                jar,
                "-H",
                &format!("Origin: {origin}"),
                "--data-binary",
                &format!("@{}", file.path().display()),
            ],
        )
        .0
    };
    let values = [
        ("authenticity_token", csrf),
        ("user[name]", "A <B>"),
        ("user[email]", "new@example.invalid"),
        ("user[username]", "newaccount"),
        ("user[projects_limit]", "5"),
        ("user[can_create_group]", "0"),
    ];
    assert_eq!(
        submit("/admin/users", "https://invalid.example", &values),
        403
    );
    assert_eq!(submit("/admin/users", &base, &values[1..]), 403);
    assert_eq!(submit("/admin/users", &base, &values), 302);
    let path = "/admin/users/newaccount";
    let view = page(path).1;
    assert!(view.contains("A &lt;B&gt;"));
    assert_eq!(
        submit(
            path,
            &base,
            &[("authenticity_token", csrf), ("user[projects_limit]", "4")]
        ),
        302
    );
    assert_eq!(
        submit(
            path,
            &base,
            &[("authenticity_token", csrf), ("user[color_scheme_id]", "3")]
        ),
        400
    );
    let action = |verb: &str| {
        submit(
            &format!("{path}/{verb}"),
            &base,
            &[("authenticity_token", csrf), ("_method", "put")],
        )
    };
    assert_eq!(action("block"), 302);
    assert!(page(path).1.contains("Unblock"));
    assert_eq!(action("unblock"), 302);
    let save = || {
        submit(
            "/admin/application_settings/general",
            &base,
            &[
                ("authenticity_token", csrf),
                ("application_setting[default_projects_limit]", "6"),
            ],
        )
    };
    assert_eq!(save(), 302);
    assert_eq!(
        api(&base, SETTINGS, &admin, "GET", None, 200)["default_projects_limit"],
        6
    );
    checked(db.forge().args(["revoke-instance-admin", "operator"]));
    assert_eq!(page("/admin").0, 404);
    assert_eq!(save(), 404);
    assert_eq!(action("block"), 404);
    assert_eq!(
        sql(
            &db,
            "SELECT projects_limit FROM accounts WHERE username='newaccount' AND NOT blocked"
        ),
        "4"
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn public_trial_accepts_only_unprivileged_username_signups() {
    use super::integration_commands::form;
    let scratch = tempfile::tempdir().unwrap();
    let root = scratch.path();
    let db = Postgres::start(root);
    let mut command = db.forge();
    command.env("GITCRAB_TRIAL_SIGNUP", "true");
    let (_app, base) = serve(command, root);
    let jar = root.join("cookies");
    let jar = jar.to_str().unwrap();
    let signup = request(&base, "/users/sign_up", &[]);
    assert_eq!(signup.0, 200);
    assert!(signup.1.contains("trial-signup"));
    assert!(!signup.1.contains("new_user[email]"));
    let password = uuid::Uuid::new_v4().simple().to_string();
    let submit = |user: &str, origin: &str| {
        form(
            &base,
            "/users",
            jar,
            origin,
            &[
                ("new_user[username]", user),
                ("new_user[email]", "invited@example.invalid"),
                ("new_user[password]", &password),
                ("new_user[admin]", "true"),
            ],
        )
    };
    assert_eq!(submit("visitor", "https://foreign.invalid"), 403);
    sql(
        &db,
        "INSERT INTO account_registrations(username,email,first_name,last_name,password_hash)
        VALUES ('reserved','invited@example.invalid','Reserved','User','pending')",
    );
    assert_eq!(submit("reserved", &base), 422);
    sql(
        &db,
        "INSERT INTO namespaces(kind,path,name) VALUES ('group','occupied','Team')",
    );
    assert_eq!(submit("occupied", &base), 422);
    assert_eq!(submit("Visitor", &base), 200);
    assert_eq!(submit("visitor", &base), 422);
    assert_eq!(
        sql(
            &db,
            "SELECT count(*) FROM accounts WHERE username='visitor' AND primary_email IS NULL
        AND NOT instance_admin AND can_create_group AND projects_limit=10"
        ),
        "1"
    );
    assert_eq!(
        sql(&db, "SELECT username FROM account_registrations"),
        "reserved"
    );
    let login = "/users/sign_in";
    let (_, page) = request(&base, login, &["--cookie-jar", jar]);
    let csrf = field(&page, r#"name="csrf-token" content=""#);
    assert_eq!(
        form(
            &base,
            login,
            jar,
            &base,
            &[
                ("authenticity_token", csrf),
                ("user[login]", "visitor"),
                ("user[password]", &password),
            ]
        ),
        303
    );
    let (status, profile) = request(&base, "/api/v4/user", &["--cookie", jar]);
    assert_eq!(status, 200);
    assert_eq!(
        serde_json::from_str::<serde_json::Value>(&profile).unwrap()["username"],
        "visitor"
    );
    assert_eq!(request(&base, SETTINGS, &["--cookie", jar]).0, 403);
    sql(
        &db,
        "INSERT INTO accounts(username,token_digest) SELECT 'other'||i, sha256(i::text::bytea) FROM generate_series(1,19) AS i",
    );
    assert_eq!(submit("overflow", &base), 429);
    sql(&db, "UPDATE instance_settings SET signup_enabled=false");
    assert_eq!(submit("closed", &base), 404);
    assert_eq!(request(&base, "/users/sign_up", &[]).0, 404);
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn profile_creation_time_respects_viewer_and_visibility() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let admin = auth_for(&db, "operator");
    let peer = auth_for(&db, "peer");
    checked(db.forge().args(["grant-instance-admin", "operator"]));
    checked(db.forge().args(["create-user", "noaddress"]));
    let (_app, base) = serve(db.forge(), root.path());
    let profile = api(
        &base,
        USERS,
        &admin,
        "POST",
        Some(json!({
            "username": "fixture",
            "name": "Fixture User",
            "email": "fixture@example.invalid",
            "force_random_password": true,
            "skip_confirmation": true
        })),
        201,
    );
    assert_eq!(profile["is_admin"], false);
    let path = format!("{USERS}/{}", profile["id"]);
    let read = |who| api(&base, &path, who, "GET", None, 200);
    sql(
        &db,
        "UPDATE accounts SET created_at=TIMESTAMPTZ '2024-01-02 03:04:05.123987+02' WHERE username='fixture'",
    );
    let expected = "2024-01-02T01:04:05.123Z";
    assert_eq!(
        sql(
            &db,
            "SELECT primary_email IS NOT NULL AND primary_email_verified_at IS NOT NULL FROM accounts WHERE username='fixture'"
        ).trim(), "t"
    );
    let card = read(&peer);
    assert_eq!(card["username"], "fixture");
    assert_eq!(card["created_at"], expected);
    assert!(card.get("email").is_none());
    assert_eq!(read(&peer)["created_at"], expected);
    let own = api(&base, "/api/v4/user", &peer, "GET", None, 200);
    let own_path = format!("{USERS}/{}", own["id"]);
    let own_card = api(&base, &own_path, &peer, "GET", None, 200);
    assert!(own_card["created_at"].is_string());
    let no_address = api(
        &base,
        "/api/v4/users?username=noaddress",
        &peer,
        "GET",
        None,
        200,
    );
    assert_eq!(no_address[0]["username"], "noaddress");
    let other_path = format!("{USERS}/{}", no_address[0]["id"]);
    let other = api(&base, &other_path, &peer, "GET", None, 200);
    assert_eq!(other["username"], "noaddress");
    assert!(other.get("created_at").is_none());
    assert!(api(&base, &other_path, &admin, "GET", None, 200)["created_at"].is_string());
    let list = api(
        &base,
        "/api/v4/users?username=fixture",
        &peer,
        "GET",
        None,
        200,
    );
    assert_eq!(list[0]["id"], profile["id"]);
    assert!(list[0].get("created_at").is_none());
    sql(
        &db,
        "UPDATE accounts SET profile_details=jsonb_build_object('private_profile',true) WHERE username='fixture'",
    );
    assert!(read(&peer).get("created_at").is_none());
    assert_eq!(read(&admin)["created_at"], expected);
    sql(
        &db,
        "UPDATE accounts SET profile_details=jsonb_build_object('private_profile',false) WHERE username='fixture'",
    );
    assert_eq!(read(&peer)["created_at"], expected);
    // Clear the timestamp separately. A primary-address update sets it via trigger.
    sql(
        &db,
        "UPDATE accounts SET primary_email_verified_at=NULL WHERE username='fixture'",
    );
    assert_eq!(sql(&db, "SELECT primary_email IS NOT NULL AND primary_email_verified_at IS NULL FROM accounts WHERE username='fixture'").trim(), "t");
    assert!(read(&peer).get("created_at").is_none());
    assert_eq!(read(&admin)["created_at"], expected);
    sql(
        &db,
        "UPDATE accounts SET primary_email_verified_at=statement_timestamp() WHERE username='fixture'",
    );
    assert_eq!(read(&peer)["created_at"], expected);
    api(&base, &format!("{path}/block"), &admin, "POST", None, 201);
    let blocked = read(&peer);
    assert_eq!(blocked["state"], "blocked");
    assert!(blocked.get("created_at").is_none());
    assert_eq!(read(&admin)["created_at"], expected);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn worker_status_separates_lag_from_readiness_and_recovers_after_lease_loss() {
    use super::{TestProcess, webhook_queue::Receipt};
    use std::{
        fs,
        net::TcpListener,
        time::{Duration, SystemTime},
    };
    const STATUS: &str = "/api/v4/admin/worker_status";
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let admin = auth_for(&db, "operator");
    let owner = auth_for(&db, "ordinary");
    checked(db.forge().args(["grant-instance-admin", "operator"]));
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.set_nonblocking(true).unwrap();
    let origin = format!("http://{}", listener.local_addr().unwrap());
    let mut command = db.forge();
    command.env("FORGE_WEBHOOK_LOCAL_ORIGINS", &origin);
    let (mut app, base) = serve(command, root.path());
    api(&base, STATUS, &owner, "GET", None, 403);
    assert_eq!(request(&base, STATUS, &[]).0, 401);
    let status = || api(&base, STATUS, &admin, "GET", None, 200);
    let create = |path: &str, data| api(&base, path, &owner, "POST", Some(data), 201);
    let project = create(
        "/api/v4/projects",
        json!({
            "name":"ops-private","visibility":"private","default_branch":"main","initialize_with_readme":true
        }),
    );
    let scope = format!("/api/v4/projects/{}", project["id"]);
    create(
        &format!("{scope}/repository/commits"),
        json!({
            "branch":"topic","start_branch":"main","commit_message":"Private message",
            "actions":[{"action":"create","file_path":".gitlab-ci.yml","content":"check:\n  script: echo verified\n"}]
        }),
    );
    wait_for(15, "the pending CI job", || {
        (sql(&db, "SELECT count(*) FROM ci_jobs WHERE status='pending'") == "1").then_some(())
    });
    sql(
        &db,
        "UPDATE ci_jobs SET pending_at=now()-interval '10 minutes' WHERE status='pending'",
    );
    create(
        &format!("{scope}/hooks"),
        json!({
            "url":format!("{origin}/hooks"),"issues_events":true,"push_events":false
        }),
    );

    // Pause receipt handling while preserving normal read access.
    let blocker = TestProcess::start(
        Command::new("psql").args([
            "-XAt",
            "-v",
            "ON_ERROR_STOP=1",
            db.dsn.as_str(),
            "-c",
            "BEGIN; LOCK TABLE push_events IN SHARE MODE; SELECT pg_sleep(60)",
        ]),
        &root.path().join("hold.log"),
    );
    wait_for(10, "the receipt lock", || {
        (sql(&db,"SELECT count(*) FROM pg_locks WHERE relation='push_events'::regclass AND mode='ShareLock' AND granted")=="1").then_some(())
    });
    create(
        &format!("{scope}/repository/branches"),
        json!({"branch":"queued","ref":"main"}),
    );
    let repo = fs::read_dir(root.path().join("repos"))
        .unwrap()
        .map(|e| e.unwrap().path())
        .find(|p| p.extension().is_some_and(|ext| ext == "git"))
        .unwrap();
    let receipt = wait_for(10, "the queued push", || {
        fs::read_dir(repo.join("forge-pending-pushes"))
            .ok()?
            .filter_map(Result::ok)
            .map(|e| e.path())
            .find(|p| p.is_file())
    });
    fs::File::open(&receipt)
        .unwrap()
        .set_modified(SystemTime::now() - Duration::from_secs(600))
        .unwrap();

    create(
        &format!("{scope}/issues"),
        json!({"title":"Confidential fixture"}),
    );
    let mut delivery = Receipt::receive(&listener);
    let sample = status();
    let queues = &sample["queues"];
    assert_eq!(sample["phase"], "serving");
    assert_eq!(sample["workers_paused"], false);
    assert!(sample["checkpoint"].is_null());
    assert_eq!(queues["registry_cleanup"]["state"], "disabled");
    assert_eq!(queues["push"]["state"], "stalled");
    assert!(queues["push"]["depth"].as_i64().unwrap() >= 1);
    assert_eq!(queues["ci"]["state"], "runner_wait");
    assert_eq!(queues["webhook"]["depth"], 1);
    assert_eq!(queues["webhook"]["uncertain"], 1);
    assert!(sample["lease_last_success_unix_seconds"].is_i64());
    for name in [
        "ordinary",
        "operator",
        "ops-private",
        "Private message",
        "Confidential fixture",
        "http",
        "token",
        "queued",
    ] {
        assert!(!sample.to_string().contains(name));
    }
    let (code, public) = request(&base, "/health/ready", &[]);
    assert_eq!(code, 200);
    assert_eq!(
        serde_json::from_str::<serde_json::Value>(&public).unwrap(),
        json!({"database":true,"storage":true})
    );
    delivery.respond("503 Service Unavailable");
    sql(
        &db,
        "SELECT pg_terminate_backend(pid) FROM pg_locks WHERE relation='push_events'::regclass AND mode='ShareLock' AND granted",
    );
    drop(blocker);
    wait_for(15, "the queue to recover", || {
        let sample = status();
        let queues = &sample["queues"];
        (queues["push"]["state"] == "idle"
            && queues["webhook"]["depth"] == 0
            && queues["webhook"]["uncertain"] == 0
            && queues["webhook"]["terminal_failures"] == 1)
            .then_some(())
    });
    // Keep an authenticated, read-only Git transfer in progress with only
    // half a flush packet. Cancel the client and observe the slot release.
    let address = base.strip_prefix("http://").unwrap();
    let mut transfer = std::net::TcpStream::connect(address).unwrap();
    let header = fs::read_to_string(owner.path()).unwrap();
    write!(
        transfer,
        "POST /ordinary/ops-private.git/git-upload-pack HTTP/1.1\r\n\
         Host: {address}\r\n{}\r\nContent-Type: application/x-git-upload-pack-request\r\n\
         Content-Length: 4\r\nConnection: close\r\n\r\n00",
        header.trim()
    )
    .unwrap();
    wait_for(12, "a live Git transfer", || {
        let sample = status();
        let active = sample["active_transfers"].as_u64().unwrap();
        (active > 0 && active <= sample["transfer_limit"].as_u64().unwrap()).then_some(())
    });
    drop(transfer);
    wait_for(12, "the canceled Git slot to return", || {
        (status()["active_transfers"] == 0).then_some(())
    });
    let terminated = sql(
        &db,
        "SELECT pg_terminate_backend(pid) FROM pg_locks WHERE locktype='advisory'
        AND classid=70 AND objid=1869768549 AND mode='ShareLock' AND granted",
    );
    assert_eq!(terminated, "t");
    let stopped = wait_for(15, "lease loss to stop service", || {
        app.0.try_wait().unwrap()
    });
    assert!(!stopped.success());
    drop(app);
    let (_app, base) = serve(db.forge(), root.path());
    let recovered = api(&base, STATUS, &admin, "GET", None, 200);
    assert_eq!(recovered["queues"]["push"]["depth"], 0);
    assert_eq!(recovered["queues"]["webhook"]["terminal_failures"], 1);
    assert_eq!(recovered["queues"]["webhook"]["uncertain"], 0);
    assert_eq!(request(&base, "/health/ready", &[]).0, 200);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn worker_status_bounds_unconfirmed_mail_and_recovers_from_a_sampling_timeout() {
    const STATUS: &str = "/api/v4/admin/worker_status";
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let admin = auth_for(&db, "operator");
    let ordinary = auth_for(&db, "guest");
    checked(db.forge().args(["grant-instance-admin", "operator"]));
    // No receiver or actual queue row. Simulate a lost acknowledgement,
    // including orphaned claims and more history than a single sample.
    sql(&db, "INSERT INTO delivery_effects(destination,queue_id,source_id,object_kind,payload_sha256,state,updated_at,receipt)
        SELECT 'mail',i,'private-source','private-kind',sha256('private-body'::bytea),
          CASE WHEN i<1100 THEN 'uncertain' ELSE 'failed' END, now()-interval '10 minutes','private-response'
        FROM generate_series(1,2200) i");
    let (app, base) = serve(db.forge(), root.path());
    let status = || api(&base, STATUS, &admin, "GET", None, 200);
    let sample = status();
    let mail = &sample["queues"]["mail"];
    assert_eq!(mail["state"], "reconcile");
    assert_eq!(mail["depth"], 0);
    assert_eq!(mail["uncertain"], 1001);
    assert_eq!(mail["terminal_failures"], 1000);
    assert_eq!(mail["truncated"], true);
    assert!(mail["oldest_uncertain_age_seconds"].as_i64().unwrap() >= 600);
    assert!(!sample.to_string().contains("private-"));
    api(&base, STATUS, &ordinary, "GET", None, 403);
    // Cached data must never bypass the current caller's authorization.
    checked(db.forge().args(["revoke-instance-admin", "operator"]));
    api(&base, STATUS, &admin, "GET", None, 403);
    checked(db.forge().args(["grant-instance-admin", "operator"]));
    assert_eq!(status()["queues"]["mail"]["state"], "reconcile");

    // Block the monitoring query itself. Readiness must remain independent.
    let blocker = super::TestProcess::start(
        Command::new("psql").args([
            "-XAt",
            "-v",
            "ON_ERROR_STOP=1",
            db.dsn.as_str(),
            "-c",
            "BEGIN; LOCK TABLE delivery_effects IN ACCESS EXCLUSIVE MODE; SELECT pg_sleep(45)",
        ]),
        &root.path().join("hold-monitor.log"),
    );
    let pid = wait_for(10, "the monitoring lock", || {
        sql(
            &db,
            "SELECT pid FROM pg_locks WHERE relation='delivery_effects'::regclass
             AND mode='AccessExclusiveLock' AND granted",
        )
        .parse::<u32>()
        .ok()
    });
    let auth = format!("@{}", admin.path().display());
    wait_for(12, "a bounded unavailable sample", || {
        let (code, body) = request(&base, STATUS, &["-H", &auth]);
        assert!(!body.contains("private-"));
        (code == 503).then_some(())
    });
    assert_eq!(request(&base, "/health/ready", &[]).0, 200);
    assert_eq!(
        sql(&db, &format!("SELECT pg_terminate_backend({pid},10000)")),
        "t"
    );
    drop(blocker);
    let recovered = status();
    assert_eq!(recovered["queues"]["mail"]["state"], "reconcile");
    drop(app);
    let (_app, base) = serve(db.forge(), root.path());
    let restarted = api(&base, STATUS, &admin, "GET", None, 200);
    assert_eq!(restarted["queues"]["mail"]["uncertain"], 1001);
    assert_eq!(restarted["queues"]["mail"]["state"], "reconcile");
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn current_user_exposes_the_account_confirmation_instant_after_provisioning() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let admin = auth_for(&db, "operator");
    let other = auth_for(&db, "observer");
    sql(
        &db,
        "UPDATE instance_settings SET default_syntax_highlighting_theme=6",
    );
    checked(db.forge().args(["grant-instance-admin", "operator"]));
    let (_app, base) = serve(db.forge(), root.path());
    let created = api(
        &base,
        USERS,
        &admin,
        "POST",
        Some(json!({
            "username":"fixture","name":"Fixture User","email":"fixture@example.invalid",
            "force_random_password":true,"skip_confirmation":true
        })),
        201,
    );
    let path = format!("{USERS}/{}", created["id"]);
    let issued = api(
        &base,
        &format!("{path}/personal_access_tokens"),
        &admin,
        "POST",
        Some(json!({"name":"profile","scopes":["api"]})),
        201,
    );
    let mut credential = tempfile::NamedTempFile::new().unwrap();
    writeln!(
        credential,
        "Private-Token: {}",
        issued["token"].as_str().unwrap()
    )
    .unwrap();
    let current = || api(&base, "/api/v4/user", &credential, "GET", None, 200);
    let saved = sql(
        &db,
        "SELECT to_char(account_confirmed_at AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"') FROM accounts WHERE username='fixture'",
    );
    assert!(!saved.trim().is_empty());
    let initial = current();
    assert_eq!(initial["confirmed_at"], saved.trim());
    assert_eq!(initial["color_scheme_id"], 6);
    sql(
        &db,
        "UPDATE instance_settings SET default_syntax_highlighting_theme=1",
    );
    api(
        &base,
        &path,
        &admin,
        "PUT",
        Some(json!({"name":"Renamed Fixture"})),
        200,
    );
    let edited = current();
    assert_eq!(edited["name"], "Renamed Fixture");
    assert_eq!(edited["color_scheme_id"], 6);
    assert_eq!(initial.get("current_sign_in_at"), Some(&json!(null)));
    assert_eq!(initial.get("last_sign_in_at"), Some(&json!(null)));
    assert!(
        api(&base, &path, &other, "GET", None, 200)
            .get("confirmed_at")
            .is_none()
    );
    assert!(
        api(
            &base,
            "/api/v4/users?username=fixture",
            &other,
            "GET",
            None,
            200
        )[0]
        .get("confirmed_at")
        .is_none()
    );
    // Changing the verification time of a particular email is not a new account confirmation.
    sql(
        &db,
        "UPDATE accounts SET primary_email_verified_at=TIMESTAMPTZ '2022-01-02 03:04:05+02' WHERE username='fixture'",
    );
    assert_eq!(current()["confirmed_at"], saved.trim());
    sql(
        &db,
        "UPDATE accounts SET account_confirmed_at=TIMESTAMPTZ '2024-01-02 03:04:05.123987+02' WHERE username='fixture'",
    );
    assert_eq!(current()["confirmed_at"], "2024-01-02T01:04:05.123Z");
    sql(
        &db,
        "UPDATE accounts SET account_confirmed_at=NULL WHERE username='fixture'",
    );
    assert!(current().get("confirmed_at").is_none());
}
