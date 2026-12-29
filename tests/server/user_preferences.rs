use super::{
    Postgres, checked,
    deploy_keys::{api, auth_for},
    serve,
};
use serde_json::{Value, json};
use std::process::Command;

const PATH: &str = "/api/v4/user/preferences";

fn defaults(user_id: i64) -> Value {
    json!({
        "id": null,
        "user_id": user_id,
        "view_diffs_file_by_file": false,
        "show_whitespace_in_diffs": true,
        "pass_user_identities_to_ci_jwt": false,
        "policy_advanced_editor": false,
        "emoji_skin_tone": "default",
        "mobile_push_working_hours_enabled": false,
        "mobile_push_working_hours_start": null,
        "mobile_push_working_hours_end": null,
        "mobile_push_working_days": ["monday", "tuesday", "wednesday", "thursday", "friday"],
        "mobile_push_working_hours_time_zone": null
    })
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn self_preferences_read_unsaved_and_persisted_settings_without_writes() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let reader = auth_for(&db, "reader");
    let sql = |statement: &str| {
        checked(Command::new("psql").args([
            "-XAtqw",
            "-v",
            "ON_ERROR_STOP=1",
            "-d",
            db.dsn.as_str(),
            "-c",
            statement,
        ]))
    };
    let state = || sql("SELECT id,user_id,xmin FROM user_preferences ORDER BY user_id");
    let read = |base: &str, who: &tempfile::NamedTempFile| api(base, PATH, who, "GET", None, 200);
    let (expected, control, rows) = {
        let (_app, base) = serve(db.forge(), root.path());
        let me = |who: &tempfile::NamedTempFile| {
            let profile = api(&base, "/api/v4/user", who, "GET", None, 200);
            profile["id"].as_i64().filter(|v| *v > 0).unwrap()
        };
        let owner_id = me(&owner);
        let reader_id = me(&reader);
        assert_ne!(owner_id, reader_id);
        let control = defaults(reader_id);
        for _ in 0..2 {
            assert_eq!(read(&base, &owner), defaults(owner_id));
            assert_eq!(read(&base, &reader), control);
        }
        assert!(state().is_empty());
        // A stored row has its own identity, unrelated to the account id.
        let saved = sql("INSERT INTO user_preferences(user_id,created_at,updated_at)
             SELECT api_id,statement_timestamp(),statement_timestamp() FROM accounts WHERE username='reader'
             RETURNING id");
        let id = std::str::from_utf8(&saved)
            .unwrap()
            .trim()
            .parse::<i64>()
            .unwrap();
        assert!(id > 0);
        let mut expected = control;
        expected["id"] = json!(id);
        assert_eq!(read(&base, &reader), expected);
        sql(
            r#"UPDATE user_preferences SET view_diffs_file_by_file=true,show_whitespace_in_diffs=false,
              policy_advanced_editor=true,emoji_skin_tone=4,
              mobile_push_working_hours='{"enabled":true,"start":540,"end":1020,"days":["monday","friday"],"time_zone":"UTC"}',
              updated_at=statement_timestamp()
              WHERE user_id=(SELECT api_id FROM accounts WHERE username='reader')"#,
        );
        expected["view_diffs_file_by_file"] = json!(true);
        expected["show_whitespace_in_diffs"] = json!(false);
        expected["policy_advanced_editor"] = json!(true);
        expected["emoji_skin_tone"] = json!("medium_dark");
        expected["mobile_push_working_hours_enabled"] = json!(true);
        expected["mobile_push_working_hours_start"] = json!(540);
        expected["mobile_push_working_hours_end"] = json!(1020);
        expected["mobile_push_working_days"] = json!(["monday", "friday"]);
        expected["mobile_push_working_hours_time_zone"] = json!("UTC");
        let rows = state();
        assert_eq!(read(&base, &reader), expected);
        assert_eq!(read(&base, &reader), expected);
        assert_eq!(read(&base, &owner), defaults(owner_id));
        assert_eq!(rows, state());
        (expected, defaults(owner_id), rows)
    };
    let (_app, base) = serve(db.forge(), root.path());
    assert_eq!(read(&base, &reader), expected);
    assert_eq!(read(&base, &owner), control);
    assert_eq!(rows, state());
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn partial_diff_preferences_survive_another_sign_in() {
    use super::{integration_commands::login, request};
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let peer = auth_for(&db, "reader");
    let read = |base: &str, user: &tempfile::NamedTempFile| api(base, PATH, user, "GET", None, 200);
    let enter = |base: &str, jar_name: &str, expected: &Value| {
        let jar = root.path().join(jar_name);
        let jar = jar.to_str().unwrap();
        login(&db, base, "reader", jar);
        let (status, body) = request(base, PATH, &["--cookie", jar]);
        assert_eq!(status, 200);
        assert_eq!(&serde_json::from_str::<Value>(&body).unwrap(), expected);
        let (status, _) = request(
            base,
            "/users/sign_out",
            &[
                "-X",
                "POST",
                "--cookie",
                jar,
                "--header",
                &format!("Origin: {base}"),
            ],
        );
        assert_eq!(status, 303);
    };
    let rows = || {
        let sql = "SELECT a.username,p.id,p.user_id,p.xmin FROM user_preferences p
                   JOIN accounts a ON p.user_id=a.api_id ORDER BY a.username";
        checked(Command::new("psql").args([
            "-XAtqw",
            "-v",
            "ON_ERROR_STOP=1",
            "-d",
            db.dsn.as_str(),
            "-c",
            sql,
        ]))
    };
    let sequence = || {
        let sql = "SELECT last_value,is_called FROM user_preferences_id_seq";
        checked(Command::new("psql").args([
            "-XAtqw",
            "-v",
            "ON_ERROR_STOP=1",
            "-d",
            db.dsn.as_str(),
            "-c",
            sql,
        ]))
    };
    let (control, expected) = {
        let (_app, base) = serve(db.forge(), root.path());
        let me = |user: &tempfile::NamedTempFile| {
            api(&base, "/api/v4/user", user, "GET", None, 200)["id"]
                .as_i64()
                .unwrap()
        };
        let mut control = defaults(me(&owner));
        let mut expected = defaults(me(&peer));
        assert_ne!(control["user_id"], expected["user_id"]);
        assert_eq!(read(&base, &owner), control);
        assert_eq!(read(&base, &peer), expected);
        assert!(rows().is_empty());
        let save = |who: &tempfile::NamedTempFile, state: &mut Value, field: &str, value: bool| {
            let initial = state["id"].is_null();
            let previous = sequence();
            let saved = api(&base, PATH, who, "PUT", Some(json!({(field): value})), 200);
            if initial {
                assert_ne!(sequence(), previous);
                assert!(saved["id"].as_i64().is_some_and(|id| id > 0));
                state["id"] = saved["id"].clone();
            } else {
                assert_eq!(sequence(), previous);
            }
            state[field] = json!(value);
            assert_eq!(saved, *state);
            assert_eq!(read(&base, who), *state);
        };
        for value in [true, false] {
            save(&owner, &mut control, "view_diffs_file_by_file", value);
            assert_eq!(read(&base, &peer), expected);
        }
        for (field, value) in [
            ("show_whitespace_in_diffs", false),
            ("view_diffs_file_by_file", true),
            ("view_diffs_file_by_file", false),
        ] {
            save(&peer, &mut expected, field, value);
            assert_eq!(read(&base, &owner), control);
        }
        assert_ne!(control["id"], expected["id"]);
        let previous = rows();
        save(&peer, &mut expected, "view_diffs_file_by_file", false);
        assert_eq!(previous, rows());
        let stored = String::from_utf8(previous).unwrap();
        let mut lines = stored.lines();
        for (actor, user) in [("owner", &control), ("reader", &expected)] {
            let relation = format!("{actor}|{}|{}|", user["id"], user["user_id"]);
            assert!(lines.next().unwrap().starts_with(&relation));
        }
        assert!(lines.next().is_none());
        enter(&base, "first.cookies", &expected);
        (control, expected)
    };
    let (_app, base) = serve(db.forge(), root.path());
    enter(&base, "second.cookies", &expected);
    assert_eq!(read(&base, &owner), control);
    assert_eq!(read(&base, &peer), expected);
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables and curl"]
async fn partial_diff_preference_validation_and_scopes_do_not_create_rows() {
    use super::request;
    use sqlx::{Connection, PgConnection};
    use std::io::Write;
    use tokio::time::{Duration, interval, timeout};
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let admin = auth_for(&db, "admin");
    let user = auth_for(&db, "ordinary");
    checked(db.forge().args(["grant-instance-admin", "admin"]));
    let (_app, base) = serve(db.forge(), root.path());
    let id = api(&base, "/api/v4/user", &user, "GET", None, 200)["id"]
        .as_i64()
        .unwrap();
    let settings = defaults(id);
    assert_eq!(api(&base, PATH, &user, "GET", None, 200), settings);
    let valid = json!({"show_whitespace_in_diffs":false});
    let (status, _) = request(&base, PATH, &["-X", "PUT", "--json", &valid.to_string()]);
    assert_eq!(status, 401);

    let issue = |scope: &str| {
        let issued = api(
            &base,
            &format!("/api/v4/users/{id}/personal_access_tokens"),
            &admin,
            "POST",
            Some(json!({"name":format!("diff-{scope}"),"scopes":[scope]})),
            201,
        );
        let mut header = tempfile::NamedTempFile::new().unwrap();
        writeln!(
            header,
            "PRIVATE-TOKEN: {}",
            issued["token"].as_str().unwrap()
        )
        .unwrap();
        (header, issued["id"].as_i64().unwrap())
    };
    let (reader, _) = issue("read_api");
    assert_eq!(api(&base, PATH, &reader, "GET", None, 200), settings);
    api(&base, PATH, &reader, "PUT", Some(valid.clone()), 403);
    for invalid in [
        json!({}),
        json!({"view_diffs_file_by_file": null}),
        json!({"view_diffs_file_by_file": true, "show_whitespace_in_diffs": null}),
        json!({"view_diffs_file_by_file": true, "show_whitespace_in_diffs": "invalid"}),
        json!({"view_diffs_file_by_file": true, "user_id": 29}),
    ] {
        api(&base, PATH, &user, "PUT", Some(invalid), 400);
        assert_eq!(api(&base, PATH, &user, "GET", None, 200), settings);
    }
    let (writer, token_id) = issue("api");
    let saved = api(&base, PATH, &writer, "PUT", Some(valid), 200);
    assert_eq!(saved["show_whitespace_in_diffs"], false);

    // Let authentication finish, but hold the account until the admin has
    // revoked the token. Wait for the actual lock conflict before revoking.
    let mut conn = PgConnection::connect(db.dsn.as_str()).await.unwrap();
    let mut gate = conn.begin().await.unwrap();
    sqlx::query("SELECT username FROM accounts WHERE api_id=$1 FOR UPDATE")
        .bind(id)
        .fetch_one(&mut *gate)
        .await
        .unwrap();
    let url = base.clone();
    let pending = tokio::task::spawn_blocking(move || {
        let undo = json!({"show_whitespace_in_diffs":true});
        api(&url, PATH, &writer, "PUT", Some(undo.clone()), 401);
        (writer, undo)
    });
    timeout(Duration::from_secs(4), async {
        let mut poll = interval(Duration::from_millis(10));
        while !sqlx::query_scalar::<_, bool>(
            "SELECT EXISTS(SELECT FROM pg_locks WHERE NOT granted
             AND pg_backend_pid()=ANY(pg_blocking_pids(pid)))",
        )
        .fetch_one(&mut *gate)
        .await
        .unwrap()
        {
            poll.tick().await;
        }
    })
    .await
    .expect("preference update did not wait for the account");
    let revoke = format!("/api/v4/personal_access_tokens/{token_id}");
    api(&base, &revoke, &admin, "DELETE", None, 204);
    gate.commit().await.unwrap();
    let (writer, undo) = pending.await.unwrap();
    api(&base, PATH, &writer, "PUT", Some(undo), 401);
    assert_eq!(api(&base, PATH, &user, "GET", None, 200), saved);
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn emoji_skin_tones_round_trip_and_preserve_unrelated_preferences() {
    let root = tempfile::tempdir().expect("test directory");
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let peer = auth_for(&db, "reader");
    let read = |base: &str, user: &tempfile::NamedTempFile| api(base, PATH, user, "GET", None, 200);
    let (control, expected) = {
        let (_app, base) = serve(db.forge(), root.path());
        let control = read(&base, &peer);
        let mut expected = read(&base, &owner);
        let write = |data, status| api(&base, PATH, &owner, "PUT", Some(data), status);
        for tone in [
            "light",
            "default",
            "medium_light",
            "medium",
            "medium_dark",
            "dark",
        ] {
            let saved = write(json!({"emoji_skin_tone":tone}), 200);
            if expected["id"].is_null() {
                assert!(saved["id"].is_number());
                expected["id"] = saved["id"].clone();
            }
            expected["emoji_skin_tone"] = json!(tone);
            assert_eq!(saved, expected);
            assert_eq!(read(&base, &owner), expected);
            expected["view_diffs_file_by_file"] = json!(true);
            assert_eq!(
                write(json!({"view_diffs_file_by_file":true}), 200),
                expected
            );
        }
        for tone in [json!("purple"), json!(null), json!(4)] {
            let payload = json!({"emoji_skin_tone":tone,"view_diffs_file_by_file":false});
            let (status, error) = super::request(
                &base,
                PATH,
                &[
                    "-X",
                    "PUT",
                    "-H",
                    &format!("@{}", owner.path().display()),
                    "--json",
                    &payload.to_string(),
                ],
            );
            assert_eq!(status, 400);
            assert_eq!(
                serde_json::from_str::<Value>(&error).expect("validation error"),
                json!({"error":"emoji_skin_tone does not have a valid value"})
            );
            assert_eq!(read(&base, &owner), expected);
        }
        assert_eq!(read(&base, &peer), control);
        (control, expected)
    };
    let (_app, base) = serve(db.forge(), root.path());
    assert_eq!(read(&base, &owner), expected);
    assert_eq!(read(&base, &peer), control);
}
