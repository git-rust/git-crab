use crate::{Api, GitAccount, Postgres, checked, serve};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeMap,
    fs,
    os::unix::fs::{MetadataExt, PermissionsExt},
    path::{Path, PathBuf},
    process::Command,
};

#[test]
#[ignore = "requires local PostgreSQL executables"]
fn backup_rejects_a_modified_migration_before_creating_the_destination() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    let repos = root.path().join("repos");
    let destination = root.path().join("snapshot");
    fs::create_dir(&repos)?;
    checked(db.forge().args(["create-user", "owner"]));
    let changed = checked(Command::new("psql").args([
        "-XAtq",
        db.dsn.as_str(),
        "-c",
        "UPDATE _sqlx_migrations SET checksum=set_byte(checksum,0,get_byte(checksum,0) # 1)
         WHERE version=401 RETURNING version",
    ]));
    assert_eq!(changed, b"401\n");

    for _ in 0..2 {
        let output = db
            .forge()
            .args(["backup", "--repos"])
            .arg(&repos)
            .arg("--destination")
            .arg(&destination)
            .output()?;
        let error = String::from_utf8_lossy(&output.stderr);
        assert!(!output.status.success(), "accepted a changed checksum");
        assert!(
            error.contains("migration 401 on the target database differs"),
            "{error}"
        );
        assert!(!destination.try_exists()?);
    }
    Ok(())
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn verifies_snapshots_offline_and_restores_identical_history_after_rejections() {
    let temp = tempfile::Builder::new()
        .prefix("forge-verify-backup-")
        .tempdir()
        .unwrap();
    let root = temp.path();
    let live = root.join("live");
    fs::create_dir(&live).unwrap();
    let restored = root.join("restored");
    fs::create_dir(&restored).unwrap();
    // A snapshot name that starts with a hyphen must survive relative --source=... too.
    let snapshot = root.join("-2026-snapshot");
    let state = |root: &Path| -> BTreeMap<PathBuf, (u64, u64, u64, u32)> {
        let mut rows = BTreeMap::new();
        let mut stack = vec![root.to_path_buf()];
        while let Some(dir) = stack.pop() {
            for entry in fs::read_dir(&dir).unwrap() {
                let entry = entry.unwrap();
                let path = entry.path();
                let meta = entry.metadata().unwrap();
                if meta.is_dir() {
                    stack.push(path.clone());
                }
                rows.insert(
                    path.strip_prefix(root).unwrap().to_path_buf(),
                    (
                        meta.len(),
                        meta.mtime() as u64,
                        meta.mtime_nsec() as u64,
                        meta.permissions().mode(),
                    ),
                );
            }
        }
        rows
    };
    let verify = |source: &Path, deep: bool| -> Value {
        let mut command = Command::new(env!("CARGO_BIN_EXE_forge-server"));
        command.args(["verify-backup", "--source"]).arg(source);
        if deep {
            command.arg("--git-fsck");
        }
        serde_json::from_slice(&checked(&mut command)).unwrap()
    };
    let verify_fails = |source: &Path, deep: bool, needle: &str| {
        let mut command = Command::new(env!("CARGO_BIN_EXE_forge-server"));
        command.args(["verify-backup", "--source"]).arg(source);
        if deep {
            command.arg("--git-fsck");
        }
        let output = command.output().unwrap();
        assert!(!output.status.success(), "verify unexpectedly succeeded");
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(
            stderr.contains(needle),
            "missing {needle:?} in stderr: {stderr}"
        );
    };
    let owner_token;
    let project_id;
    let oid;
    {
        let postgres = Postgres::start(&live);
        let (app, base) =
            crate::serve_with_args(postgres.forge(), &live, &["--ssh-listen", "127.0.0.1:0"]);
        owner_token = String::from_utf8(checked(postgres.forge().args(["create-user", "owner"])))
            .unwrap()
            .trim()
            .to_owned();
        let account = GitAccount::with_token(&live, &base, "owner", &owner_token);
        let project = Api::new(&base, &account).post(
            "/api/v4/projects",
            json!({"name": "project", "initialize_with_readme": true}),
        );
        project_id = project["id"].as_i64().unwrap();
        oid = String::from_utf8(checked(account.git(root).args([
            "ls-remote",
            project["http_url_to_repo"].as_str().unwrap(),
            "HEAD",
        ])))
        .unwrap()
        .split_whitespace()
        .next()
        .unwrap()
        .to_owned();
        drop(app);
        let backup = |destination: &Path| {
            let mut command = postgres.forge();
            command
                .args(["backup", "--repos"])
                .arg(live.join("repos"))
                .args(["--destination"])
                .arg(destination);
            checked(&mut command);
        };
        backup(&snapshot);
        let before = state(&snapshot);
        let report = verify(&snapshot, true);
        assert_eq!(report["repositories"], json!(1));
        assert_eq!(report["git_fsck"], json!(true));
        assert_eq!(report["version"], json!(1));
        assert_eq!(report["ssh_host_key"], json!(true));
        let latest = gitcrab_schema::migrator()
            .iter()
            .filter(|m| m.migration_type.is_up_migration())
            .map(|m| m.version)
            .max();
        assert!(latest.is_some_and(|version| version >= 404));
        assert_eq!(report["database_schema"].as_i64(), latest);
        assert_eq!(report["pending_reviews"], json!(0));
        assert_eq!(state(&snapshot), before);
        // A readable snapshot can still contain a repository that was already damaged on disk.
        let bare = fs::read_dir(live.join("repos"))
            .unwrap()
            .map(|entry| entry.unwrap().path())
            .find(|path| path.extension().is_some_and(|ext| ext == "git"))
            .unwrap();
        fs::write(
            bare.join("refs/heads/incomplete"),
            format!("{}\n", "f".repeat(40)),
        )
        .unwrap();
        let broken = root.join("broken-git");
        backup(&broken);
        assert_eq!(verify(&broken, false)["repositories"], json!(1));
        verify_fails(&broken, true, "Git integrity check failed");
    }
    let manifest = snapshot.join("manifest.json");
    let original = fs::read(&manifest).unwrap();
    let metadata: Value = serde_json::from_slice(&original).unwrap();
    let restored_db = Postgres::start(&restored);
    let destination = restored.join("repos");
    let restore = || {
        let mut command = restored_db.forge();
        command
            .args(["restore", "--source"])
            .arg(&snapshot)
            .args(["--repos"])
            .arg(&destination);
        command.output().unwrap()
    };
    let rejected = || {
        let output = restore();
        assert!(
            !output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        assert!(!destination.exists());
        assert!(
            fs::read_dir(&restored)
                .unwrap()
                .filter_map(Result::ok)
                .all(|entry| !entry
                    .file_name()
                    .to_string_lossy()
                    .starts_with(".forge-restore-"))
        );
        let mut psql = Command::new("psql");
        psql.args([
            "-XAtq",
            restored_db.dsn.as_str(),
            "-c",
            "SELECT count(*) FROM pg_tables WHERE schemaname='public'",
        ]);
        assert_eq!(String::from_utf8(checked(&mut psql)).unwrap().trim(), "0");
        String::from_utf8_lossy(&output.stderr).into_owned()
    };
    let mut tampered = metadata.clone();
    for (schema, reason) in [
        (json!(400), "unsupported snapshot database schema 400"),
        (Value::Null, "missing snapshot database schema"),
    ] {
        if schema.is_null() {
            tampered
                .as_object_mut()
                .expect("snapshot manifest")
                .remove("database_schema");
        } else {
            tampered["database_schema"] = schema.clone();
        }
        fs::write(&manifest, tampered.to_string()).expect("write legacy manifest");
        assert_eq!(
            verify(&snapshot, false).get("database_schema"),
            Some(&schema)
        );
        for _ in 0..2 {
            let error = rejected();
            assert!(error.contains(reason), "expected {reason:?} in {error:?}");
        }
    }
    tampered["database_schema"] = json!(9999999);
    fs::write(&manifest, tampered.to_string()).unwrap();
    assert!(rejected().contains("needs a newer GitCrab server"));
    let mut repositories = metadata["repositories"].as_array().unwrap().to_vec();
    let doubled = repositories.clone();
    repositories.extend(doubled);
    tampered = metadata.clone();
    tampered["repositories"] = json!(repositories);
    fs::write(&manifest, tampered.to_string()).unwrap();
    verify_fails(&snapshot, false, "duplicate");
    rejected();
    fs::write(&manifest, &original).unwrap();
    let unlisted = snapshot.join("repositories").join("extra");
    fs::create_dir(&unlisted).unwrap();
    verify_fails(&snapshot, false, "unlisted");
    rejected();
    fs::remove_dir(&unlisted).unwrap();
    let repo = fs::read_dir(snapshot.join("repositories"))
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .next()
        .unwrap();
    let head = repo.join("HEAD");
    let previous = fs::read(&head).unwrap();
    fs::write(&head, [&previous[..], b"changed"].concat()).unwrap();
    verify_fails(&snapshot, false, "checksum mismatch");
    rejected();
    fs::write(&head, previous).unwrap();
    let key = snapshot.join("ssh-host-key");
    let held_key = root.join("held-key");
    fs::rename(&key, &held_key).unwrap();
    std::os::unix::fs::symlink(&held_key, &key).unwrap();
    verify_fails(&snapshot, false, "expected a regular ssh-host-key");
    rejected();
    fs::remove_file(&key).unwrap();
    fs::rename(&held_key, &key).unwrap();
    let dump = snapshot.join("database.dump");
    let held_dump = root.join("held-dump");
    fs::rename(&dump, &held_dump).unwrap();
    fs::write(&dump, b"incomplete custom dump").unwrap();
    tampered = metadata.clone();
    tampered["database_sha256"] = json!(format!("{:x}", Sha256::digest(fs::read(&dump).unwrap())));
    fs::write(&manifest, tampered.to_string()).unwrap();
    verify_fails(&snapshot, false, "PostgreSQL archive");
    rejected();
    fs::remove_file(&dump).unwrap();
    fs::rename(&held_dump, &dump).unwrap();
    fs::write(&manifest, &original).unwrap();
    fs::create_dir(&destination).unwrap();
    let sentinel = destination.join("keep");
    fs::write(&sentinel, "existing data").unwrap();
    assert!(!restore().status.success());
    assert_eq!(fs::read_to_string(&sentinel).unwrap(), "existing data");
    fs::remove_file(&sentinel).unwrap();
    fs::remove_dir(&destination).unwrap();
    verify(&snapshot, true);
    let name = snapshot.file_name().unwrap().to_string_lossy();
    let mut restore_command = restored_db.forge();
    restore_command
        .current_dir(root)
        .arg("restore")
        .arg(format!("--source={name}"))
        .args(["--repos"])
        .arg(&destination);
    checked(&mut restore_command);
    let mode = fs::metadata(&destination).unwrap().permissions().mode();
    assert_eq!(mode & 0o777, 0o700);
    let (restored_app, restored_base) = serve(restored_db.forge(), &restored);
    let account = GitAccount::with_token(&restored, &restored_base, "owner", &owner_token);
    let current = Api::new(&restored_base, &account).get(&format!("/api/v4/projects/{project_id}"));
    let remote = String::from_utf8(checked(account.git(root).args([
        "ls-remote",
        current["http_url_to_repo"].as_str().unwrap(),
        "HEAD",
    ])))
    .unwrap()
    .split_whitespace()
    .next()
    .unwrap()
    .to_owned();
    assert_eq!(remote, oid);

    drop(restored_app);
    checked(Command::new("psql").args([
        "-XAtq",
        restored_db.dsn.as_str(),
        "-c",
        "DROP TABLE public.ci_variable_key_state",
    ]));
    let incomplete = root.join("missing-key-state");
    for _ in 0..2 {
        let output = restored_db
            .forge()
            .args(["backup", "--repos"])
            .arg(&destination)
            .arg("--destination")
            .arg(&incomplete)
            .output()
            .expect("run backup on the restored copy");
        let error = String::from_utf8_lossy(&output.stderr);
        assert!(!output.status.success(), "accepted a missing CI key table");
        assert!(error.contains("ci_variable_key_state"), "{error}");
        assert!(!incomplete.exists());
    }
}
