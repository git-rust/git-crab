use super::*;
use crate::request;
use std::os::unix::fs::PermissionsExt;

const SECRET: &str = "0123456789abcdef0123456789abcdef";
const DATA: &[u8] = b"snapshot";
const REVIEW: [&str; 2] = [
    "--accept-finding",
    "records_need_action:alice/demo:pipeline_schedules",
];

fn fixture(root: &Path) -> Source {
    files_fixture(root, false, None)
}

fn files_fixture(root: &Path, rename: bool, frozen_digest: Option<String>) -> Source {
    Source::create_with(
        root,
        |snapshot| {
            let p = snapshot.join("projects/42");
            let commit = checked(
                Command::new("git")
                    .arg("-C")
                    .arg(root.join("work"))
                    .args(["rev-parse", "main"]),
            );
            let sha = String::from_utf8(commit).unwrap();
            let digest = sha256(DATA);
            let directory = if frozen_digest.is_some() {
                "20"
            } else {
                SECRET
            };
            for name in [
                format!("uploads/{directory}/note.txt"),
                "secure/8.bin".into(),
                "generic-files/11.bin".into(),
                "ci-history-files/6.bin".into(),
            ] {
                let path = p.join(name);
                fs::create_dir_all(path.parent().unwrap()).unwrap();
                fs::write(path, DATA).unwrap();
            }
            let write = |name: &str, data: Value| {
                fs::write(p.join(name), data.to_string()).unwrap();
            };
            write(
                "project.json",
                json!({
                    "id":42, "packages_enabled":true,
                    "package_registry_access_level":"private", "lfs_enabled":false
                }),
            );
            Source::rows(
                p.join("protected-branches.ndjson"),
                &[json!({
                    "id":2, "project_id":42, "name":"main",
                    "push_access_levels":[{"access_level":40}],
                    "merge_access_levels":[{"access_level":30}]
                })],
            );
            Source::rows(
                p.join("protected-tags.ndjson"),
                &[json!({
                    "id":3, "project_id":42, "name":"v*",
                    "create_access_levels":[{"access_level":40}]
                })],
            );
            let mut upload = json!({
                "project_id":42, "id":20, "filename":"note.txt",
                "sha256":digest, "created_at":TIME, "uploaded_by":1
            });
            if let Some(expected) = frozen_digest {
                upload["source_metadata_sha256"] = json!(expected);
            } else {
                upload["secret"] = json!(SECRET);
            }
            Source::rows(p.join("uploads.ndjson"), &[upload]);
            write(
                "secure-files.json",
                json!({
                    "source_instance":"ce-lab", "project_id":42,
                    "secure_files":[{"id":8, "name":"test.bin", "checksum":digest,
                        "checksum_algorithm":"sha256", "created_at":TIME}]
                }),
            );
            Source::rows(
                p.join("generic.ndjson"),
                &[json!({
                    "id":10, "project_id":42, "creator_id":1, "name":"demo", "version":"1",
                    "package_type":"generic", "status":"default", "created_at":TIME,
                    "files":[{"id":11, "package_id":10, "path":"test.bin", "file_name":"test.bin",
                        "size":8, "file_sha256":digest, "created_at":TIME}]
                })],
            );
            write(
                "ci-variables.json",
                json!({
                    "project_id":42, "variables":[{
                        "key":"MIGRATION_LAB", "value":"synthetic-only", "variable_type":"env_var",
                        "protected":true, "raw":true, "masked":true, "hidden":false,
                        "description":null, "environment_scope":"*"
                    }]
                }),
            );
            fs::set_permissions(
                p.join("ci-variables.json"),
                fs::Permissions::from_mode(0o600),
            )
            .unwrap();
            Source::rows(
                p.join("schedules.ndjson"),
                &[json!({
                    "project_id":42, "id":19, "owner_id":1, "description":"test schedule",
                    "ref":"refs/heads/main", "cron":"0 1 * * *", "cron_timezone":"UTC",
                    "active":true, "created_at":TIME, "updated_at":TIME,
                    "inputs":[], "variables":[]
                })],
            );
            fs::set_permissions(
                p.join("schedules.ndjson"),
                fs::Permissions::from_mode(0o600),
            )
            .unwrap();
            let job = json!({
                "id":7, "ref":"main", "tag":false, "name":"proof", "type":"Ci::Build",
                "when":"on_success", "stage":"test", "status":"success", "retried":false, "user_id":1,
                "artifacts":[{"id":6, "size":8, "type":3, "store":1, "locked":2, "sha256":digest,
                    "filename":"job.log", "created_at":TIME, "accessibility":0}],
                "created_at":TIME, "started_at":TIME, "finished_at":TIME, "stage_index":2,
                "allow_failure":false
            });
            Source::rows(
                p.join("ci-history.ndjson"),
                &[json!({
                    "project_id":42, "partition_id":100, "id":5, "iid":17, "source":5, "user_id":1,
                    "status":"success", "sha":sha.trim(), "ref":"main", "tag":false, "protected":false,
                    "created_at":TIME, "updated_at":TIME, "started_at":TIME, "finished_at":TIME,
                    "jobs":[job]
                })],
            );
            let wiki = snapshot.join("projects/43");
            fs::copy(
                wiki.join("project.bundle"),
                wiki.join("project.wiki.bundle"),
            )
            .unwrap();
            Source::rows(
                wiki.join("tree/project_feature.ndjson"),
                &[json!({
                    "project_id":43, "wiki_access_level":10
                })],
            );
        },
        |inventory| {
            let project = &mut inventory[4];
            if rename {
                project["target_path"] = json!("alice/renamed");
            }
            project["relations"]["project_policies"] = relation(&[
                "packages_enabled",
                "package_registry_access_level",
                "lfs_enabled",
            ]);
            project["records"] = json!({
                "protected_branches":1, "protected_tags":1, "uploads":1, "secure_files":1,
                "generic_packages":1, "ci_variables":1, "pipeline_schedules":1, "pipelines":1
            });
            let usage = json!({"objects":1,"bytes":8});
            project["stores"] =
                json!({"uploads":usage,"packages":usage,"secure_files":usage,"ci_traces":usage});
        },
    )
}

