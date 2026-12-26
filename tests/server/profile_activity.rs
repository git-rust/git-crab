use super::{
    Postgres, checked,
    deploy_keys::{api, auth_for},
    serve,
};
use serde_json::Value;
use std::process::Command;

const KEY: &str = "last_activity_on";

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn self_activity_rolls_over_once_per_day_for_the_authenticated_user() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let reader = auth_for(&db, "reader");
    let sql = |q: &str| {
        let bytes = checked(Command::new("psql").args([
            "-XAtqw",
            "-v",
            "ON_ERROR_STOP=1",
            "-d",
            db.dsn.as_str(),
            "-c",
            q,
        ]));
        String::from_utf8(bytes).unwrap().trim().to_owned()
    };
    let today = || sql("SELECT (statement_timestamp() AT TIME ZONE 'UTC')::date");
    let day = today();
    let (_app, base) = serve(db.forge(), root.path());
    let get =
        |actor: &tempfile::NamedTempFile, path: &str| api(&base, path, actor, "GET", None, 200);
    // CE shows today even on an actor's first successful GET /user.
    let initial = get(&owner, "/api/v4/user");
    assert_eq!(initial[KEY].as_str(), Some(day.as_str()));
    assert_eq!(
        sql("SELECT last_activity_on FROM accounts WHERE username='owner'"),
        day
    );
    let owner_version = sql("SELECT xmin FROM accounts WHERE username='owner'");
    assert_eq!(get(&owner, "/api/v4/user")[KEY], initial[KEY]);
    assert_eq!(
        sql("SELECT xmin FROM accounts WHERE username='owner'"),
        owner_version
    );
    assert_eq!(initial.get("current_sign_in_at"), Some(&Value::Null));

    // Exercise a synthetic yesterday-to-today transition with a user who
    // has not yet made a request. No system time or sign-in timestamp is moved.
    let yesterday = sql(
        "UPDATE accounts SET last_activity_on=(statement_timestamp() AT TIME ZONE 'UTC')::date-1 WHERE username='reader' RETURNING last_activity_on",
    );
    assert!(!yesterday.is_empty() && yesterday != day);
    let read = || sql("SELECT last_activity_on FROM accounts WHERE username='reader'");
    let version = || sql("SELECT xmin FROM accounts WHERE username='reader'");
    let before = version();
    let public = get(&owner, "/api/v4/users?username=reader");
    assert_eq!(public.as_array().unwrap().len(), 1);
    assert!(public[0].get(KEY).is_none());
    let peer = get(
        &owner,
        &format!("/api/v4/users/{}", public[0]["id"].as_i64().unwrap()),
    );
    assert!(peer.get(KEY).is_none());
    assert_eq!(read(), yesterday);
    assert_eq!(version(), before);

    let first = get(&reader, "/api/v4/user");
    assert_eq!(first[KEY].as_str(), Some(day.as_str()));
    assert_eq!(read(), day);
    let changed = version();
    assert_ne!(before, changed);
    for _ in 0..2 {
        let me = get(&reader, "/api/v4/user");
        assert_eq!(me["id"], peer["id"]);
        assert_eq!(me[KEY].as_str(), Some(day.as_str()));
        assert_eq!(me.get("current_sign_in_at"), Some(&Value::Null));
    }
    assert_eq!(today(), day, "fixture crossed midnight UTC");
    assert_eq!(read(), day);
    assert_eq!(version(), changed);
}
