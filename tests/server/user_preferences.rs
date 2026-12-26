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