#[test]
#[ignore = "requires local PostgreSQL executables and Git"]
fn verifies_policy_files_and_ci_before_allowing_a_rehearsal() {
    let root = tempfile::tempdir().unwrap();
    let source = fixture(root.path());
    let target = Target::with_bob(&source, root.path(), "target");
    checked(target.command("run.json").args(REVIEW));
    let report = target.report("run.json");
    assert_eq!(report["status"], "verified");
    assert_eq!(report["ready_for_rehearsal"], false);
    assert_eq!(
        sql(
            &target.db,
            "SELECT convert_from(trace,'UTF8') FROM ci_jobs WHERE id=7"
        ),
        "snapshot"
    );
    assert_eq!(
        sql(
            &target.db,
            "SELECT convert_from(contents,'UTF8') FROM project_upload_chunks
             JOIN gitlab_upload_imports USING (upload_id) WHERE source_upload_id=20"
        ),
        "snapshot"
    );
    assert_eq!(
        sql(
            &target.db,
            "SELECT convert_from(data,'UTF8') FROM generic_package_files"
        ),
        "snapshot"
    );
    assert_eq!(
        sql(
            &target.db,
            "SELECT count(*) FROM ci_secure_files WHERE ciphertext IS NOT NULL"
        ),
        "1"
    );
    target.refuses(
        target.command("unreviewed.json").arg("--verify-only"),
        "unresolved findings",
    );
    assert_eq!(
        target.report("unreviewed.json")["ready_for_rehearsal"],
        false
    );
    assert_eq!(
        sql(
            &target.db,
            "SELECT count(*) FROM ci_pipeline_schedules WHERE id=19 AND NOT active"
        ),
        "1"
    );
    checked(
        target
            .command("verify.json")
            .arg("--verify-only")
            .args(REVIEW),
    );
    let report = target.report("verify.json");
    assert_eq!(report["ready_for_rehearsal"], true);
    assert!(
        report["steps"]
            .as_array()
            .unwrap()
            .iter()
            .all(|step| step["progress"] == "resumed")
    );
    assert!(!report.to_string().contains("synthetic-only"));
    assert_eq!(
        sql(&target.db, "SELECT count(*) FROM ci_project_variables"),
        "1"
    );
    assert_eq!(
        sql(&target.db, "SELECT count(*) FROM gitlab_wiki_imports"),
        "1"
    );

    let resumed = Target::with_bob(&source, root.path(), "resumed");
    resumed.interrupt_issue_import();
    checked(&mut resumed.command("resume.json"));
    checked(&mut resumed.command("again.json"));
    checked(
        resumed
            .command("verify.json")
            .arg("--verify-only")
            .args(REVIEW),
    );
    assert_eq!(resumed.state(), target.state());
    let bytes = "SELECT sha256(contents),sha256(data),sha256(trace),checksum
        FROM project_upload_chunks, generic_package_files, ci_jobs, ci_secure_files";
    assert_eq!(sql(&resumed.db, bytes), sql(&target.db, bytes));
    assert_eq!(
        sql(
            &resumed.db,
            "SELECT count(*) FROM pipeline_webhook_deliveries"
        ),
        "0"
    );
    assert_eq!(sql(&resumed.db, "SELECT count(*) FROM ci_pipelines"), "1");

    let (app, base) = serve(target.db.forge(), &target.root);
    let path = "/api/v4/projects/team%2Fcore%2Flib";
    assert_eq!(request(&base, path, &["--location"]).0, 404);
    let token = checked(target.db.forge().args(["rotate-token", "alice"]));
    let alice = GitAccount::with_token(
        &target.root,
        &base,
        "alice",
        String::from_utf8(token).unwrap().trim(),
    );
    let (code, body) = request(&base, path, &["--header", &alice.private, "--location"]);
    assert_eq!(code, 200, "{body}");
    assert_eq!(serde_json::from_str::<Value>(&body).unwrap()["id"], 43);
    let refs = checked(alice.git(&target.root).args([
        "ls-remote",
        &format!("{base}/team/core/lib.git"),
        "main",
    ]));
    assert!(!refs.is_empty());
    drop(app);
}

