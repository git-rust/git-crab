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
    files_with_ci(root, rename, frozen_digest, None)
}

fn files_with_ci(
    root: &Path,
    rename: bool,
    frozen_digest: Option<String>,
    outputs: Option<&CiOutputs>,
) -> Source {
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
            let mut job = json!({
                "id":7, "ref":"main", "tag":false, "name":"proof", "type":"Ci::Build",
                "when":"on_success", "stage":"test", "status":"success", "retried":false, "user_id":1,
                "artifacts":[{"id":6, "size":8, "type":3, "store":1, "locked":2, "sha256":digest,
                    "filename":"job.log", "created_at":TIME, "accessibility":0}],
                "created_at":TIME, "started_at":TIME, "finished_at":TIME, "stage_index":2,
                "allow_failure":false
            });
            if let Some(outputs) = outputs {
                let artifacts = job["artifacts"].as_array_mut().unwrap();
                for (id, kind, format, name, bytes) in [
                    (71, 1, 2, "resume.zip", &outputs.archive),
                    (72, 4, 3, "resume.xml.gz", &outputs.junit),
                ] {
                    fs::write(p.join(format!("ci-history-files/{id}.bin")), bytes).unwrap();
                    artifacts.push(json!({
                        "id":id, "type":kind, "format":format, "store":1, "filename":name,
                        "size":bytes.len(), "sha256":sha256(bytes), "accessibility":0, "created_at":TIME
                    }));
                }
            }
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
            if let Some(outputs) = outputs {
                project["stores"]["ci_artifacts"] = json!({
                    "objects":2,"bytes":outputs.archive.len()+outputs.junit.len()
                });
            }
        },
    )
}

struct CiOutputs {
    archive: Vec<u8>,
    junit: Vec<u8>,
}

impl CiOutputs {
    fn create() -> Self {
        use std::io::{Cursor, Write};

        let mut zip = zip::ZipWriter::new(Cursor::new(Vec::new()));
        zip.start_file("resume.txt", zip::write::SimpleFileOptions::default())
            .unwrap();
        zip.write_all(b"archive before interruption\n").unwrap();
        let mut gzip = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::default());
        gzip.write_all(br#"<testsuite name="Resume"><testcase name="retained"/></testsuite>"#)
            .unwrap();
        Self {
            archive: zip.finish().unwrap().into_inner(),
            junit: gzip.finish().unwrap(),
        }
    }

    fn verify(&self, db: &Postgres) {
        assert_eq!(
            sql(
                db,
                "SELECT (SELECT count(*) FROM ci_pipelines), (SELECT count(*) FROM ci_jobs),
                 (SELECT count(*) FROM ci_job_artifacts), (SELECT count(*) FROM ci_pipeline_schedules WHERE active),
                 (SELECT count(*) FROM pipeline_webhook_deliveries), (SELECT count(*) FROM integration_deliveries)"
            ),
            "1|1|2|0|0|0"
        );
        // Hash the actual bytes independently of the stored digest and the other target.
        assert_eq!(
            sql(
                db,
                "SELECT a.file_type,a.filename,encode(sha256(a.data),'hex')
                 FROM ci_job_artifacts a JOIN ci_jobs j ON j.id=a.job_id
                 JOIN ci_pipelines p ON p.id=j.pipeline_id JOIN projects r ON r.id=p.project_id
                 WHERE r.api_id=42 AND p.id=5 AND p.iid=17 AND p.imported_history AND j.id=7
                   AND a.digest=sha256(a.data) ORDER BY a.file_type"
            ),
            format!(
                "archive|resume.zip|{}\njunit|resume.xml.gz|{}",
                sha256(&self.archive),
                sha256(&self.junit)
            )
        );
        assert_eq!(
            sql(
                db,
                "SELECT encode(sha256(trace),'hex') FROM ci_jobs WHERE id=7"
            ),
            sha256(DATA)
        );
    }

