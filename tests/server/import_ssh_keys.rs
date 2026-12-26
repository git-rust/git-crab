use crate::{Api, GitAccount, Postgres, checked, serve_with_args};
use chrono::{DateTime, Utc};
use serde_json::{Value, json};
use std::{
    fs,
    path::{Path, PathBuf},
    process::{Command, Output},
    thread,
};

#[test]
#[ignore = "requires local PostgreSQL executables, Git, curl and OpenSSH"]
fn restores_imported_keys_and_enforces_usage_expiry_and_revocation_after_restore() {
    let temp = tempfile::Builder::new()
        .prefix("forge-key-import-")
        .tempdir()
        .unwrap();
    let root = temp.path();
    let live = root.join("live");
    fs::create_dir(&live).unwrap();
    let restored = root.join("restored");
    fs::create_dir(&restored).unwrap();
    let postgres = Postgres::start(&live);
    let snapshot = root.join("keys.ndjson");
    let accounts = root.join("accounts.ndjson");
    let write = |path: &Path, rows: &[Value]| {
        fs::write(
            path,
            rows.iter()
                .map(|row| format!("{row}\n"))
                .collect::<String>(),
        )
        .unwrap();
    };
    // The upstream export fixtures are synthesized here; only the export
    // format they encode is under test.
    let key = |name: &str| -> (PathBuf, String, String) {
        let path = root.join(format!("fixture-{name}"));
        checked(
            Command::new("ssh-keygen")
                .args(["-q", "-t", "ed25519", "-N", "", "-f"])
                .arg(&path),
        );
        let public = fs::read_to_string(path.with_extension("pub")).unwrap();
        let fingerprint = String::from_utf8(checked(
            Command::new("ssh-keygen")
                .args(["-E", "sha256", "-lf"])
                .arg(path.with_extension("pub")),
        ))
        .unwrap();
        let fingerprint = fingerprint
            .split_whitespace()
            .nth(1)
            .unwrap()
            .trim_start_matches("SHA256:")
            .trim_end_matches('=')
            .to_owned();
        (path, public, fingerprint)
    };
    let (auth_key, auth_public, auth_fingerprint) = key("auth");
    let (signing_key, signing_public, signing_fingerprint) = key("signing");
    let (expired_key, expired_public, expired_fingerprint) = key("expired");
    let row = |id: i64, title: &str, public: &str, fingerprint: &str, usage: i16, expires: &str| {
        json!({"id": id, "user_id": 7, "state": "active", "title": title, "key": public,
               "fingerprint_sha256": fingerprint, "usage_type": usage,
               "created_at": "2023-01-02T03:04:05Z", "expires_at": expires,
               "isolated_organization": false})
    };
    let auth_row = row(
        1,
        "Auth CE key",
        &auth_public,
        &auth_fingerprint,
        1,
        "2999-01-01T00:00:00Z",
    );
    let signing_row = row(
        2,
        "Signing CE key",
        &signing_public,
        &signing_fingerprint,
        2,
        "2999-01-01T00:00:00Z",
    );
    let mut expired_row = auth_row.clone();
    expired_row["id"] = json!(101);
    expired_row["title"] = json!("Previously expired CE key");
    expired_row["key"] = json!(expired_public);
    expired_row["fingerprint_sha256"] = json!(expired_fingerprint);
    expired_row["expires_at"] = json!("2000-01-01T00:00:00Z");
    let mut deploy_row = auth_row.clone();
    deploy_row["id"] = json!(102);
    deploy_row["type"] = json!("DeployKey");
    deploy_row["key"] = Value::Null;
    let mut isolated_row = auth_row.clone();
    isolated_row["id"] = json!(103);
    isolated_row["isolated_organization"] = json!(true);
    let mut blocked_row = auth_row.clone();
    blocked_row["id"] = json!(104);
    blocked_row["state"] = json!("blocked");
    let import = |db: &Postgres| {
        let mut command = db.forge();
        command
            .args(["import-ssh-keys", "--source-instance", "ce-lab", "--source"])
            .arg(&snapshot);
        command
    };
    let sql = |db: &Postgres, query: &str| -> String {
        let mut psql = Command::new("psql");
        psql.args(["-XAtq", db.dsn.as_str(), "-c", query]);
        String::from_utf8(checked(&mut psql))
            .unwrap()
            .trim()
            .to_owned()
    };
    // Keys cannot be imported before the accounts they belong to.
    write(&snapshot, &[auth_row.clone(), signing_row.clone()]);
    assert!(!import(&postgres).output().unwrap().status.success());
    assert_eq!(sql(&postgres, "SELECT count(*) FROM ssh_keys"), "0");
    write(
        &accounts,
        &[json!({"id": 7, "username": "keyowner", "state": "active", "user_type": 0})],
    );
    let mut import_accounts = postgres.forge();
    import_accounts
        .args(["import-accounts", "--source-instance", "ce-lab", "--source"])
        .arg(&accounts);
    checked(&mut import_accounts);
    let token = String::from_utf8(checked(postgres.forge().args(["rotate-token", "keyowner"])))
        .unwrap()
        .trim()
        .to_owned();
    // One bad fingerprint rejects the whole snapshot.
    let mut wrong = signing_row.clone();
    wrong["fingerprint_sha256"] = json!("incorrect");
    write(&snapshot, &[auth_row.clone(), wrong]);
    assert!(!import(&postgres).output().unwrap().status.success());
    assert_eq!(sql(&postgres, "SELECT count(*) FROM ssh_keys"), "0");
    write(
        &snapshot,
        &[
            auth_row.clone(),
            signing_row.clone(),
            expired_row.clone(),
            deploy_row,
            isolated_row,
            blocked_row,
        ],
    );
    let reports = thread::scope(|pool| {
        let attempt = || import(&postgres).output().unwrap();
        [pool.spawn(attempt), pool.spawn(attempt)].map(|handle| handle.join().unwrap())
    });
    let imported = reports
        .iter()
        .filter(|report| String::from_utf8_lossy(&report.stderr).contains("3 imported"))
        .count();
    assert_eq!(imported, 1);
    for report in &reports {
        let stderr = String::from_utf8_lossy(&report.stderr);
        assert!(stderr.contains("3 restricted"), "{stderr}");
    }
    assert_eq!(sql(&postgres, "SELECT count(*) FROM ssh_keys"), "3");
    assert_eq!(
        sql(&postgres, "SELECT count(*) FROM gitlab_ssh_key_imports"),
        "3"
    );
    let (_app, base) = serve_with_args(postgres.forge(), &live, &["--ssh-listen", "127.0.0.1:0"]);
    let owner = GitAccount::create(&postgres, &live, &base, "owner");
    let api = Api::new(&base, &owner);
    let credentials = GitAccount::with_token(&live, &base, "keyowner", &token);
    let project = api.post(
        "/api/v4/projects",
        json!({"name": "key-migration", "visibility": "private",
               "initialize_with_readme": true}),
    );
    let remote = project["ssh_url_to_repo"].as_str().unwrap().to_owned();
    let pin = |dir: &Path| {
        let public = String::from_utf8(checked(
            Command::new("ssh-keygen")
                .args(["-y", "-f"])
                .arg(dir.join("repos/.forge-ssh-host-key")),
        ))
        .unwrap();
        fs::write(root.join("known-hosts"), format!("forge-test {public}")).unwrap();
    };
    pin(&live);
    let ls_remote = |key: &Path, remote: &str| -> Output {
        Command::new("git")
            .env("FORGE_TEST_SSH_KEY", key)
            .env("FORGE_TEST_KNOWN_HOSTS", root.join("known-hosts"))
            .env("GIT_SSH_VARIANT", "ssh")
            .env(
                "GIT_SSH_COMMAND",
                r#"ssh -F /dev/null -i "$FORGE_TEST_SSH_KEY" -o IdentitiesOnly=yes -o BatchMode=yes -o HostKeyAlias=forge-test -o StrictHostKeyChecking=yes -o GlobalKnownHostsFile=/dev/null -o UserKnownHostsFile="$FORGE_TEST_KNOWN_HOSTS" -o ConnectTimeout=5"#,
            )
            .args(["ls-remote", "--heads", remote])
            .output()
            .unwrap()
    };
    // Without membership the imported key cannot read the project.
    assert!(!ls_remote(&auth_key, &remote).status.success());
    let user = Api::new(&base, &credentials).get("/api/v4/user");
    let user_id = user["id"].as_i64().unwrap();
    api.expect(
        "POST",
        &format!("/api/v4/projects/{}/members", project["id"]),
        Some(json!({"user_id": user_id, "access_level": 20})),
        201,
    );
    let listing = ls_remote(&auth_key, &remote);
    assert!(listing.status.success());
    assert!(String::from_utf8_lossy(&listing.stdout).contains("refs/heads/"));
    // Signing-only and expired keys never authenticate, even for a member.
    assert!(!ls_remote(&signing_key, &remote).status.success());
    assert!(!ls_remote(&expired_key, &remote).status.success());
    let native = Api::new(&base, &credentials).get("/api/ssh-keys");
    let listed = Api::new(&base, &credentials)
        .get("/api/v4/user/keys")
        .as_array()
        .unwrap()
        .clone();
    let time = |value: &Value| -> DateTime<Utc> {
        DateTime::parse_from_rfc3339(value.as_str().unwrap())
            .unwrap()
            .with_timezone(&Utc)
    };
    for (exported, usage) in [(&auth_row, "auth"), (&signing_row, "signing")] {
        let listed = listed
            .iter()
            .find(|key| key["title"] == exported["title"])
            .unwrap();
        assert_eq!(listed["usage_type"], json!(usage));
        assert!(listed.get("fingerprint").is_none());
        let detail =
            Api::new(&base, &credentials).get(&format!("/api/v4/user/keys/{}", listed["id"]));
        assert_eq!(detail, *listed);
        let original = native
            .as_array()
            .unwrap()
            .iter()
            .find(|key| key["title"] == exported["title"])
            .unwrap();
        assert_eq!(
            original["fingerprint"],
            json!(format!(
                "SHA256:{}",
                exported["fingerprint_sha256"].as_str().unwrap()
            ))
        );
        assert_eq!(
            listed["key"],
            json!(
                exported["key"]
                    .as_str()
                    .unwrap()
                    .split_whitespace()
                    .take(2)
                    .collect::<Vec<_>>()
                    .join(" ")
            )
        );
        assert_eq!(time(&listed["expires_at"]), time(&exported["expires_at"]));
        assert_eq!(time(&listed["created_at"]), time(&exported["created_at"]));
    }
    let key_id = listed
        .iter()
        .find(|key| key["title"] == json!("Auth CE key"))
        .unwrap()["id"]
        .as_i64()
        .unwrap();
    Api::new(&base, &credentials).expect(
        "DELETE",
        &format!("/api/v4/user/keys/{key_id}"),
        None,
        204,
    );
    let output = import(&postgres).output().unwrap();
    assert!(String::from_utf8_lossy(&output.stderr).contains("1 kept removed"));
    assert!(!ls_remote(&auth_key, &remote).status.success());
    drop(_app);
    let backup = root.join("backup");
    let mut backup_command = postgres.forge();
    backup_command
        .args(["backup", "--repos"])
        .arg(live.join("repos"))
        .args(["--destination"])
        .arg(&backup);
    checked(&mut backup_command);
    let restored_db = Postgres::start(&restored);
    let mut restore = restored_db.forge();
    restore
        .args(["restore", "--source"])
        .arg(&backup)
        .args(["--repos"])
        .arg(restored.join("repos"));
    checked(&mut restore);
    let output = import(&restored_db).output().unwrap();
    assert!(String::from_utf8_lossy(&output.stderr).contains("1 kept removed"));
    let (_restored_app, restored_base) = serve_with_args(
        restored_db.forge(),
        &restored,
        &["--ssh-listen", "127.0.0.1:0"],
    );
    pin(&restored);
    let restored_api = Api::new(&restored_base, &credentials);
    let visible = restored_api.get("/api/v4/projects/owner%2Fkey-migration");
    assert!(
        !ls_remote(&auth_key, visible["ssh_url_to_repo"].as_str().unwrap())
            .status
            .success()
    );
    assert_eq!(
        restored_api
            .get("/api/v4/user/keys")
            .as_array()
            .unwrap()
            .len(),
        2
    );
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables, Git, curl and OpenSSH"]
async fn upgrades_fingerprint_only_keys_and_preserves_the_v4_shape() {
    use crate::deploy_keys::{git_ssh, keypair, ssh_config_for};
    use sqlx::{Connection, PgConnection};

    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();
    let db = Postgres::start(root);
    let mut conn = PgConnection::connect(db.dsn.as_str()).await.unwrap();
    let mut older = gitcrab_schema::migrator();
    older.migrations.to_mut().retain(|m| m.version < 48);
    older.run(&mut conn).await.unwrap();
    let version: i64 =
        sqlx::query_scalar("SELECT max(version) FROM _sqlx_migrations WHERE success")
            .fetch_one(&mut conn)
            .await
            .unwrap();
    assert_eq!(version, 47);

    // Before 0048 only the UUID, account, title and OpenSSH fingerprint were stored.
    let (private, public) = keypair(root, "legacy");
    let info = checked(
        Command::new("ssh-keygen")
            .args(["-E", "sha256", "-lf"])
            .arg(private.with_extension("pub")),
    );
    let fingerprint = std::str::from_utf8(&info)
        .unwrap()
        .split_whitespace()
        .nth(1)
        .unwrap();
    sqlx::query(
        "INSERT INTO accounts(username, token_digest) VALUES('owner', sha256('owner'::bytea))",
    )
    .execute(&mut conn)
    .await
    .unwrap();
    let uuid: String = sqlx::query_scalar(
        "INSERT INTO ssh_keys(id, username, title, fingerprint)
         VALUES(gen_random_uuid(), 'owner', 'Legacy', $1) RETURNING id::text",
    )
    .bind(fingerprint)
    .fetch_one(&mut conn)
    .await
    .unwrap();

    // Use a normal write command to run the remaining migrations.
    let token = checked(db.forge().args(["rotate-token", "owner"]));
    let id: i64 = sqlx::query_scalar(
        "SELECT api_id FROM ssh_keys WHERE id::text=$1 AND username='owner' AND fingerprint=$2
         AND public_key IS NULL AND created_at IS NULL AND last_used_at IS NULL
         AND expires_at IS NULL AND usage_type='auth_and_signing'",
    )
    .bind(&uuid)
    .bind(fingerprint)
    .fetch_one(&mut conn)
    .await
    .unwrap();
    drop(conn);
    let (_app, base) = serve_with_args(db.forge(), root, &["--ssh-listen", "127.0.0.1:0"]);
    let token = std::str::from_utf8(&token).unwrap().trim();
    let owner = GitAccount::with_token(root, &base, "owner", token);
    let api = Api::new(&base, &owner);
    let keys = "/api/v4/user/keys";
    let path = format!("{keys}/{id}");
    let mut expected = json!({
        "id": id, "title": "Legacy", "key": null, "created_at": null,
        "last_used_at": null, "expires_at": null, "usage_type": "auth_and_signing"
    });
    assert_eq!(api.get(keys), json!([expected]));
    assert_eq!(api.get(&path), expected);
    let native = api.get("/api/ssh-keys");
    assert_eq!(native[0]["id"], uuid);
    assert_eq!(native[0]["fingerprint"], fingerprint);
    assert!(native[0]["public_key"].is_null());

    let project = api.post(
        "/api/v4/projects",
        json!({"name": "legacy", "visibility": "private", "initialize_with_readme": true}),
    );
    let host = checked(
        Command::new("ssh-keygen")
            .args(["-y", "-f"])
            .arg(root.join("repos/.forge-ssh-host-key")),
    );
    let known_hosts = root.join("known_hosts");
    fs::write(
        &known_hosts,
        [b"forge-deploy-test ".as_slice(), &host].concat(),
    )
    .unwrap();
    let config = ssh_config_for(&known_hosts, &private);
    let heads = checked(git_ssh(root, &config).args([
        "ls-remote",
        "--heads",
        project["ssh_url_to_repo"].as_str().unwrap(),
    ]));
    assert!(std::str::from_utf8(&heads).unwrap().contains("refs/heads/"));

    // A verified SSH login recovers the material but cannot recover the creation time.
    let material = |key: &str| key.split_whitespace().take(2).collect::<Vec<_>>().join(" ");
    let used = api.get(&path);
    DateTime::parse_from_rfc3339(used["last_used_at"].as_str().unwrap()).unwrap();
    expected["key"] = json!(material(&public));
    expected["last_used_at"] = used["last_used_at"].clone();
    assert_eq!(used, expected);
    assert_eq!(api.get("/api/ssh-keys")[0]["id"], uuid);

    let (_, fresh) = keypair(root, "fresh");
    let created = api.post(keys, json!({"title":"Fresh", "key":fresh}));
    let fresh_id = created["id"].as_i64().unwrap();
    assert_ne!(fresh_id, id);
    DateTime::parse_from_rfc3339(created["created_at"].as_str().unwrap()).unwrap();
    assert_eq!(
        created,
        json!({
            "id": fresh_id, "title": "Fresh", "key": material(&fresh), "created_at": created["created_at"],
            "last_used_at": null, "expires_at": null, "usage_type": "auth_and_signing"
        })
    );
    assert_eq!(api.get(&format!("{keys}/{fresh_id}")), created);
    assert_eq!(api.get(keys), json!([expected, created]));
}