#[test]
#[ignore = "requires local PostgreSQL executables and Git"]
fn rejects_target_drift_before_the_next_stage() {
    let root = tempfile::tempdir().unwrap();
    let source = fixture(root.path());
    let target = Target::with_bob(&source, root.path(), "target");
    checked(&mut target.command("run.json"));
    let pending = "SELECT count(*) FROM migration_checkpoints WHERE stage='merge_requests'";
    sql(
        &target.db,
        "DELETE FROM migration_checkpoints WHERE stage='merge_requests'",
    );
    target.refuses(
        target.command("missing.json").arg("--verify-only"),
        "missing checkpoint",
    );
    for (i, (change, undo)) in [
        (
            "UPDATE ci_jobs SET trace='changed'",
            "UPDATE ci_jobs SET trace='snapshot'",
        ),
        (
            "UPDATE project_upload_chunks SET contents='damaged!'",
            "UPDATE project_upload_chunks SET contents='snapshot'",
        ),
        (
            "UPDATE ci_pipeline_schedules SET active=true",
            "UPDATE ci_pipeline_schedules SET active=false",
        ),
        (
            "UPDATE projects SET packages_enabled=false WHERE api_id=42",
            "UPDATE projects SET packages_enabled=true WHERE api_id=42",
        ),
        (
            "UPDATE generic_package_files SET data='changed!'",
            "UPDATE generic_package_files SET data='snapshot'",
        ),
        (
            "DELETE FROM project_redirects WHERE full_path='team/core/lib'",
            "INSERT INTO project_redirects SELECT 'team/core/lib',id FROM projects WHERE api_id=43",
        ),
    ]
    .into_iter()
    .enumerate()
    {
        sql(&target.db, change);
        let name = format!("drift-{i}.json");
        let output = target.command(&name).output().unwrap();
        assert!(!output.status.success(), "{change}");
        assert_eq!(target.report(&name)["status"], "incomplete");
        assert_eq!(sql(&target.db, pending), "0");
        sql(&target.db, undo);
    }
    let key = target.root.join("repos/.forge-ci-variable-key");
    let contents = fs::read(&key).unwrap();
    let moved = key.with_extension("withheld");
    fs::rename(&key, &moved).unwrap();
    target.refuses(
        &mut target.command("missing-key.json"),
        "read existing CI variable key",
    );
    assert!(!key.exists());
    fs::rename(moved, &key).unwrap();
    fs::write(&key, [0; 32]).unwrap();
    target.refuses(&mut target.command("wrong-key.json"), "key does not match");
    assert_eq!(sql(&target.db, pending), "0");
    fs::write(key, contents).unwrap();
    checked(&mut target.command("again.json"));
    assert_eq!(sql(&target.db, pending), "1");
}

