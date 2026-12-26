use super::{
    Postgres, checked,
    deploy_keys::{api, auth_for},
    integration_commands::login,
    request, serve,
};
use serde_json::Value;
use std::process::Command;

const KEY: &str = "current_sign_in_at";
const PREVIOUS: &str = "last_sign_in_at";

fn sql(db: &Postgres, query: &str) -> Vec<u8> {
    checked(Command::new("psql").args([
        "-XAtqw",
        "-v",
        "ON_ERROR_STOP=1",
        "-d",
        db.dsn.as_str(),
        "-c",
        query,
    ]))
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn current_sign_in_tracks_successful_logins_only_on_the_current_user() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let peer = auth_for(&db, "reader");
    let (_app, base) = serve(db.forge(), root.path());
    let current = |who: &tempfile::NamedTempFile| api(&base, "/api/v4/user", who, "GET", None, 200);
    let initial = current(&owner);
    assert_eq!(initial["username"], "owner");
    assert_eq!(initial.get(PREVIOUS), Some(&Value::Null));
    assert_eq!(current(&owner).get(PREVIOUS), Some(&Value::Null));
    assert_eq!(current(&peer).get(PREVIOUS), Some(&Value::Null));
    assert_eq!(initial.get(KEY), Some(&Value::Null));
    assert_eq!(current(&owner).get(KEY), Some(&Value::Null));
    assert_eq!(current(&peer).get(KEY), Some(&Value::Null));

    let now_recorded = || {
        let user = current(&owner);
        let at = user
            .get(KEY)
            .and_then(Value::as_str)
            .expect("missing current sign-in time");
        let parsed = chrono::DateTime::parse_from_rfc3339(at).unwrap();
        assert_eq!(
            parsed
                .to_utc()
                .to_rfc3339_opts(chrono::SecondsFormat::Millis, true),
            at
        );
        assert_eq!(
            sql(
                &db,
                "SELECT to_char(current_sign_in_at AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"') FROM accounts WHERE username='owner'"
            ),
            format!("{at}\n").as_bytes()
        );
        parsed
    };
    let previous = || {
        let user = current(&owner);
        let at = user
            .get(PREVIOUS)
            .and_then(Value::as_str)
            .expect("missing previous sign-in time");
        let parsed = chrono::DateTime::parse_from_rfc3339(at).unwrap();
        assert_eq!(
            parsed
                .to_utc()
                .to_rfc3339_opts(chrono::SecondsFormat::Millis, true),
            at
        );
        assert_eq!(
            sql(
                &db,
                "SELECT to_char(last_sign_in_at AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"') FROM accounts WHERE username='owner'"
            ),
            format!("{at}\n").as_bytes()
        );
        parsed
    };
    let jar = root.path().join("signin.cookies");
    let jar = jar.to_str().unwrap();
    let logout = || {
        let (status, _) = request(
            &base,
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
        assert_eq!(
            sql(
                &db,
                "SELECT count(*) FROM browser_sessions WHERE username='owner'"
            ),
            b"0\n"
        );
    };
    login(&db, &base, "owner", jar);
    let first = now_recorded();
    assert_eq!(previous(), first);
    logout();
    assert_eq!(previous(), first);
    assert_eq!(now_recorded(), first);
    let path = format!("/api/v4/users/{}", initial["id"]);
    let detail = api(&base, &path, &peer, "GET", None, 200);
    let list = api(
        &base,
        "/api/v4/users?username=owner",
        &peer,
        "GET",
        None,
        200,
    );
    assert_eq!(detail["id"], initial["id"]);
    assert_eq!(list[0]["id"], initial["id"]);
    assert!(detail.get(KEY).is_none());
    assert!(list[0].get(KEY).is_none());
    assert!(detail.get(PREVIOUS).is_none());
    assert!(list[0].get(PREVIOUS).is_none());

    // Age just this fixture's stored observation instead of sleeping for an hour.
    sql(
        &db,
        "UPDATE accounts SET current_sign_in_at=statement_timestamp()-interval '30 minutes' WHERE username='owner'",
    );
    let recent = now_recorded();
    assert!(recent < first);
    login(&db, &base, "owner", jar);
    assert_eq!(now_recorded(), recent);
    assert_eq!(previous(), first);
    logout();
    sql(
        &db,
        "UPDATE accounts SET current_sign_in_at=statement_timestamp()-interval '61 minutes' WHERE username='owner'",
    );
    let old = now_recorded();
    assert!(old < recent);
    login(&db, &base, "owner", jar);
    assert!(now_recorded() > recent);
    assert_eq!(previous(), old);
    logout();
    assert_eq!(previous(), old);
    assert_eq!(current(&peer).get(PREVIOUS), Some(&Value::Null));
    assert_eq!(current(&peer).get(KEY), Some(&Value::Null));
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn imported_history_stays_unknown_until_a_local_sign_in() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let mapped = auth_for(&db, "mapped");
    let snapshot = root.path().join("account.ndjson");
    let existing = root.path().join("existing.tsv");
    std::fs::write(&snapshot,"{\"id\":42,\"username\":\"remote-user\",\"name\":\"Fixture\",\"state\":\"active\",\"external\":false}\n").unwrap();
    std::fs::write(&existing, "42\tmapped\n").unwrap();
    let import = |db: &Postgres| {
        let mut command = db.forge();
        command
            .args(["import-accounts", "--source-instance", "ce-lab", "--source"])
            .arg(&snapshot)
            .arg("--existing")
            .arg(&existing);
        assert_eq!(checked(&mut command), b"42\tmapped\n");
    };
    import(&db);
    let (app, base) = serve(db.forge(), root.path());
    let me = |origin: &str| api(origin, "/api/v4/user", &mapped, "GET", None, 200);
    let unknown = me(&base);
    assert!(unknown.get(KEY).is_none());
    assert!(unknown.get(PREVIOUS).is_none());
    let jar = root.path().join("import.cookies");
    login(&db, &base, "mapped", jar.to_str().unwrap());
    let first = me(&base);
    assert!(first.get(KEY).is_some_and(Value::is_string));
    assert!(first.get(PREVIOUS).is_none());

    // Keep the first local observation across restore without restoring a browser session.
    let sessions = "SELECT count(*) FROM browser_sessions WHERE username='mapped'";
    assert_eq!(sql(&db, sessions), b"1\n");
    sql(
        &db,
        "UPDATE accounts SET current_sign_in_at=current_sign_in_at-interval '61 minutes' WHERE username='mapped'",
    );
    let prior = me(&base)[KEY].clone();
    assert!(prior.is_string());
    drop(app);
    let backup = root.path().join("backup");
    checked(
        db.forge()
            .args(["backup", "--repos"])
            .arg(root.path().join("repos"))
            .arg("--destination")
            .arg(&backup),
    );
    let fresh = root.path().join("fresh");
    std::fs::create_dir(&fresh).unwrap();
    let restored = Postgres::start(&fresh);
    checked(
        restored
            .forge()
            .args(["restore", "--source"])
            .arg(backup)
            .arg("--repos")
            .arg(fresh.join("repos")),
    );
    assert_eq!(sql(&restored, sessions), b"0\n");
    import(&restored);
    let (_app, base) = serve(restored.forge(), &fresh);
    let replay = me(&base);
    assert_eq!(replay[KEY], prior);
    assert!(replay.get(PREVIOUS).is_none());
    assert!(replay.get("confirmed_at").is_none());
    let jar = fresh.join("signin.cookies");
    login(&restored, &base, "mapped", jar.to_str().unwrap());
    let next = me(&base);
    assert_eq!(next[PREVIOUS], prior);
    assert!(next.get(KEY).is_some_and(Value::is_string));
    assert_ne!(next[KEY], prior);
    assert!(next.get("confirmed_at").is_none());
}
