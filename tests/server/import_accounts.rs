#[path = "import_accounts/ce.rs"]
mod ce;

use crate::{Api, GitAccount, Postgres, checked, serve};
use serde_json::{Value, json};
use std::{fs, process::Command, thread};

#[test]
#[ignore = "requires local PostgreSQL executables"]
fn account_export_preserves_the_saved_text_editor_across_import_and_replay() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let psql = || {
        let mut cmd = Command::new("psql");
        cmd.args(["-XAtqw", "-v", "ON_ERROR_STOP=1", "-d", db.dsn.as_str()]);
        cmd
    };
    let setup="
        CREATE TEMP TABLE users(id bigint PRIMARY KEY, username text, name text, state text,
            user_type smallint, external boolean, confirmed_at timestamp, email text,
            preferred_language text, private_profile boolean, layout integer);
        CREATE TEMP TABLE user_details(user_id bigint, bio text, location text,
            website_url text, company text, job_title text, pronouns text, pronunciation text,
            linkedin text, twitter text, discord text, bluesky text, mastodon text, github text, orcid text);
        CREATE TEMP TABLE user_preferences(user_id bigint PRIMARY KEY, text_editor_type smallint NOT NULL,
            achievements_enabled boolean DEFAULT true NOT NULL);
        INSERT INTO users (id,username,name,state,user_type,external,preferred_language,private_profile,layout)
            SELECT n,'editor-'||n,'Editor '||n,'active',0,false,'en',false,
                   CASE n WHEN 1 THEN 0 WHEN 2 THEN 1 WHEN 4 THEN 99 END
            FROM generate_series(1,5) n;
        UPDATE users SET email=username||'@example.invalid' WHERE id IN (2,3);
        UPDATE users SET confirmed_at='2026-01-01' WHERE id=2;
        INSERT INTO user_preferences VALUES (3,2,true),(1,0,false),(2,1,true),(5,99,false);";
    let rows = checked(psql().args(["-c", setup, "-f", "scripts/export-accounts.sql"]));
    let snapshots = serde_json::Deserializer::from_slice(&rows)
        .into_iter::<Value>()
        .collect::<Result<Vec<_>, _>>()
        .unwrap();
    let expected = ["not_set", "plain_text_editor", "rich_text_editor"];
    assert_eq!(snapshots.len(), 5);
    assert_eq!(
        snapshots[0]["profile"]["appearance"],
        json!({"layout":"fixed"})
    );
    assert_eq!(
        snapshots[1]["profile"]["appearance"],
        json!({"layout":"fluid"})
    );
    for row in &snapshots[2..] {
        assert!(row["profile"].get("appearance").is_none());
    }
    for (row, editor) in snapshots.iter().zip(expected) {
        assert_eq!(row["profile"]["text_editor"], editor);
    }
    for (index, enabled) in [(0, false), (1, true), (2, true), (4, false)] {
        assert_eq!(snapshots[index]["profile"]["achievements_enabled"], enabled);
    }
    assert!(
        snapshots[3]["profile"]
            .get("achievements_enabled")
            .is_none()
    );
    for row in &snapshots[3..] {
        assert!(row["profile"].get("text_editor").is_none());
        assert_eq!(row["profile"].get("pronouns"), Some(&Value::Null));
    }
    for row in &snapshots {
        assert_eq!(row.get("verified_primary_email"), Some(&Value::Null));
    }
    let select = |vars: &[&str]| {
        let row =
            checked(
                psql()
                    .args(vars)
                    .args(["-c", setup, "-f", "scripts/export-accounts.sql"]),
            );
        serde_json::from_slice::<Value>(&row).unwrap()
    };
    assert_eq!(select(&["-v", "username=editor-2"]), snapshots[1]);
    assert_eq!(
        select(&["-v", "project_id=7", "-v", "username=editor-2"]),
        snapshots[1]
    );
    let mut verified = snapshots[1].clone();
    verified["verified_primary_email"] = json!("editor-2@example.invalid");
    assert_eq!(
        select(&[
            "-v",
            "username=editor-2",
            "-v",
            "include_verified_email=true"
        ]),
        verified
    );
    assert_eq!(
        select(&[
            "-v",
            "username=editor-3",
            "-v",
            "include_verified_email=true"
        ]),
        snapshots[2]
    );
    let snapshot = root.path().join("accounts.ndjson");
    fs::write(&snapshot, rows).unwrap();
    for _ in 0..2 {
        checked(
            db.forge()
                .args(["import-accounts", "--source-instance", "ce-lab", "--source"])
                .arg(&snapshot),
        );
        let result=checked(psql().args(["-c",
            "SELECT json_agg(profile_details->>'text_editor' ORDER BY username) FROM accounts WHERE username IN ('editor-1','editor-2','editor-3','editor-4','editor-5')"]));
        let stored: Value = serde_json::from_slice(&result).unwrap();
        assert_eq!(
            stored,
            json!([expected[0], expected[1], expected[2], null, null])
        );
        let flags=checked(psql().args(["-c",
            "SELECT json_agg(profile_details->'achievements_enabled' ORDER BY username) FROM accounts WHERE username IN ('editor-1','editor-2','editor-3','editor-4','editor-5')"]));
        assert_eq!(
            serde_json::from_slice::<Value>(&flags).unwrap(),
            json!([false, true, true, null, false])
        );
        let values = checked(psql().args([
            "-c",
            "SELECT json_agg(profile_details #>> '{appearance,layout}' ORDER BY username) FROM accounts WHERE username IN ('editor-1','editor-2','editor-3','editor-4','editor-5')",
        ]));
        assert_eq!(
            serde_json::from_slice::<Value>(&values).unwrap(),
            json!(["fixed", "fluid", null, null, null])
        );
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables"]
fn account_export_preserves_populated_profile_fields_on_import_and_replay() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let psql = || {
        let mut cmd = Command::new("psql");
        cmd.args(["-XAtqw", "-v", "ON_ERROR_STOP=1", "-d", db.dsn.as_str()]);
        cmd
    };
    // These source relations disappear before the target CLI connects.
    let setup = "
        CREATE TEMP TABLE users(id bigint, username text, name text, state text,
            user_type smallint, external boolean, confirmed_at timestamp, email text,
            preferred_language text, private_profile boolean, layout integer);
        CREATE TEMP TABLE user_details(user_id bigint, bio text, location text,
            website_url text, company text, job_title text, pronouns text, pronunciation text,
            linkedin text, twitter text, discord text, bluesky text, mastodon text, github text, orcid text);
        CREATE TEMP TABLE user_preferences(user_id bigint PRIMARY KEY, text_editor_type smallint NOT NULL,
            achievements_enabled boolean DEFAULT true NOT NULL);
        INSERT INTO user_preferences VALUES (41,2,false);
        INSERT INTO users VALUES
            (41,'profile-a','Example A','active',0,false,NULL,NULL,'en',false,NULL),
            (42,'profile-b','Example B','active',0,false,NULL,NULL,'en',false,1);
        INSERT INTO user_details VALUES
            (41,'Example bio','','','','',NULL,'Example pronunciation',
             'https://www.linkedin.com/in/synthetic-qa-fixture','@fixture','123456789012345678',
             'did:plc:abcdefghijklmnopqrstuvwx','@fixture@example.invalid','fixture-synthetic','0000-0000-0000-0001'),
            (42,'','','','','',NULL,NULL,'','','','','','','');";
    let rows = checked(psql().args(["-c", setup, "-f", "scripts/export-accounts.sql"]));
    let snapshot = root.path().join("accounts.ndjson");
    fs::write(&snapshot, &rows).unwrap();
    let users = serde_json::Deserializer::from_slice(&rows)
        .into_iter::<Value>()
        .collect::<Result<Vec<_>, _>>()
        .unwrap();
    assert_eq!(users.len(), 2);
    assert_eq!(users[1]["profile"].get("pronouns"), Some(&Value::Null));
    assert_eq!(users[0]["profile"]["achievements_enabled"], json!(false));
    assert!(users[1]["profile"].get("achievements_enabled").is_none());
    assert!(users[0]["profile"].get("appearance").is_none());
    assert_eq!(users[1]["profile"]["appearance"]["layout"], "fluid");
    let fields = [
        ("pronunciation", "Example pronunciation"),
        (
            "linkedin",
            "https://www.linkedin.com/in/synthetic-qa-fixture",
        ),
        ("twitter", "@fixture"),
        ("discord", "123456789012345678"),
        ("bluesky", "did:plc:abcdefghijklmnopqrstuvwx"),
        ("mastodon", "@fixture@example.invalid"),
        ("github", "fixture-synthetic"),
        ("orcid", "0000-0000-0000-0001"),
        ("text_editor", "rich_text_editor"),
    ];
    for (field, expected) in fields {
        assert_eq!(users[0]["profile"][field], expected, "{field}");
        assert!(users[1]["profile"].get(field).is_none(), "{field}");
    }
    for _ in 0..2 {
        checked(
            db.forge()
                .args(["import-accounts", "--source-instance", "ce-lab", "--source"])
                .arg(&snapshot),
        );
        let result=checked(psql().args(["-c",
            "SELECT json_agg(profile_details ORDER BY username) FROM accounts WHERE username IN ('profile-a','profile-b')"]));
        let stored: Vec<Value> = serde_json::from_slice(&result).unwrap();
        assert_eq!(stored.len(), 2);
        assert_eq!(stored[0]["bio"], "Example bio");
        assert_eq!(stored[0]["achievements_enabled"], json!(false));
        assert!(stored[1]["achievements_enabled"].is_null());
        assert!(stored[0].get("appearance").is_none());
        assert_eq!(stored[1]["appearance"]["layout"], "fluid");
        for (field, expected) in fields {
            assert_eq!(stored[0][field], expected, "{field}");
            assert!(stored[1][field].is_null(), "{field}");
        }
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn imports_account_snapshot_membership_and_restored_git_access() {
    let temp = tempfile::Builder::new()
        .prefix("forge-import-accounts-")
        .tempdir()
        .unwrap();
    let root = temp.path();
    let destination = root.join("destination");
    fs::create_dir(&destination).unwrap();
    let restored = root.join("restored");
    fs::create_dir(&restored).unwrap();
    let postgres = Postgres::start(&destination);
    let owner_token = String::from_utf8(checked(postgres.forge().args(["create-user", "owner"])))
        .unwrap()
        .trim()
        .to_owned();
    let alias_token = String::from_utf8(checked(
        postgres.forge().args(["create-user", "local-alias"]),
    ))
    .unwrap()
    .trim()
    .to_owned();
    let snapshot = root.join("accounts.ndjson");
    let explicit = root.join("existing.tsv");
    let members = root.join("project-members.ndjson");
    let mapping = root.join("users.tsv");
    fs::write(&explicit, "1008\tlocal-alias\n").unwrap();
    let account_id = 7;
    let username = "source-user";
    let next_id = account_id + 1000;
    let merge = |base: &Value, extra: Value| -> Value {
        let mut value = base.clone();
        let Value::Object(map) = &mut value else {
            unreachable!("expected an object")
        };
        if let Value::Object(fields) = extra {
            for (key, value) in fields {
                map.insert(key, value);
            }
        }
        value
    };
    let row = |id: i64, username: &str, name: &str, changes: Value| -> Value {
        merge(
            &json!({
                "id": id,
                "username": username,
                "name": name,
                "state": "active",
                "user_type": 0,
                "external": false,
                "verified_primary_email": null,
            }),
            changes,
        )
    };
    let source = row(account_id, username, "Source user", json!({}));
    let normal = vec![
        source.clone(),
        row(next_id + 1, "source.alias", "Source alias", json!({})),
        row(
            next_id + 2,
            "external-user",
            "External user",
            json!({"external": true}),
        ),
        row(
            next_id + 3,
            "blocked-user",
            "Blocked user",
            json!({"state": "blocked"}),
        ),
        row(
            next_id + 4,
            "project-bot",
            "Project bot",
            json!({"user_type": 6}),
        ),
    ];
    let write_snapshot = |accounts: &[Value]| {
        fs::write(
            &snapshot,
            accounts
                .iter()
                .map(|account| format!("{account}\n"))
                .collect::<String>(),
        )
        .unwrap();
    };
    let import = |db: &Postgres| {
        let mut command = db.forge();
        command.args(["import-accounts", "--source-instance", "ce-lab", "--source"]);
        command.arg(&snapshot).args(["--existing"]).arg(&explicit);
        command
    };
    let sql = |statement: &str| -> String {
        String::from_utf8(checked(Command::new("psql").args([
            "-XAtq",
            "-d",
            postgres.dsn.as_str(),
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            statement,
        ])))
        .unwrap()
        .trim()
        .to_owned()
    };
    let failed = |result: &std::process::Output, needle: &str| {
        assert!(!result.status.success());
        assert!(
            String::from_utf8_lossy(&result.stderr).contains(needle),
            "{}",
            String::from_utf8_lossy(&result.stderr)
        );
    };
    // A conflicting username rolls the whole batch back before any receipt.
    let mut collision = normal.clone();
    collision.push(row(next_id + 5, "owner", "Conflicting owner", json!({})));
    write_snapshot(&collision);
    failed(
        &import(&postgres).output().unwrap(),
        "conflicts with a local account",
    );
    assert_eq!(sql("SELECT count(*) FROM accounts"), "2");
    assert_eq!(sql("SELECT count(*) FROM gitlab_account_imports"), "0");
    // An invalid profile URL fails the same way.
    let mut invalid = normal.clone();
    invalid.push(row(
        next_id + 6,
        "invalid-profile",
        "Invalid website",
        json!({"profile": {"website_url": "javascript:invalid_fixture"}}),
    ));
    write_snapshot(&invalid);
    failed(
        &import(&postgres).output().unwrap(),
        "Website URL is not a valid URL",
    );
    assert_eq!(sql("SELECT count(*) FROM gitlab_account_imports"), "0");
    // Concurrent replays serialize and produce identical mappings.
    write_snapshot(&normal);
    let expected = format!(
        "{account_id}\t{username}\n1008\tlocal-alias\n1009\texternal-user\n1010\tblocked-user\n1011\tproject-bot\n"
    );
    let (first, second) = thread::scope(|pool| {
        let first = pool.spawn(|| import(&postgres).output().unwrap());
        let second = pool.spawn(|| import(&postgres).output().unwrap());
        (first.join().unwrap(), second.join().unwrap())
    });
    assert_eq!(String::from_utf8(first.stdout).unwrap(), expected);
    assert_eq!(String::from_utf8(second.stdout).unwrap(), expected);
    assert!(
        String::from_utf8_lossy(&first.stderr).contains("2 provisioned")
            != String::from_utf8_lossy(&second.stderr).contains("2 provisioned")
    );
    assert_eq!(sql("SELECT count(*) FROM accounts"), "6");
    assert_eq!(
        sql("SELECT string_agg(username,',' ORDER BY username) FROM accounts WHERE blocked"),
        "blocked-user,project-bot"
    );
    assert_eq!(
        sql("SELECT external IS TRUE FROM accounts WHERE username='external-user'"),
        "t"
    );
    assert_eq!(
        sql("SELECT count(*) FROM accounts WHERE password_hash IS NOT NULL OR instance_admin"),
        "0"
    );
    fs::write(&mapping, expected.as_bytes()).unwrap();
    // A renamed source account keeps its existing identity mapping.
    let changed = merge(&source, json!({"name": "Later source name"}));
    let mut changed_snapshot = vec![changed];
    changed_snapshot.extend(normal.iter().skip(1).cloned());
    write_snapshot(&changed_snapshot);
    let result = import(&postgres).output().unwrap();
    assert!(result.status.success());
    assert_eq!(String::from_utf8(result.stdout).unwrap(), expected);
    // Refuse to remap a previously imported identity to another local account.
    fs::write(
        &explicit,
        format!("{account_id}\towner\n1008\tlocal-alias\n"),
    )
    .unwrap();
    failed(
        &import(&postgres).output().unwrap(),
        "cannot reassign source account",
    );
    fs::write(&explicit, "1008\tlocal-alias\n").unwrap();
    assert_eq!(sql("SELECT count(*) FROM gitlab_account_imports"), "5");
    // The operator provisions credentials separately after the accounts are associated.
    let token = String::from_utf8(checked(postgres.forge().args(["rotate-token", username])))
        .unwrap()
        .trim()
        .to_owned();
    let (app, base) = serve(postgres.forge(), &destination);
    let owner = GitAccount::with_token(&destination, &base, "owner", &owner_token);
    let owner_api = Api::new(&base, &owner);
    let alias = GitAccount::with_token(&destination, &base, "local-alias", &alias_token);
    let alias_api = Api::new(&base, &alias);
    let source_account = GitAccount::with_token(&destination, &base, username, &token);
    let source_api = Api::new(&base, &source_account);
    // The snapshot carried no email and no private fields: the account's own
    // view must omit them, and so must another user's view. A forbidden field
    // counts as leaked even when it comes back as JSON null.
    let verify_profile = |self_api: Api<'_>, reader_api: Api<'_>| {
        let me = self_api.get("/api/v4/user");
        assert_eq!(me["name"], json!("Source user"));
        assert_eq!(me["username"], json!(username));
        assert!(
            me.get("email").is_none(),
            "the imported account exposes email: {me}"
        );
        let profile = reader_api.get(&format!("/api/v4/users/{}", me["id"].as_i64().unwrap()));
        for field in ["email", "preferred_language", "private_profile"] {
            assert!(
                profile.get(field).is_none(),
                "another user's view exposes {field}: {profile}"
            );
        }
    };
    alias_api.get("/api/v4/user");
    verify_profile(source_api, owner_api);
    let project = owner_api.post(
        "/api/v4/projects",
        json!({"name": "identity-test", "initialize_with_readme": true}),
    );
    assert_eq!(project["default_branch"], json!("main"));
    let origin = format!("{base}/owner/identity-test.git");
    assert!(
        !source_account
            .git(root)
            .args(["ls-remote", origin.as_str()])
            .output()
            .unwrap()
            .status
            .success()
    );
    fs::write(
        &members,
        format!(
            "{}\n",
            json!({"id": 482, "source_type": "Project", "source_id": 20,
                   "user_id": account_id, "access_level": 20})
        ),
    )
    .unwrap();
    let mut import_members = postgres.forge();
    import_members.args([
        "import-project-members",
        "--owner",
        "owner",
        "--name",
        "identity-test",
        "--source-project",
        "20",
        "--source",
    ]);
    import_members.arg(&members).args(["--users"]).arg(&mapping);
    checked(&mut import_members);
    let tip = String::from_utf8(checked(source_account.git(root).args([
        "ls-remote",
        origin.as_str(),
        "refs/heads/main",
    ])))
    .unwrap()
    .split_whitespace()
    .next()
    .unwrap()
    .to_owned();
    drop(app);
    let backup_dir = root.join("backup");
    let mut backup = postgres.forge();
    backup
        .args(["backup", "--repos"])
        .arg(destination.join("repos"))
        .arg("--destination")
        .arg(&backup_dir);
    checked(&mut backup);
    let restored_db = Postgres::start(&restored);
    let mut restore = restored_db.forge();
    restore
        .args(["restore", "--source"])
        .arg(&backup_dir)
        .arg("--repos")
        .arg(restored.join("repos"));
    checked(&mut restore);
    let result = import(&restored_db).output().unwrap();
    assert!(result.status.success());
    assert_eq!(String::from_utf8(result.stdout).unwrap(), expected);
    let (_app, base2) = serve(restored_db.forge(), &restored);
    let restored_source = GitAccount::with_token(&restored, &base2, username, &token);
    let restored_api = Api::new(&base2, &restored_source);
    verify_profile(restored_api, Api::new(&base2, &owner));
    let recovered_origin = format!("{base2}/owner/identity-test.git");
    let recovered = String::from_utf8(checked(restored_source.git(&restored).args([
        "ls-remote",
        recovered_origin.as_str(),
        "refs/heads/main",
    ])))
    .unwrap()
    .split_whitespace()
    .next()
    .unwrap()
    .to_owned();
    assert_eq!(recovered, tip);
    if let Some(snapshot) = std::env::var_os("FORGE_TEST_CE_IMPORT") {
        drop(_app);
        drop(restored_db);
        drop(postgres);
        ce::verify(std::path::Path::new(&snapshot));
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables"]
fn equal_source_ids_of_two_instances_stay_distinct() {
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();
    let postgres = Postgres::start(root);
    let import = |instance: &str, username: &str| {
        let snapshot = root.join(format!("{username}.ndjson"));
        let account = json!({"id": 7, "username": username, "name": username, "state": "active"});
        fs::write(&snapshot, format!("{account}\n")).unwrap();
        let mut command = postgres.forge();
        command
            .args(["import-accounts", "--source-instance", instance, "--source"])
            .arg(&snapshot);
        String::from_utf8(checked(&mut command)).unwrap()
    };
    // The second pass replays both receipts.
    for _ in 0..2 {
        assert_eq!(import("ce-lab", "first-user"), "7\tfirst-user\n");
        assert_eq!(import("ce.lab_2", "second-user"), "7\tsecond-user\n");
    }
}