#[test]
#[ignore = "requires local PostgreSQL executables and Git"]
fn checks_pending_inputs_and_never_uses_verification_to_import() {
    let root = tempfile::tempdir().unwrap();
    let source = fixture(root.path());
    let target = Target::with_bob(&source, root.path(), "target");
    target.refuses(
        target.command("empty.json").arg("--verify-only"),
        "no migration",
    );
    assert_eq!(sql(&target.db, "SELECT count(*) FROM migration_runs"), "0");
    sql(&target.db, "INSERT INTO projects(id,owner,name,default_branch) VALUES(gen_random_uuid(),'bob','other','main');
        INSERT INTO project_redirects SELECT 'crew/core/lib',id FROM projects WHERE name='other'");
    target.refuses(
        &mut target.command("alias.json"),
        "would replace a project redirect",
    );
    assert_eq!(
        sql(
            &target.db,
            "SELECT count(*) FROM project_redirects WHERE full_path='crew/core/lib'"
        ),
        "1"
    );
    sql(&target.db, "DELETE FROM projects WHERE name='other'");
    let staged = source.snapshot.join("projects/42/generic-files/11.bin");
    fs::remove_file(&staged).unwrap();
    target.refuses(
        &mut target.command("missing-package.json"),
        "missing or a link",
    );
    assert_eq!(
        sql(&target.db, "SELECT count(*) FROM migration_checkpoints"),
        "0"
    );
    fs::write(&staged, DATA).unwrap();
    let payload = source.snapshot.join("projects/42/ci-history-files/6.bin");
    fs::write(&payload, b"tampered").unwrap();
    target.refuses(
        &mut target.command("bad.json"),
        "changed since the manifest was approved",
    );
    assert_eq!(sql(&target.db, "SELECT count(*) FROM projects"), "0");
    assert_eq!(
        sql(&target.db, "SELECT count(*) FROM migration_checkpoints"),
        "0"
    );
    fs::write(&payload, DATA).unwrap();
    checked(&mut target.command("run.json"));
    fs::write(payload, b"tampered").unwrap();
    target.refuses(
        &mut target.command("resume.json"),
        "changed since the manifest was approved",
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn restored_files_follow_renames_and_revocation_and_upload_replay_checks_chunks() {
    let root = tempfile::tempdir().unwrap();
    let frozen = root.path().canonicalize().unwrap().join("frozen");
    let metadata = frozen.join("project-files/42/metadata.json");
    fs::create_dir_all(metadata.parent().unwrap()).unwrap();
    fs::set_permissions(&frozen, fs::Permissions::from_mode(0o700)).unwrap();
    let original = json!({
        "source_instance":"ce-lab", "project_id":42,
        "uploads":[{"id":20,"secret":SECRET,"filename":"note.txt","created_at":TIME,"uploaded_by":1}]
    }).to_string();
    fs::write(&metadata, format!("{original} ")).unwrap();
    fs::set_permissions(&metadata, fs::Permissions::from_mode(0o600)).unwrap();
    let source = files_fixture(root.path(), true, Some(sha256(&original)));
    let target = Target::with_bob(&source, root.path(), "files");
    let import = |report| {
        let mut command = target.command(report);
        command
            .args(REVIEW)
            .arg("--upload-metadata-root")
            .arg(&frozen);
        command
    };
    target.refuses(
        &mut target.command("missing.json"),
        "--upload-metadata-root",
    );
    target.refuses(
        &mut import("changed.json"),
        "Frozen upload metadata differs",
    );
    assert_eq!(sql(&target.db, "SELECT count(*) FROM migration_runs"), "0");
    fs::write(&metadata, original).unwrap();
    checked(&mut import("run.json"));
    assert!(!target.report("run.json").to_string().contains(SECRET));
    // Verification and backup/restore must not reopen the frozen source.
    fs::remove_file(metadata).unwrap();
    let package = "/api/v4/projects/42/packages/generic/demo/1/test.bin";
    let token = checked(target.db.forge().args(["rotate-token", "alice"]));
    let (app, base) = serve(target.db.forge(), &target.root);
    let account = GitAccount::with_token(
        &target.root,
        &base,
        "alice",
        String::from_utf8(token).unwrap().trim(),
    );
    assert_eq!(
        crate::request_bytes(&base, package, &["--header", &account.bearer]),
        (200, DATA.to_vec())
    );
    drop(app);
    checked(
        target
            .command("verified.json")
            .arg("--verify-only")
            .args(REVIEW),
    );
    let backup = root.path().join("backup");
    checked(
        target
            .db
            .forge()
            .args(["backup", "--repos"])
            .arg(target.root.join("repos"))
            .arg("--destination")
            .arg(&backup),
    );

    let restored = Target::create(&source, root.path(), "new");
    checked(
        restored
            .db
            .forge()
            .args(["restore", "--source"])
            .arg(&backup)
            .arg("--repos")
            .arg(restored.root.join("repos")),
    );
    // A standalone export with the original URL must match the restored receipt.
    let legacy = root.path().join("legacy-uploads");
    fs::create_dir_all(legacy.join(SECRET)).unwrap();
    fs::write(legacy.join(SECRET).join("note.txt"), DATA).unwrap();
    let replay = || {
        let mut command = restored.db.forge();
        command
            .args([
                "import-uploads",
                "--owner",
                "alice",
                "--name",
                "renamed",
                "--source",
            ])
            .arg(&legacy);
        command
    };
    let report: Value = serde_json::from_slice(&checked(&mut replay())).unwrap();
    assert_eq!(report["matched"], 1);
    sql(
        &restored.db,
        "UPDATE project_upload_chunks SET contents='damaged!'",
    );
    restored.refuses(&mut replay(), "stored upload");
    sql(
        &restored.db,
        "UPDATE project_upload_chunks SET contents='snapshot'",
    );
    let (_app, base) = serve(restored.db.forge(), &restored.root);
    let [owner, bob] = ["alice", "bob"].map(|name| {
        let token = checked(restored.db.forge().args(["rotate-token", name]));
        GitAccount::with_token(
            &restored.root,
            &base,
            name,
            String::from_utf8(token).unwrap().trim(),
        )
    });
    let paths = [
        format!("/-/project/42/uploads/{SECRET}/note.txt"),
        format!("/alice/demo/uploads/{SECRET}/note.txt"),
        format!("/alice/renamed/uploads/{SECRET}/note.txt"),
        "/api/v4/projects/42/secure_files/8/download".to_owned(),
        package.to_owned(),
    ];
    let read = |account: &GitAccount, path: &str| {
        crate::request_bytes(&base, path, &["--header", &account.bearer, "--location"])
    };
    for path in &paths {
        assert_eq!(read(&bob, path), (200, DATA.to_vec()), "{path}");
    }
    let api = crate::Api::new(&base, &owner);
    api.expect(
        "DELETE",
        "/api/projects/alice/renamed/members/bob",
        None,
        204,
    );
    for path in &paths {
        assert!(matches!(read(&bob, path).0, 403 | 404), "{path}");
        assert_eq!(read(&owner, path), (200, DATA.to_vec()), "{path}");
    }
    let numeric = "/api/v4/projects/42/uploads/20";
    assert_eq!(read(&owner, numeric), (200, DATA.to_vec()));
    api.expect("DELETE", numeric, None, 204);
    let report: Value = serde_json::from_slice(&checked(&mut replay())).unwrap();
    assert_eq!(report["locally_deleted"], 1);
    assert_eq!(read(&owner, numeric).0, 404);
}

#[path = "stores/push.rs"]
mod push;
