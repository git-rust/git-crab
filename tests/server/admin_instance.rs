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
    api(&base, SETTINGS, &owner, "GET", None, 403);
    api(
        &base,
        SETTINGS,
        &owner,
        "PUT",
        Some(json!({"signup_enabled":false})),
        403,
    );
    let owner_id = api(&base, "/api/v4/user", &owner, "GET", None, 200)["id"].clone();
    let own = format!("{USERS}/{owner_id}");
    for actor in [&owner, &admin] {
        api(&base, &own, actor, "PUT", Some(json!({"admin":true})), 403);
    }
    assert_eq!(get(&own)["is_admin"], false);
    let admin_id = get("/api/v4/user")["id"].clone();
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
    sql(&db,"WITH project AS (SELECT id FROM projects WHERE name='personal'),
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