    fn read(&self, target: &Target<'_>) {
        let token = checked(target.db.forge().args(["rotate-token", "alice"]));
        let (_app, base) = serve(target.db.forge(), &target.root);
        let owner = GitAccount::with_token(
            &target.root,
            &base,
            "alice",
            String::from_utf8(token).unwrap().trim(),
        );
        for (suffix, expected, denied) in [
            ("artifacts", self.archive.as_slice(), 404),
            ("artifacts?file_type=junit", self.junit.as_slice(), 404),
            ("trace", DATA, 401),
        ] {
            let path = format!("/api/v4/projects/42/jobs/7/{suffix}");
            let (code, body) = crate::request_bytes(&base, &path, &["--header", &owner.private]);
            assert_eq!(code, 200, "{suffix}");
            assert!(body == expected, "{suffix}");
            assert_eq!(
                crate::request_bytes(&base, &path, &[]).0,
                denied,
                "{suffix}"
            );
        }
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn verifies_policy_files_and_ci_before_allowing_a_rehearsal() {
    let root = tempfile::tempdir().unwrap();
    let outputs = CiOutputs::create();
    let source = files_with_ci(root.path(), false, None, Some(&outputs));
    let target = Target::with_bob(&source, root.path(), "target");
    checked(target.command("run.json").args(REVIEW));
    let report = target.report("run.json");
    outputs.verify(&target.db);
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
    let unreviewed = target
        .command("unreviewed.json")
        .arg("--verify-only")
        .output()
        .unwrap();
    assert!(!unreviewed.status.success());
    assert!(String::from_utf8_lossy(&unreviewed.stderr).contains("unresolved findings"));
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
    // The issue interruption precedes CI. Also fail once between committing the
    // imported history and recording its checkpoint, so resume must match it.
    assert_eq!(sql(&resumed.db, "SELECT count(*) FROM ci_jobs"), "0");
    sql(
        &resumed.db,
        "CREATE FUNCTION stop_ci_checkpoint() RETURNS trigger LANGUAGE plpgsql AS
         $$ BEGIN RAISE EXCEPTION 'test stopped CI checkpoint'; END $$;
         CREATE TRIGGER stop_ci_checkpoint BEFORE INSERT ON migration_checkpoints
         FOR EACH ROW WHEN (NEW.object='project:42' AND NEW.stage='pipelines')
         EXECUTE FUNCTION stop_ci_checkpoint()",
    );
    let attempt = |name: &str, verify_only: bool, action: Option<&str>, failure: Option<&str>| {
        let mut command = resumed.command(name);
        if verify_only {
            command.arg("--verify-only").args(REVIEW);
        }
        let output = command.output().unwrap();
        let report = resumed.report(name);
        let encoded = serde_json::to_vec(&report).unwrap();
        for channel in [&output.stdout, &output.stderr, &encoded] {
            let text = String::from_utf8_lossy(channel);
            for marker in ["MIGRATION_LAB", "synthetic-only", SECRET] {
                assert!(
                    !text.contains(marker),
                    "unexpected fixture data in migration output"
                );
            }
        }
        // The importer prints its own receipt after committing and before
        // the coordinator records the checkpoint. Never echo other output.
        let mut receipts = output
            .stdout
            .split(|byte| *byte == b'\n')
            .filter_map(|line| serde_json::from_slice::<Value>(line).ok())
            .filter(|row| row.get("skipped_junit").is_some() || row["pipelines"].is_array());
        let expected = action.map(|action| {
            json!({
                "pipelines":[{"source_id":5,"target_id":5,"action":action,"jobs":{"7":7}}],
                "skipped_metadata":0,"skipped_junit":0
            })
        });
        assert!(
            receipts.next() == expected,
            "unexpected CI receipt for {name}"
        );
        assert!(receipts.next().is_none(), "extra CI receipt for {name}");
        if let Some(reason) = failure {
            assert!(!output.status.success());
            assert!(report["status"] == "incomplete");
            assert!(report["error"].as_str().is_some_and(|e| e.contains(reason)));
            assert!(String::from_utf8_lossy(&output.stderr).contains(reason));
        } else {
            assert!(output.status.success());
            let mut stages = report["steps"]
                .as_array()
                .unwrap()
                .iter()
                .filter(|step| step["stage"] == "pipelines");
            let step = stages.next().expect("missing pipeline stage");
            assert!(stages.next().is_none());
            assert!(step["subject"]["source_id"] == 42);
            let progress = if action.is_some() {
                "completed"
            } else {
                "resumed"
            };
            assert!(step["progress"] == progress);
            assert!(report["ready_for_rehearsal"] == verify_only);
        }
    };
    attempt(
        "stop-ci.json",
        false,
        Some("imported"),
        Some("test stopped CI checkpoint"),
    );
    sql(
        &resumed.db,
        "DROP TRIGGER stop_ci_checkpoint ON migration_checkpoints; DROP FUNCTION stop_ci_checkpoint()",
    );
    let point = "SELECT count(*) FROM migration_checkpoints WHERE object='project:42' AND stage='pipelines'";
    assert_eq!(sql(&resumed.db, point), "0");
    outputs.verify(&resumed.db);
    attempt("resume.json", false, Some("matched"), None);
    assert_eq!(sql(&resumed.db, point), "1");
    outputs.verify(&resumed.db);
    outputs.read(&resumed);
    attempt("again.json", false, None, None);
    outputs.verify(&resumed.db);
    attempt("verify.json", true, None, None);
    assert!(
        resumed.state() == target.state(),
        "resumed project state differs"
    );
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

    // Changing only the bytes must fail verification even if the cached digest survives.
    for kind in ["archive", "junit"] {
        let flip = format!(
            "UPDATE ci_job_artifacts SET data=set_byte(data,0,get_byte(data,0) # 1)
             WHERE job_id=7 AND file_type='{kind}' RETURNING job_id"
        );
        assert_eq!(sql(&resumed.db, &flip), "7");
        attempt(
            &format!("changed-{kind}.json"),
            true,
            None,
            Some("project:42 pipelines changed since import"),
        );
        assert_eq!(sql(&resumed.db, &flip), "7");
        outputs.verify(&resumed.db);
    }

    attempt("clean-again.json", true, None, None);
    let backup = root.path().join("ci-backup");
    checked(
        resumed
            .db
            .forge()
            .args(["backup", "--repos"])
            .arg(resumed.root.join("repos"))
            .arg("--destination")
            .arg(&backup),
    );
    let restored = Target::create(&source, root.path(), "restored");
    checked(
        restored
            .db
            .forge()
            .args(["restore", "--source"])
            .arg(&backup)
            .arg("--repos")
            .arg(restored.root.join("repos")),
    );
    outputs.verify(&restored.db);
    outputs.read(&restored);
    outputs.verify(&restored.db);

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
    assert_eq!(code, 200);
    assert!(serde_json::from_str::<Value>(&body).unwrap()["id"] == 43);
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
