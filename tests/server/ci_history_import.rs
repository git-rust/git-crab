use super::{Postgres, checked, request, serve, wait_for};
use flate2::{Compression, write::GzEncoder};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    fs,
    io::{Cursor, Write},
    path::Path,
    process::Command,
};

fn credentials(db: &Postgres, account: &str) -> tempfile::NamedTempFile {
    let output = checked(db.forge().args(["create-user", account]));
    let token = std::str::from_utf8(&output).unwrap().trim();
    let mut headers = tempfile::NamedTempFile::new().unwrap();
    writeln!(headers, "PRIVATE-TOKEN: {token}").unwrap();
    headers
}

fn json_get(base: &str, path: &str, auth: &str) -> Value {
    let (status, body) = request(base, path, &["-H", auth]);
    assert_eq!(status, 200, "GET {path}");
    serde_json::from_str(&body).unwrap()
}

fn download(base: &str, path: &str, auth: &str, status: u16) -> Vec<u8> {
    let target = tempfile::NamedTempFile::new().unwrap();
    let (observed, _) = request(
        base,
        path,
        &["-H", auth, "--output", target.path().to_str().unwrap()],
    );
    assert_eq!(observed, status, "GET {path}");
    fs::read(target.path()).unwrap()
}

// Exercise the CE export itself. Keep the bridge job even if its trigger
// cannot be represented by the historical importer.
fn exported_bridges(db: &Postgres) -> Vec<Value> {
    let setup = r#"
        CREATE TEMP TABLE p_ci_pipelines(project_id int, partition_id int, id int, iid int, source int,
            user_id int, status text, sha text, before_sha text, ref text, tag bool, protected bool,
            pipeline_schedule_id int, trigger_id int, merge_request_id int, created_at timestamp,
            updated_at timestamp, started_at timestamp, finished_at timestamp);
        INSERT INTO p_ci_pipelines(project_id,partition_id,id,source) VALUES (93,100,10,1);
        CREATE TEMP TABLE ci_sources_pipelines(project_id int, source_project_id int, partition_id int,
            pipeline_id int, source_partition_id int, source_pipeline_id int, source_job_id int);
        CREATE TEMP TABLE p_ci_job_artifacts(project_id int, partition_id int, job_id int, id int,
            file_type int, file_format int, file_location int, file_final_path text, file_store int,
            file text, size bigint, file_sha256 bytea, accessibility int, locked int,
            created_at timestamptz, expire_at timestamptz);
        CREATE TEMP VIEW p_ci_stages AS
            SELECT 93 project_id, 100 partition_id, 10 pipeline_id, 1 id, 'test'::text name;
        CREATE TEMP TABLE p_ci_job_definitions AS
            SELECT 93 project_id, 100 partition_id, id,
                jsonb_build_object('options',jsonb_build_object('trigger',
                    CASE WHEN jsonb_typeof(extra::jsonb) = 'object' THEN
                        '{"include":[{"local":"child.yml"}]}'::jsonb || extra::jsonb
                    ELSE extra::jsonb END)) config
            FROM (VALUES
                (31,'{}'),
                (32,'{"forward":{"yaml_variables":true,"pipeline_variables":false}}'),
                (33,'{"strategy":null,"forward":{"yaml_variables":null}}'),
                (34,'{"strategy":"depend"}'),
                (35,'{"strategy":"mirror"}'),
                (36,'{"forward":{"yaml_variables":false}}'),
                (37,'{"forward":{"pipeline_variables":true}}'),
                (38,'{"forward":{"pipeline_variables":"false"}}'),
                (39,'"other/project"'),
                (40,'{"include":[{"local":"child.yml","rules":[{"when":"never"}]}]}'),
                (41,'{"include":[{"file":"child.yml","project":"other/project"}]}')
            ) AS options(id,extra);
        CREATE TEMP TABLE p_ci_job_definition_instances AS
            SELECT project_id, partition_id, id job_id, id job_definition_id FROM p_ci_job_definitions;
        CREATE TEMP TABLE p_ci_builds AS
            SELECT project_id, partition_id, id, 10 commit_id, 1 user_id, NULL::int runner_id,
                'Ci::Bridge'::text type, 'dispatch_child'::text name, 1 stage_id, 2 stage_idx,
                'success'::text status, 'artifact-proof'::text ref, false tag, 'on_success'::text "when",
                false retried, false allow_failure, NULL::int failure_reason,
                timestamp '2026-01-02 03:04:05' created_at, timestamp '2026-01-02 03:04:15' finished_at,
                NULL::timestamp queued_at, NULL::timestamp started_at, NULL::timestamp erased_at,
                NULL::timestamp artifacts_expire_at FROM p_ci_job_definitions;"#;
    let export = |extra: &str| {
        let mut command = Command::new("psql");
        command.args([
            "-XAtqw",
            "-d",
            db.dsn.as_str(),
            "-v",
            "project_id=93",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            &format!("{setup} {extra} SET default_transaction_read_only=on;"),
            "-f",
            "scripts/export-project-ci-history.sql",
        ]);
        command
    };
    let builds = r#"
        INSERT INTO p_ci_builds(project_id,partition_id,id,commit_id,type,tag)
            SELECT 93,100,n,10,'Ci::Build',true FROM generate_series(61,64) n;
        INSERT INTO p_ci_job_definitions VALUES
            (93,100,71,'{"tag_list":["private-0123456789abcdef"],"options":{"script":["private-fixture"]}}'),
            (93,100,72,'{"tag_list":[]}'), (93,100,73,'{}'),
            (93,101,71,'{"tag_list":["private-fixture"]}');
        INSERT INTO p_ci_job_definition_instances VALUES
            (93,100,61,71), (93,100,62,72), (93,100,63,73), (93,101,61,71);"#;
    let tagged = checked(&mut export(builds));
    assert!(!String::from_utf8_lossy(&tagged).contains("private-fixture"));
    let row: Value = serde_json::from_slice(&tagged).unwrap();
    let jobs = row["jobs"].as_array().unwrap();
    assert_eq!(jobs.len(), 15);
    assert!(jobs[..11].iter().all(|job| job.get("tag_list").is_none()));
    assert!(jobs[11]["tag_list"] == json!(["private-0123456789abcdef"]));
    // An empty array, absent key and removed instance all read as an empty list on CE.
    assert!(jobs[12..].iter().all(|job| job["tag_list"] == json!([])));
    for change in [
        "INSERT INTO p_ci_job_definition_instances VALUES (93,100,61,72);",
        "INSERT INTO p_ci_job_definitions VALUES (93,100,71,'{}');",
        "UPDATE p_ci_job_definition_instances SET project_id=94 WHERE job_id=61;",
        "UPDATE p_ci_job_definitions SET project_id=94 WHERE id=71;",
        "DELETE FROM p_ci_job_definitions WHERE id=71 AND partition_id=100;",
        r#"UPDATE p_ci_job_definitions SET config='{"tag_list":null}' WHERE id=71;"#,
        r#"UPDATE p_ci_job_definitions SET config='{"tag_list":[{"x":"private-fixture"}]}' WHERE id=71;"#,
    ] {
        for selector in ["pipeline_id=", "pipeline_id=10"] {
            let failed = export(&format!("{builds} {change}"))
                .args(["-v", selector])
                .output()
                .unwrap();
            assert!(!failed.status.success() && failed.stdout.is_empty());
            let error = String::from_utf8_lossy(&failed.stderr);
            assert!(error.contains("invalid_ci_job_definition"));
            assert!(!error.contains("private-fixture"));
        }
    }
    let output = checked(&mut export(""));
    let other = "
        INSERT INTO p_ci_pipelines(project_id,partition_id,id) VALUES (93,101,11);
        INSERT INTO p_ci_builds(project_id,partition_id,id,commit_id)
            VALUES (93,101,51,11), (94,100,52,99);
        INSERT INTO p_ci_job_artifacts(project_id,partition_id,job_id,id)
            VALUES (93,101,51,53), (94,100,99,54);";
    let full = checked(export(other).args(["-v", "pipeline_id="]));
    let rows: Vec<_> = serde_json::Deserializer::from_slice(&full)
        .into_iter::<Value>()
        .collect::<Result<_, _>>()
        .unwrap();
    assert_eq!(rows.len(), 2);
    assert_eq!(rows[1]["jobs"][0]["artifacts"][0]["id"], 53);
    assert!(checked(export(other).args(["-v", "pipeline_id=10"])) == output);
    for (extra, reason) in [
        (
            "INSERT INTO p_ci_builds(project_id,partition_id,id,commit_id,type,name)
             VALUES (93,100,51,99,'Ci::Build','private-fixture');",
            "unlinked_ci_job",
        ),
        (
            // Job 31 exists only in partition 100.
            "INSERT INTO p_ci_job_artifacts(project_id,partition_id,job_id,id,file)
             VALUES (93,101,31,52,'private-fixture');",
            "unlinked_ci_artifact",
        ),
    ] {
        let failed = export(extra).output().unwrap();
        assert!(!failed.status.success(), "expected {reason}");
        assert!(failed.stdout.is_empty(), "partial export on {reason}");
        let error = String::from_utf8_lossy(&failed.stderr);
        assert!(error.contains(reason) && !error.contains("private-fixture"));
        let selected = checked(export(extra).args(["-v", "pipeline_id=10"]));
        assert!(selected == output);
    }
    let mut row: Value = serde_json::from_slice(&output).unwrap();
    serde_json::from_value(row["jobs"].take()).unwrap()
}

fn check_pipeline_sources(
    pipeline: &Value,
    push: &Value,
    check_sources: impl Fn(&str, bool) -> Value,
) {
    let supported = check_sources(&format!("{pipeline}\n{push}\n"), true);
    assert_eq!(
        supported["counts"],
        json!({
            "pipelines":2,"new_pipelines":2,"jobs":2,"artifacts":6,"archived_traces":2,"variable_snapshots":2
        })
    );
    assert_eq!(supported["blockers"], json!({}));
    let mut linked_api = pipeline.clone();
    linked_api["merge_request_id"] = json!(17);
    let mut linked_push = push.clone();
    linked_push["trigger_id"] = json!(55);
    let mut mr = pipeline.clone();
    mr["source"] = json!(10);
    let mut trigger = push.clone();
    trigger["source"] = json!(3);
    let mut unknown = push.clone();
    unknown["source"] = json!(999);
    let mut linked_mr = mr.clone();
    linked_mr["merge_request_id"] = json!(17);
    let mut linked_trigger = trigger.clone();
    linked_trigger["trigger_id"] = json!(55);
    for (first, last, ids) in [
        (&linked_mr, push, &[5][..]),
        (pipeline, &linked_trigger, &[8]),
        (pipeline, &unknown, &[8]),
        (&mr, &trigger, &[5, 8]),
        (&linked_api, &linked_push, &[5, 8]),
    ] {
        let report = check_sources(&format!("{first}\n{last}\n"), false);
        assert_eq!(report["counts"], supported["counts"]);
        assert_eq!(
            report["blockers"],
            json!({"unsupported_pipeline_source":ids.len()})
        );
        let examples: Vec<_> = ids
            .iter()
            .map(|id| json!({"reason":"unsupported_pipeline_source","source_id":id}))
            .collect();
        assert_eq!(report["examples"], json!(examples));
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn preserves_imported_ci_history_and_artifact_permissions() {
    let scratch = tempfile::tempdir().unwrap();
    let root = scratch.path();
    let source_repo = root.join("source");
    let repos = root.join("repos");
    let files = root.join("files");
    fs::create_dir(&source_repo).unwrap();
    fs::create_dir(&files).unwrap();
    let git = || {
        let mut command = Command::new("git");
        command
            .current_dir(&source_repo)
            .env("GIT_CONFIG_NOSYSTEM", "1")
            .env("GIT_CONFIG_GLOBAL", "/dev/null");
        command
    };
    checked(git().args(["init", "-b", "artifact-proof"]));
    fs::write(source_repo.join("child.yml"), "job: {script: echo child}\n").unwrap();
    fs::write(
        source_repo.join(".gitlab-ci.yml"),
        "fresh: {script: echo fresh, variables: {CURRENT_TEST: fresh}}\n",
    )
    .unwrap();
    checked(git().args(["add", "child.yml", ".gitlab-ci.yml"]));
    for message in ["Previous branch tip", "Artifact proof"] {
        checked(git().args([
            "-c",
            "user.name=CI history fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "--allow-empty",
            "-m",
            message,
        ]));
    }
    let sha = String::from_utf8(checked(git().args(["rev-parse", "HEAD"]))).unwrap();
    let sha = sha.trim();
    let before = String::from_utf8(checked(git().args(["rev-parse", "HEAD^"]))).unwrap();
    let before = before.trim();
    checked(git().args(["branch", "fresh-job", before]));
    // The branch and the annotated tag have the same name but different commits.
    checked(git().args([
        "-c",
        "user.name=CI history fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "tag",
        "-a",
        "artifact-proof",
        "-m",
        "Previous release",
        before,
    ]));
    let bundle = root.join("repository.bundle");
    checked(git().args(["bundle", "create"]).arg(&bundle).arg("--all"));

    let db = Postgres::start(root);
    let owner = credentials(&db, "owner");
    let reporter = credentials(&db, "reporter");
    let developer = credentials(&db, "developer");
    let outsider = credentials(&db, "outsider");
    let accounts = root.join("accounts.ndjson");
    let existing = root.join("existing.tsv");
    fs::write(
        &accounts,
        format!(
            "{}\n",
            json!({
                "id":1,"username":"old-owner","name":"Source owner","state":"active",
                "user_type":0,"external":false,"verified_primary_email":null
            })
        ),
    )
    .unwrap();
    fs::write(&existing, "1\towner\n").unwrap();
    checked(
        db.forge()
            .args(["import-accounts", "--source-instance", "ce-ci", "--source"])
            .arg(&accounts)
            .arg("--existing")
            .arg(&existing),
    );
    let import_repo = || {
        let mut command = db.forge();
        command
            .args([
                "import-repository",
                "--owner",
                "owner",
                "--name",
                "history",
                "--preserve-source-instance",
                "ce-ci",
                "--preserve-source-project-id",
                "93",
                "--repos",
            ])
            .arg(&repos)
            .arg("--source")
            .arg(&bundle);
        command
    };
    let plan: Value = serde_json::from_slice(&checked(import_repo().arg("--dry-run"))).unwrap();
    let snapshot = plan["snapshot_sha256"].as_str().unwrap();
    checked(import_repo().args(["--expect-snapshot", snapshot]));

    let hook_origin = "http://127.0.0.1:24911";
    let header = |file: &tempfile::NamedTempFile| format!("@{}", file.path().display());
    let owner = header(&owner);
    let serve_with_hooks = || {
        let mut command = db.forge();
        command.env("FORGE_WEBHOOK_LOCAL_ORIGINS", hook_origin);
        serve(command, root)
    };
    let hook_id = {
        let (_app, base) = serve_with_hooks();
        let body = json!({
            "url": format!("{hook_origin}/ci-history"), "pipeline_events": true, "job_events": true
        })
        .to_string();
        let (status, reply) = request(
            &base,
            "/api/v4/projects/93/hooks",
            &[
                "-H",
                &owner,
                "-H",
                "Content-Type: application/json",
                "--data",
                &body,
            ],
        );
        assert_eq!(status, 201);
        let hook: Value = serde_json::from_str(&reply).unwrap();
        assert_eq!(hook["pipeline_events"], true);
        assert_eq!(hook["job_events"], true);
        hook["id"].as_i64().unwrap()
    };

    let mut zip = zip::ZipWriter::new(Cursor::new(Vec::new()));
    zip.start_file("proof.txt", zip::write::SimpleFileOptions::default())
        .unwrap();
    zip.write_all(b"CI history artifact proof\n").unwrap();
    let archive = zip.finish().unwrap().into_inner();
    let trace = b"CI history trace proof\n";
    // Each gzip member carries a complete XML document for the same job.
    let mut junit = Vec::new();
    for xml in [
        r#"<testsuite name="Import"><testcase classname="Probe" name="retained" time="0.125"/></testsuite>"#,
        r#"<testsuite name="Other"><testcase name="second" time="0.25"/></testsuite>"#,
    ] {
        let mut gzip = GzEncoder::new(&mut junit, Compression::default());
        gzip.write_all(xml.as_bytes()).unwrap();
        gzip.finish().unwrap();
    }
    let archive_file = files.join("3.bin");
    let junit_file = files.join("5.bin");
    fs::write(&archive_file, &archive).unwrap();
    fs::write(&junit_file, &junit).unwrap();
    fs::write(files.join("6.bin"), trace).unwrap();
    let created = "2026-01-02T03:04:05Z";
    let finished = "2026-01-02T03:04:15Z";
    let asset = |id, kind, format, name, bytes: &[u8]| {
        json!({
            "id": id, "path": null, "size": bytes.len(), "type": kind, "store": 1,
            "format": format, "locked": if kind==3 { 2 } else { 1 },
            "sha256": format!("{:x}", Sha256::digest(bytes)), "filename": name,
            "location": null, "created_at": finished, "expires_at": null, "accessibility": 0
        })
    };
    let job = json!({
        "id":7,"ref":"artifact-proof","tag":false,"name":"backup_artifact","type":"Ci::Build",
        "when":"on_success","stage":"test","status":"success","retried":false,"user_id":1,
        "artifacts":[asset(3,1,Some(2),"artifacts.zip",&archive),asset(6,3,None,"job.log",trace),
                     asset(5,4,Some(3),"junit.xml.gz",&junit)],
        "erased_at":null,"queued_at":created,"runner_id":null,"created_at":created,
        "started_at":created,"finished_at":finished,"stage_index":2,"allow_failure":false,
        "failure_reason":null,"artifacts_expire_at":null
    });
    let pipeline = json!({
        "project_id":93,"partition_id":100,"id":5,"iid":17,"source":5,"user_id":1,
        "status":"success","sha":sha,"before_sha":"0000000000000000000000000000000000000000",
        "ref":"artifact-proof","tag":false,"protected":false,"pipeline_schedule_id":null,
        "trigger_id":null,"merge_request_id":null,"created_at":created,"updated_at":finished,
        "started_at":created,"finished_at":finished,"jobs":[job]
    });
    let mut push = pipeline.clone();
    push["id"] = json!(8);
    push["iid"] = json!(18);
    push["source"] = json!(1);
    push["before_sha"] = json!(before);
    push["jobs"][0]["id"] = json!(9);
    push["jobs"][0]["artifacts"][0]["id"] = json!(13);
    push["jobs"][0]["artifacts"][1]["id"] = json!(16);
    push["jobs"][0]["artifacts"][2]["id"] = json!(15);
    fs::write(files.join("13.bin"), &archive).unwrap();
    fs::write(files.join("16.bin"), trace).unwrap();
    fs::write(files.join("15.bin"), &junit).unwrap();
    let mut scheduled = pipeline.clone();
    scheduled["id"] = json!(9);
    scheduled["iid"] = json!(19);
    scheduled["source"] = json!(4);
    scheduled["pipeline_schedule_id"] = json!(55);
    scheduled["jobs"][0]["id"] = json!(10);
    scheduled["jobs"][0]["artifacts"] = json!([]);
    let live_trace = b"private pending CE trace\n";
    let live_path = files.join("10.log");
    scheduled["jobs"][0]["unarchived_trace"] = json!({
        "project_id":93,"partition_id":100,"pipeline_id":9,"job_id":10,
        "size":live_trace.len(),"sha256":format!("{:x}",Sha256::digest(live_trace))
    });
    fs::write(&live_path, live_trace).unwrap();
    let source = root.join("history.ndjson");
    let import_at = |db: &Postgres, repos: &Path, source: &Path| {
        let mut command = db.forge();
        command
            .args([
                "import-ci-history",
                "--owner",
                "owner",
                "--name",
                "history",
                "--source-instance",
                "ce-ci",
                "--source-project",
                "93",
                "--repos",
            ])
            .arg(repos)
            .arg("--source")
            .arg(source)
            .arg("--files")
            .arg(&files);
        command
    };
    let import = |source: &Path| import_at(&db, &repos, source);
    fs::write(&source, format!("{pipeline}\n{push}\n{scheduled}\n")).unwrap();
    let refused = |command: &mut Command| {
        assert!(!command.output().unwrap().status.success());
    };
    // Exercise the real preflight against a current schema without write or
    // sequence privileges. Only the actual imports use the fixture owner.
    let grants = "CREATE ROLE ci_history_reader LOGIN;
        ALTER ROLE ci_history_reader SET default_transaction_read_only TO on;
        GRANT USAGE ON SCHEMA public TO ci_history_reader;
        GRANT SELECT ON _sqlx_migrations,public.projects,public.forge_projects,gitlab_repository_import_projects,
            gitlab_account_imports,gitlab_ci_pipeline_imports,gitlab_ci_schedule_imports,
            ci_pipelines,ci_pipeline_counters,ci_jobs,ci_external_statuses,ci_pipeline_schedules,
            ci_pipeline_variables,ci_variable_key_state,push_events TO ci_history_reader";
    checked(Command::new("psql").args(["-XqAt", "-d", db.dsn.as_str(), "-c", grants]));
    let mut reader = db.dsn.clone();
    reader.set_username("ci_history_reader").unwrap();
    let access = "SELECT current_user,current_setting('transaction_read_only'),
        has_table_privilege('ci_jobs','INSERT'),has_sequence_privilege('ci_jobs_id_seq','USAGE,UPDATE'),
        has_table_privilege('public.projects','INSERT,UPDATE,DELETE'),
        has_table_privilege('public.forge_projects','INSERT,UPDATE,DELETE')";
    assert_eq!(
        checked(Command::new("psql").args(["-XAt", "-d", reader.as_str(), "-c", access])),
        b"ci_history_reader|on|f|f|f|f\n"
    );
    let preview = |command: &mut Command, passed: bool| {
        let output = command
            .env("DATABASE_URL", reader.as_str())
            .arg("--preflight")
            .output()
            .unwrap();
        assert_eq!(output.status.success(), passed);
        for bytes in [&output.stdout, &output.stderr] {
            let text = String::from_utf8_lossy(bytes);
            for hidden in [
                "synthetic historical value",
                "HISTORY_TEST",
                "secret filename",
                "secret stage",
                "private pending CE trace",
            ] {
                assert!(!text.contains(hidden));
            }
        }
        let report: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(report["passed"], passed);
        report
    };
    let before_import = || {
        checked(Command::new("psql").args(["-XAt","-d",db.dsn.as_str(),"-c",
        "SELECT (SELECT count(*) FROM ci_pipelines),(SELECT count(*) FROM ci_jobs),
        (SELECT max(last_iid) FROM ci_pipeline_counters),
        (SELECT count(*) FROM ci_job_artifacts),(SELECT count(*) FROM gitlab_ci_pipeline_imports),
        (SELECT count(*) FROM pipeline_webhook_deliveries),(SELECT last_value FROM ci_pipelines_id_seq),
        (SELECT is_called FROM ci_pipelines_id_seq),(SELECT last_value FROM ci_jobs_id_seq),(SELECT is_called FROM ci_jobs_id_seq)"]))
    };
    let untouched = before_import();
    let blocked = root.join("blocked.ndjson");
    let variables = tempfile::NamedTempFile::new_in(root).unwrap();
    // Export independent identities without joining children back to the nested snapshot.
    let inventory = root.join("ci-inventory.json");
    let write_inventory = |rows: &str| {
        let setup = format!(
            "CREATE TEMP TABLE projects AS SELECT 93 AS id;
             CREATE TEMP TABLE p_ci_pipelines(project_id int,partition_id int,id int,iid int,sha text);
             CREATE TEMP TABLE p_ci_builds(project_id int,partition_id int,commit_id int,id int,type text);
             CREATE TEMP TABLE p_ci_job_artifacts(project_id int,partition_id int,job_id int,id int,file_type int);
             {rows} SET default_transaction_read_only=on;"
        );
        let data = checked(Command::new("psql").args([
            "-XAtqw",
            "-d",
            db.dsn.as_str(),
            "-v",
            "project_id=93",
            "-c",
            &setup,
            "-f",
            "scripts/export-ci-inventory.sql",
        ]));
        assert!(fs::write(&inventory, data).is_ok());
    };
    let strict_batch = || {
        let mut command = import(&blocked);
        command
            .arg("--project-inventory")
            .arg(&inventory)
            .arg("--variables-snapshot")
            .arg(variables.path());
        command
    };
    let check_sources = |rows: &str, passed: bool| {
        assert!(fs::write(&blocked, rows).is_ok());
        let attempt = || {
            let report = preview(&mut strict_batch(), passed);
            if !passed {
                refused(&mut strict_batch());
            }
            assert_eq!(before_import(), untouched);
            report
        };
        let report = attempt();
        assert_eq!(attempt(), report);
        report
    };
    write_inventory("");
    assert!(fs::write(variables.path(), "[]").is_ok());
    let empty = check_sources("", false);
    assert_eq!(empty["counts"], json!({}));
    assert_eq!(empty["blockers"], json!({"no_readable_pipelines":1}));
    assert_eq!(
        empty["examples"],
        json!([{"reason":"no_readable_pipelines","source_id":null}])
    );

    write_inventory(&format!(
        "INSERT INTO p_ci_pipelines VALUES (93,100,5,17,'{sha}'),(93,100,8,18,'{sha}');
         INSERT INTO p_ci_builds VALUES (93,100,5,7,'Ci::Build'),(93,100,8,9,'Ci::Build');
         INSERT INTO p_ci_job_artifacts VALUES (93,100,7,3,1),(93,100,7,6,3),(93,100,7,5,4),
            (93,100,9,13,1),(93,100,9,16,3),(93,100,9,15,4);"
    ));
    let snapshots = [5, 8].map(|id| {
        json!({
            "project_id":93,"partition_id":100,"pipeline_id":id,"sha":sha,"variables":[]
        })
    });
    assert!(fs::write(variables.path(), json!(snapshots).to_string()).is_ok());
    check_pipeline_sources(&pipeline, &push, check_sources);

    let mut broken = pipeline.clone();
    broken["project_id"] = json!(94);
    broken["merge_request_id"] = json!(7);
    broken["jobs"][0]["stage"] = json!("secret stage");
    broken["jobs"][0]["artifacts"][0]["filename"] = json!("secret filename");
    broken["jobs"][0]["artifacts"][0]["store"] = json!(2);
    broken["jobs"][0]["artifacts"][0]["accessibility"] = json!(2);
    broken["jobs"][0]["artifacts"][0]["size"] = json!(16 * 1024 * 1024 + 1);
    broken["jobs"][0]["artifacts"][1]["id"] = json!(999);
    broken["jobs"][0]["artifacts"][2]["type"] = json!(99);
    let mut unfinished = push.clone();
    unfinished["source"] = json!(12);
    unfinished["status"] = json!("running");
    unfinished["finished_at"] = Value::Null;
    unfinished["jobs"][0]["type"] = json!("Ci::Bridge");
    unfinished["jobs"][0]["status"] = json!("running");
    fs::write(&blocked, format!("{broken}\n{unfinished}\n{scheduled}\n")).unwrap();
    let invalid_variables = tempfile::NamedTempFile::new_in(root).unwrap();
    fs::write(invalid_variables.path(),json!([{"pipeline_id":8},{"pipeline_id":99,"project_id":93,
        "partition_id":100,"sha":sha,"variables":[{"key":"HISTORY_TEST","value":"synthetic historical value",
        "raw":false,"variable_type":"env_var"}]}]).to_string()).unwrap();
    let report = preview(
        import(&blocked)
            .arg("--variables-snapshot")
            .arg(invalid_variables.path()),
        false,
    );
    assert_eq!(report["counts"]["pipelines"], 3);
    assert_eq!(report["counts"]["jobs"], 3);
    assert_eq!(report["counts"]["bridges"], 1);
    assert_eq!(report["counts"]["artifacts"], 6);
    assert_eq!(report["counts"]["variable_snapshots"], 2);
    for code in [
        "wrong_source_project",
        "unsupported_pipeline_source",
        "nonterminal_pipeline",
        "missing_or_unexpected_parent",
        "missing_or_unexpected_bridge_definition",
        "unsupported_job_state",
        "unsupported_artifact_storage",
        "unsupported_artifact_access",
        "artifact_too_large",
        "missing_artifact",
        "unsupported_artifact_type",
        "missing_schedule_receipt",
        "invalid_variable_snapshot",
        "variable_pipeline_missing",
    ] {
        assert_eq!(report["blockers"][code], 1, "{code}");
    }
    refused(&mut import(&blocked));
    assert_eq!(before_import(), untouched);
    // A duplicate IID must not hide independent job, file, schedule or relationship blockers.
    let mut collision = scheduled.clone();
    collision["iid"] = pipeline["iid"].clone();
    let mut orphan = push.clone();
    orphan["source"] = json!(12);
    orphan["parent"] = json!({"partition_id":100,"id":404,"bridge_id":18});
    orphan["jobs"][0]["artifacts"][0]["expires_at"] = json!("2099-01-02T03:04:15Z");
    for (first, last) in [(&collision, &pipeline), (&pipeline, &collision)] {
        fs::write(&blocked, format!("{first}\n{orphan}\n{last}\n")).unwrap();
        let report = preview(&mut import(&blocked), false);
        for code in [
            "missing_schedule_receipt",
            "duplicate_pipeline_or_iid",
            "missing_parent_pipeline",
            "missing_or_invalid_artifact_locks",
        ] {
            assert_eq!(report["blockers"][code], 1, "{code}");
        }
        assert_eq!(report["counts"]["new_pipelines"], 3);
        refused(&mut import(&blocked));
        assert_eq!(before_import(), untouched);
    }
    let mut other = push.clone();
    other["jobs"][0]["id"] = pipeline["jobs"][0]["id"].clone();
    other["jobs"][0]["artifacts"][0]["id"] = pipeline["jobs"][0]["artifacts"][0]["id"].clone();
    for partial in [false, true] {
        if partial {
            other["jobs"][0]["stage"] = Value::Null;
        }
        fs::write(&blocked, format!("{pipeline}\n{other}\n{collision}\n")).unwrap();
        let report = preview(&mut import(&blocked), false);
        assert_eq!(report["counts"]["pipelines"], 3);
        assert_eq!(report["counts"]["jobs"], 3);
        assert_eq!(report["counts"]["artifacts"], 6);
        for code in [
            "duplicate_pipeline_or_iid",
            "duplicate_partition_job",
            "duplicate_staged_artifact",
        ] {
            assert_eq!(report["blockers"][code], 1, "{code}");
        }
        assert_eq!(
            report["blockers"]["invalid_pipeline_record"].as_u64(),
            partial.then_some(1)
        );
        assert_eq!(before_import(), untouched);
    }
    // The export LEFT JOIN produces a null stage when the job has no
    // matching stage in its own pipeline. Other source checks still apply.
    let mut unlinked = push.clone();
    unlinked["jobs"][0]["stage"] = Value::Null;
    for (project, foreign) in [(93, false), (94, true)] {
        unlinked["project_id"] = json!(project);
        fs::write(&blocked, format!("{unlinked}\n")).unwrap();
        let report = preview(&mut import(&blocked), false);
        assert_eq!(report["blockers"]["invalid_pipeline_record"], 1);
        assert_eq!(report["blockers"]["missing_job_stage"], 1);
        assert_eq!(
            report["blockers"]["wrong_source_project"].as_u64(),
            foreign.then_some(1)
        );
        assert!(
            report["examples"]
                .as_array()
                .unwrap()
                .iter()
                .any(|entry| { entry["reason"] == "missing_job_stage" && entry["source_id"] == 9 })
        );
        refused(&mut import(&blocked));
        assert_eq!(before_import(), untouched);
    }
    // A null digest from CE must not hide the other reasons an archive cannot migrate.
    broken["jobs"][0]["artifacts"][0]["sha256"] = Value::Null;
    fs::write(&blocked, format!("{broken}\n")).unwrap();
    let partial = preview(&mut import(&blocked), false);
    assert_eq!(partial["counts"]["artifacts"], 3);
    for code in [
        "wrong_source_project",
        "invalid_artifact_record",
        "unsupported_artifact_storage",
        "unsupported_artifact_access",
        "artifact_too_large",
    ] {
        assert_eq!(partial["blockers"][code], 1, "{code}");
    }
    refused(&mut import(&blocked));
    assert_eq!(before_import(), untouched);
    // A repeated IID must not attach a snapshot to the other pipeline's commit.
    for (id, iid, revision, mismatch) in [
        (8, 17, sha, false),
        (8, 17, before, true),
        (5, 18, sha, false),
        (5, 17, sha, false),
    ] {
        let mut other = push.clone();
        other["id"] = json!(id);
        other["iid"] = json!(iid);
        other["sha"] = json!(before);
        let snapshots = json!([
            {"project_id":93,"partition_id":100,"pipeline_id":5,"sha":revision,"variables":[]},
            {"project_id":93,"partition_id":100,"pipeline_id":99,"sha":sha,"variables":[]}
        ]);
        fs::write(variables.path(), snapshots.to_string()).unwrap();
        for (first, last) in [(&pipeline, &other), (&other, &pipeline)] {
            fs::write(&blocked, format!("{first}\n{last}\n")).unwrap();
            let report = preview(
                import(&blocked)
                    .arg("--variables-snapshot")
                    .arg(variables.path()),
                false,
            );
            assert_eq!(report["counts"]["variable_snapshots"], 2);
            assert_eq!(report["blockers"]["duplicate_pipeline_or_iid"], 1);
            assert_eq!(report["blockers"]["variable_pipeline_missing"], 1);
            assert_eq!(
                report["blockers"]["variable_pipeline_mismatch"].as_u64(),
                mismatch.then_some(1)
            );
        }
    }
    assert_eq!(before_import(), untouched);
    let mut modified = archive.clone();
    modified[0] ^= 1;
    fs::write(&archive_file, &modified).unwrap();
    let report = preview(&mut import(&source), false);
    assert_eq!(report["blockers"]["invalid_artifact_bytes"], 1);
    refused(&mut import(&source));
    fs::write(&archive_file, &archive).unwrap();

    let inconsistent = root.join("inconsistent.ndjson");
    let mut wrong_ref = pipeline.clone();
    wrong_ref["jobs"][0]["ref"] = json!("foreign-ref");
    fs::write(&inconsistent, format!("{wrong_ref}\n")).unwrap();
    refused(&mut import(&inconsistent));
    let mut malformed = pipeline.clone();
    malformed["jobs"][0]["artifacts"][2] =
        asset(5, 4, Some(3), "junit.xml.gz", b"not a gzip report");
    fs::write(&inconsistent, format!("{malformed}\n")).unwrap();
    fs::write(&junit_file, b"not a gzip report").unwrap();
    refused(&mut import(&inconsistent));
    fs::write(&junit_file, &junit).unwrap();

    refused(&mut import(&source));
    let schedule_snapshot = root.join("schedule.ndjson");
    let schedule = json!({
        "project_id":93,"id":55,"owner_id":1,"description":"Historical schedule",
        "ref":"refs/heads/artifact-proof","cron":"0 18 20 * *","cron_timezone":"Europe/Berlin",
        "active":true,"created_at":created,"updated_at":finished,"inputs":[],"variables":[]
    });
    fs::write(&schedule_snapshot, format!("{schedule}\n")).unwrap();
    let schedule_report: Value = serde_json::from_slice(&checked(
        db.forge()
            .args([
                "import-ci-schedules",
                "--owner",
                "owner",
                "--name",
                "history",
                "--source-instance",
                "ce-ci",
                "--source-project",
                "93",
                "--repos",
            ])
            .arg(&repos)
            .arg("--source")
            .arg(&schedule_snapshot)
            .arg("--users")
            .arg(&existing),
    ))
    .unwrap();
    let schedule_id = schedule_report["schedules"][0]["schedule_id"]
        .as_i64()
        .unwrap();
    // The importer sets next_run_at in the future. Move the disabled schedule
    // past its deadline so an idle worker cannot pass just by being early.
    let overdue = format!(
        "UPDATE ci_pipeline_schedules SET next_run_at='2000-01-01T00:00:00Z'
         WHERE id={schedule_id} AND NOT active RETURNING id"
    );
    assert_eq!(
        checked(Command::new("psql").args(["-XqAt", "-d", db.dsn.as_str(), "-c", &overdue])),
        format!("{schedule_id}\n").as_bytes()
    );
    // A successful build without an archived trace needs evidence of
    // pending log bytes. Never synthesize an empty trace or attach another job.
    let bad_trace = |run: &Value, reason: &str| {
        fs::write(&blocked, format!("{pipeline}\n{run}\n")).unwrap();
        assert_eq!(preview(&mut import(&blocked), false)["blockers"][reason], 1);
        refused(&mut import(&blocked));
        assert_eq!(before_import(), untouched);
    };
    let mut missing = scheduled.clone();
    missing["jobs"][0]
        .as_object_mut()
        .unwrap()
        .remove("unarchived_trace");
    bad_trace(&missing, "missing_job_trace");
    for key in ["project_id", "partition_id", "pipeline_id", "job_id"] {
        let mut wrong = scheduled.clone();
        wrong["jobs"][0]["unarchived_trace"][key] = json!(711);
        bad_trace(&wrong, "unarchived_trace_mismatch");
    }
    let mut oversized = scheduled.clone();
    oversized["jobs"][0]["unarchived_trace"]["size"] = json!(8 * 1024 * 1024 + 1);
    bad_trace(&oversized, "unarchived_trace_too_large");
    let mut empty = scheduled.clone();
    empty["jobs"][0]["unarchived_trace"]["size"] = json!(0);
    empty["jobs"][0]["unarchived_trace"]["sha256"] = json!(format!("{:x}", Sha256::digest(b"")));
    fs::write(&live_path, b"").unwrap();
    bad_trace(&empty, "invalid_unarchived_trace_bytes");
    let mut both = scheduled.clone();
    both["jobs"][0]["artifacts"] = json!([asset(16, 3, None, "job.log", trace)]);
    bad_trace(&both, "unexpected_unarchived_trace");
    fs::remove_file(&live_path).unwrap();
    bad_trace(&scheduled, "missing_unarchived_trace");
    let elsewhere = root.join("other.log");
    fs::write(&elsewhere, live_trace).unwrap();
    std::os::unix::fs::symlink(&elsewhere, &live_path).unwrap();
    bad_trace(&scheduled, "invalid_unarchived_trace_bytes");
    fs::remove_file(&live_path).unwrap();
    fs::write(&live_path, live_trace).unwrap();
    // Never-started jobs legitimately have no log file.
    missing["jobs"][0]["status"] = json!("skipped");
    missing["jobs"][0]["started_at"] = Value::Null;
    fs::write(&blocked, format!("{missing}\n")).unwrap();
    assert_eq!(
        preview(&mut import(&blocked), true)["counts"]["never_started_without_trace"],
        1
    );
    missing["jobs"][0]["status"] = json!("canceled");
    fs::write(&blocked, format!("{missing}\n")).unwrap();
    assert_eq!(
        preview(&mut import(&blocked), true)["counts"]["never_started_without_trace"],
        1
    );
    missing["jobs"][0]["runner_id"] = json!(7);
    bad_trace(&missing, "missing_job_trace");
    // Synthetic codes deliberately differ from any assumed numeric ordering.
    let locks = files.join("artifact-locks.json");
    let revision = "1d622aeef067af01274e9569ac3760c8c15c7e1d";
    let write_locks = |rev: &str, locked: i64, unlocked: i64| {
        fs::write(
            &locks,
            json!({"revision":rev,"locked":locked,"unlocked":unlocked}).to_string(),
        )
        .unwrap();
    };
    write_locks(revision, 77, 1);
    // The two valid JUnit files belong to separate jobs in the successful batch below.
    let mut duplicate = pipeline.clone();
    duplicate["jobs"][0]["artifacts"]
        .as_array_mut()
        .unwrap()
        .push(push["jobs"][0]["artifacts"][2].clone());
    fs::write(&blocked, format!("{duplicate}\n")).unwrap();
    let report = preview(&mut import(&blocked), false);
    assert_eq!(
        report["blockers"],
        json!({"invalid_or_duplicate_artifact": 1})
    );
    refused(&mut import(&blocked));
    assert_eq!(before_import(), untouched);

    // A released branch build has different deadlines for its ZIP and JUnit.
    let zip_deadline = "2098-01-02T03:04:15Z";
    let junit_deadline = "2099-01-02T03:04:15Z";
    let mut expiring = push.clone();
    expiring["jobs"][0]["artifacts_expire_at"] = json!(junit_deadline);
    expiring["jobs"][0]["artifacts"][0]["expires_at"] = json!(zip_deadline);
    expiring["jobs"][0]["artifacts"][2]["expires_at"] = json!(junit_deadline);
    fs::write(&source, format!("{pipeline}\n{expiring}\n{scheduled}\n")).unwrap();
    let ready = preview(&mut import(&source), true);
    assert_eq!(ready["counts"]["unlocked_artifacts"], 2);
    assert_eq!(ready["counts"]["archived_traces"], 2);
    assert_eq!(ready["counts"]["unarchived_traces"], 1);
    assert_eq!(ready["counts"]["new_pipelines"], 3);
    assert_eq!(before_import(), untouched);
    let report: Value = serde_json::from_slice(&checked(&mut import(&source))).unwrap();
    assert_eq!(report["skipped_junit"], 0);
    let imported = &report["pipelines"][0];
    assert_eq!(imported["source_id"], 5);
    assert_eq!(imported["action"], "imported");
    let local_pipeline = imported["target_id"].as_i64().unwrap();
    let local_job = imported["jobs"]["7"].as_i64().unwrap();
    assert_eq!(report["pipelines"][1]["source_id"], 8);
    assert_eq!(report["pipelines"][1]["action"], "imported");
    let push_id = report["pipelines"][1]["target_id"].as_i64().unwrap();
    let push_job = report["pipelines"][1]["jobs"]["9"].as_i64().unwrap();
    assert_eq!(report["pipelines"][2]["action"], "imported");
    let scheduled_id = report["pipelines"][2]["target_id"].as_i64().unwrap();
    let scheduled_job = report["pipelines"][2]["jobs"]["10"].as_i64().unwrap();
    let mut modified_trace = live_trace.to_vec();
    modified_trace[0] ^= 1;
    fs::write(&live_path, &modified_trace).unwrap();
    assert_eq!(
        preview(&mut import(&source), false)["blockers"]["invalid_unarchived_trace_bytes"],
        1
    );
    refused(&mut import(&source));
    let mut changed = scheduled.clone();
    changed["jobs"][0]["unarchived_trace"]["sha256"] =
        json!(format!("{:x}", Sha256::digest(&modified_trace)));
    fs::write(&blocked, format!("{changed}\n")).unwrap();
    assert_eq!(
        preview(&mut import(&blocked), false)["blockers"]["source_pipeline_changed"],
        1
    );
    refused(&mut import(&blocked));
    fs::write(&live_path, live_trace).unwrap();
    fs::write(&archive_file, &modified).unwrap();
    refused(&mut import(&source));
    fs::write(&archive_file, &archive).unwrap();
    let mut changed_junit = junit.clone();
    changed_junit[0] ^= 1;
    fs::write(&junit_file, &changed_junit).unwrap();
    refused(&mut import(&source));
    fs::write(&junit_file, &junit).unwrap();
    let before_replay = before_import();
    let replay: Value = serde_json::from_slice(&checked(&mut import(&source))).unwrap();
    assert_eq!(replay["pipelines"][0]["action"], "matched");
    assert_eq!(replay["pipelines"][0]["target_id"], local_pipeline);
    assert_eq!(replay["pipelines"][0]["jobs"]["7"], local_job);
    assert_eq!(replay["pipelines"][1]["action"], "matched");
    assert_eq!(replay["pipelines"][1]["target_id"], push_id);
    assert_eq!(
        replay["pipelines"][1]["jobs"],
        report["pipelines"][1]["jobs"]
    );
    assert_eq!(replay["pipelines"][2]["action"], "matched");
    assert_eq!(replay["pipelines"][2]["target_id"], scheduled_id);
    refused(import(&source).arg("--preserve-source-ids"));
    assert_eq!(before_import(), before_replay);

    let topology = root.join("child-history.ndjson");
    let mut parent = push.clone();
    parent["id"] = json!(10);
    parent["iid"] = json!(20);
    parent["jobs"][0]["id"] = json!(18);
    parent["jobs"][0]["type"] = json!("Ci::Bridge");
    parent["jobs"][0]["name"] = json!("dispatch_child");
    parent["jobs"][0]["artifacts"] = json!([]);
    parent["jobs"][0]["trigger"] = json!({"include":{"local":"child.yml"}});
    let mut child = push.clone();
    child["id"] = json!(11);
    child["iid"] = json!(21);
    child["source"] = json!(12);
    child["jobs"][0]["id"] = json!(19);
    child["jobs"][0]["artifacts"] = json!([
        asset(40, 3, None, "job.log", trace),
        asset(41, 4, Some(3), "junit.xml.gz", &junit),
    ]);
    child["jobs"][0]["artifacts"][1]["expires_at"] = json!("2099-01-02T03:04:15Z");
    fs::write(files.join("41.bin"), &junit).unwrap();
    fs::write(files.join("40.bin"), trace).unwrap();
    child["parent"] = json!({"partition_id":100,"id":10,"bridge_id":18});

    fs::remove_file(&locks).unwrap();
    fs::write(&topology, format!("{child}\n{parent}\n")).unwrap();
    let before_locks = before_import();
    let check_locks = |reason: &str| {
        let report = preview(&mut import(&topology), false);
        assert_eq!(report["blockers"][reason], 1);
        refused(&mut import(&topology));
        assert_eq!(before_import(), before_locks);
        report
    };
    check_locks("missing_or_invalid_artifact_locks");
    write_locks("other-revision", 77, 1);
    check_locks("missing_or_invalid_artifact_locks");
    write_locks(revision, 77, 77);
    check_locks("missing_or_invalid_artifact_locks");
    write_locks(revision, 77, 78);
    let unknown = check_locks("unverified_artifact_lock");
    assert_eq!(
        unknown["examples"],
        json!([{"reason":"unverified_artifact_lock","source_id":41,
            "artifact_type":4,"store":1,"access":0,"size":junit.len()}])
    );
    write_locks(revision, 77, 1);

    let bridges = exported_bridges(&db);
    assert_eq!(bridges.len(), 11);
    for bridge in bridges {
        let id = bridge["id"].as_i64().unwrap();
        let supported = id <= 33;
        assert_eq!(bridge["type"], "Ci::Bridge");
        let mut root = parent.clone();
        root["jobs"][0] = bridge;
        let mut linked = child.clone();
        linked["parent"]["bridge_id"] = json!(id);
        fs::write(&topology, format!("{root}\n{linked}\n")).unwrap();
        let report = preview(&mut import(&topology), supported);
        assert_eq!(report["counts"]["bridges"], 1);
        if !supported {
            assert_eq!(
                report["blockers"]["missing_or_unexpected_bridge_definition"],
                1
            );
            refused(&mut import(&topology));
        }
        assert_eq!(before_import(), before_locks);
    }

    // A repeated source cannot identify a parent or child. The same numeric
    // ID in a different partition remains a distinct source even if its IID collides.
    for (original, other, partition, new) in [
        (&parent, &child, 100, 1),
        (&child, &parent, 100, 1),
        (&parent, &child, 101, 3),
    ] {
        let mut repeated = scheduled.clone();
        repeated["partition_id"] = json!(partition);
        repeated["id"] = original["id"].clone();
        repeated["iid"] = original["iid"].clone();
        let log = &mut repeated["jobs"][0]["unarchived_trace"];
        log["partition_id"] = json!(partition);
        log["pipeline_id"] = original["id"].clone();
        for (first, last) in [(original, &repeated), (&repeated, original)] {
            fs::write(&topology, format!("{first}\n{other}\n{last}\n")).unwrap();
            let report = preview(&mut import(&topology), false);
            assert_eq!(report["blockers"], json!({"duplicate_pipeline_or_iid":1}));
            assert_eq!(report["counts"]["new_pipelines"], new);
            assert_eq!(before_import(), before_locks);
        }
    }
    for lone in [&parent, &child] {
        fs::write(&topology, format!("{lone}\n")).unwrap();
        refused(&mut import(&topology));
    }
    let mut wrong_child = child.clone();
    wrong_child["parent"]["bridge_id"] = json!(19);
    fs::write(&topology, format!("{parent}\n{wrong_child}\n")).unwrap();
    let report = preview(&mut import(&topology), false);
    assert_eq!(report["blockers"]["missing_bridge_job"], 1);
    refused(&mut import(&topology));
    wrong_child = child.clone();
    wrong_child["project_id"] = json!(94);
    fs::write(&topology, format!("{parent}\n{wrong_child}\n")).unwrap();
    refused(&mut import(&topology));
    wrong_child = child.clone();
    wrong_child["sha"] = json!(before);
    fs::write(&topology, format!("{parent}\n{wrong_child}\n")).unwrap();
    refused(&mut import(&topology));
    wrong_child = child.clone();
    wrong_child["id"] = json!(12);
    wrong_child["iid"] = json!(22);
    fs::write(&topology, format!("{parent}\n{child}\n{wrong_child}\n")).unwrap();
    refused(&mut import(&topology));

    fs::write(&topology, format!("{child}\n{parent}\n")).unwrap();
    let ready = preview(&mut import(&topology), true);
    assert_eq!(ready["counts"]["bridges"], 1);
    assert_eq!(ready["counts"]["unlocked_artifacts"], 1);
    let results: Value = serde_json::from_slice(&checked(&mut import(&topology))).unwrap();
    let root_id = results["pipelines"][0]["target_id"].as_i64().unwrap();
    let bridge_id = results["pipelines"][0]["jobs"]["18"].as_i64().unwrap();
    let child_id = results["pipelines"][1]["target_id"].as_i64().unwrap();
    let child_job_id = results["pipelines"][1]["jobs"]["19"].as_i64().unwrap();
    let family = format!(
        "SELECT NOT keep_latest_artifact,forge_ci_artifacts_released({child_id})
       FROM ci_pipelines WHERE id={root_id}"
    );
    assert_eq!(
        checked(Command::new("psql").args(["-XAt", "-d", db.dsn.as_str(), "-c", &family])),
        b"t|t\n"
    );
    write_locks(revision, 1, 77);
    assert_eq!(
        preview(&mut import(&topology), false)["blockers"]["artifact_lock_receipt_mismatch"],
        1
    );
    refused(&mut import(&topology));
    write_locks(revision, 77, 1);
    assert_eq!(results["pipelines"][0]["action"], "imported");
    assert_eq!(results["pipelines"][1]["action"], "imported");
    let before_family_replay = before_import();
    let replayed: Value = serde_json::from_slice(&checked(&mut import(&topology))).unwrap();
    for index in 0..2 {
        assert_eq!(replayed["pipelines"][index]["action"], "matched");
        assert_eq!(
            replayed["pipelines"][index]["target_id"],
            results["pipelines"][index]["target_id"]
        );
        assert_eq!(
            replayed["pipelines"][index]["jobs"],
            results["pipelines"][index]["jobs"]
        );
    }

    let variable_file = tempfile::NamedTempFile::new_in(root).unwrap();
    let value = "synthetic historical value";
    let check_history_absent = |text: &str| {
        assert!(!text.contains("HISTORY_TEST") && !text.contains(value));
    };
    let variables =
        json!([{"key":"HISTORY_TEST","value":value,"variable_type":"env_var","raw":false}]);
    let mut snapshot = json!([{
        "project_id":93,"partition_id":100,"pipeline_id":11,"sha":sha,"variables":variables
    }, {
        "project_id":93,"partition_id":100,"pipeline_id":10,"sha":sha,"variables":variables
    }]);
    let write_variables = |row: &Value| fs::write(variable_file.path(), row.to_string()).unwrap();
    let import_variables = || {
        let mut command = import(&topology);
        command
            .arg("--variables-snapshot")
            .arg(variable_file.path());
        command
    };
    let export_inventory = |change: &str| {
        write_inventory(&format!(
            "INSERT INTO p_ci_pipelines VALUES (93,100,10,20,'{sha}'),(93,100,11,21,'{sha}');
             INSERT INTO p_ci_builds VALUES (93,100,10,18,'Ci::Bridge'),(93,100,11,19,'Ci::Build');
             INSERT INTO p_ci_job_artifacts VALUES (93,100,19,40,3),(93,100,19,41,4),(94,100,19,42,1);
             {change}"
        ));
    };
    let strict = || {
        let mut command = import_variables();
        command.arg("--project-inventory").arg(&inventory);
        command
    };
    let unchanged = before_import();
    export_inventory("");
    write_variables(&json!([snapshot[0]]));
    assert_eq!(
        preview(&mut strict(), false)["blockers"]["missing_variable_snapshot"],
        1
    );
    refused(&mut strict());
    let mut explicit_empty = snapshot.clone();
    explicit_empty[1]["variables"] = json!([]);
    write_variables(&explicit_empty);
    assert_eq!(
        preview(&mut strict(), true)["counts"]["variable_snapshots"],
        2
    );
    let mut pending = child.clone();
    pending["status"] = json!("pending");
    pending["finished_at"] = Value::Null;
    pending["jobs"][0]["status"] = json!("pending");
    pending["jobs"][0]["finished_at"] = Value::Null;
    fs::write(&topology, format!("{pending}\n{parent}\n")).expect("write pending CI export");
    let report = preview(&mut strict(), false);
    assert_eq!(report["blockers"]["unsupported_job_state"], 1);
    assert_eq!(report["blockers"]["nonterminal_pipeline"], 1);
    for reason in [
        "pipeline_inventory_mismatch",
        "build_inventory_mismatch",
        "bridge_inventory_mismatch",
        "artifact_inventory_mismatch",
        "variable_pipeline_missing",
    ] {
        assert!(report["blockers"].get(reason).is_none(), "{reason}");
    }
    refused(&mut strict());
    write_variables(&json!([snapshot[1]]));
    assert_eq!(
        preview(&mut strict(), false)["blockers"]["missing_variable_snapshot"],
        1
    );
    let mut wrong_sha = explicit_empty.clone();
    wrong_sha[0]["sha"] = json!("a".repeat(40));
    assert_ne!(wrong_sha[0]["sha"], child["sha"]);
    write_variables(&wrong_sha);
    assert_eq!(
        preview(&mut strict(), false)["blockers"]["variable_pipeline_mismatch"],
        1
    );
    write_variables(&explicit_empty);
    export_inventory("UPDATE p_ci_job_artifacts SET job_id=18 WHERE id=40;");
    assert_eq!(
        preview(&mut strict(), false)["blockers"]["artifact_inventory_mismatch"],
        1
    );
    fs::write(&topology, format!("{child}\n{parent}\n")).expect("restore completed CI export");
    for (change, reason) in [
        (
            "UPDATE p_ci_pipelines SET id=12 WHERE id=11;",
            "pipeline_inventory_mismatch",
        ),
        (
            "UPDATE p_ci_builds SET commit_id=10 WHERE id=19;",
            "build_inventory_mismatch",
        ),
        (
            "UPDATE p_ci_builds SET partition_id=101 WHERE id=18;",
            "bridge_inventory_mismatch",
        ),
        (
            "UPDATE p_ci_job_artifacts SET job_id=18 WHERE id=40;",
            "artifact_inventory_mismatch",
        ),
        (
            "INSERT INTO p_ci_job_artifacts VALUES (93,101,99,44,2);",
            "artifact_inventory_mismatch",
        ),
    ] {
        export_inventory(change);
        assert_eq!(preview(&mut strict(), false)["blockers"][reason], 1);
        refused(&mut strict());
    }
    assert!(fs::write(&inventory, b"{}").is_ok());
    assert_eq!(
        preview(&mut strict(), false)["blockers"]["invalid_project_inventory"],
        1
    );
    assert_eq!(before_import(), unchanged);
    // Project variable flags must never be silently discarded on a pipeline snapshot.
    for flag in ["masked", "protected"] {
        let mut invalid = snapshot.clone();
        invalid[0]["variables"][0][flag] = json!(true);
        write_variables(&invalid);
        let report = preview(&mut import_variables(), false);
        assert_eq!(report["blockers"]["invalid_variable_snapshot"], 1);
        let output = import_variables().output().unwrap();
        assert!(!output.status.success());
        check_history_absent(&String::from_utf8_lossy(&output.stdout));
        check_history_absent(&String::from_utf8_lossy(&output.stderr));
    }
    snapshot[0]["sha"] = json!(before);
    write_variables(&snapshot);
    refused(&mut import_variables());
    snapshot[0]["sha"] = json!(sha);
    write_variables(&snapshot);
    assert_eq!(
        serde_json::from_slice::<Value>(&checked(&mut import_variables())).unwrap(),
        replayed
    );
    assert_eq!(
        serde_json::from_slice::<Value>(&checked(&mut import_variables())).unwrap(),
        replayed
    );
    assert_eq!(
        preview(&mut import_variables(), true)["counts"]["variable_snapshots"],
        2
    );
    snapshot[0]["variables"][0]["value"] = json!("changed value");
    write_variables(&snapshot);
    assert_eq!(
        preview(&mut import_variables(), false)["blockers"]["variable_receipt_differs_or_key_missing"],
        1
    );
    refused(&mut import_variables());
    snapshot[0]["variables"][0]["value"] = json!(value);
    write_variables(&snapshot);

    assert_eq!(before_import(), before_family_replay);
    // Check while the server is stopped so a delivery worker cannot consume outbox rows.
    let queued = checked(Command::new("psql").args([
        "-XAt",
        "-d",
        db.dsn.as_str(),
        "-c",
        "SELECT count(*) FROM pipeline_webhook_deliveries",
    ]));
    assert_eq!(std::str::from_utf8(&queued).unwrap().trim(), "0");

    let (app, base) = serve_with_hooks();
    let base = base.as_str();
    let reporter_auth = header(&reporter);
    let developer_auth = header(&developer);
    let outsider = header(&outsider);
    let project = "/api/v4/projects/93";
    let members = format!("{project}/members");
    let add_member = |auth: &str, level: i64| {
        let id = json_get(base, "/api/v4/user", auth)["id"].as_i64().unwrap();
        let member = json!({"user_id":id,"access_level":level}).to_string();
        let (status, _) = request(base, &members, &["-H", &owner, "--json", &member]);
        assert_eq!(status, 201);
        id
    };
    add_member(&reporter_auth, 20);
    let developer_id = add_member(&developer_auth, 30);
    let check_variables = |base: &str, path: &str| {
        assert!(json_get(base, path, &owner) == variables);
        // A Developer can write to the project but did not trigger this pipeline.
        let grant = json_get(base, &format!("{members}/{developer_id}"), &owner);
        assert_eq!(grant["access_level"], 30);
        let denied = |options: &[&str], expected: u16| {
            let (status, body) = request(base, path, options);
            assert_eq!(status, expected);
            check_history_absent(&body);
        };
        denied(&[], 401);
        denied(&["-H", &reporter_auth], 403);
        denied(&["-H", &developer_auth], 403);
        denied(&["-H", &outsider], 404);
    };
    let pipelines = json_get(base, &format!("{project}/pipelines"), &reporter_auth);
    assert_eq!(pipelines.as_array().unwrap().len(), 4);
    let filtered = json_get(
        base,
        &format!("{project}/pipelines?source=parent_pipeline"),
        &reporter_auth,
    );
    assert_eq!(filtered.as_array().unwrap().len(), 1);
    assert_eq!(filtered[0]["id"], child_id);
    assert_eq!(filtered[0]["iid"], 21);
    assert_eq!(filtered[0]["sha"], sha);
    let variable_api = format!("{project}/pipelines/{child_id}/variables");
    check_variables(base, &variable_api);
    let bridge_api = format!("{project}/pipelines/{root_id}/bridges");
    let bridges = json_get(base, &bridge_api, &reporter_auth);
    assert_eq!(bridges.as_array().unwrap().len(), 1);
    assert_eq!(bridges[0]["id"], bridge_id);
    assert_eq!(bridges[0]["downstream_pipeline"]["id"], child_id);
    assert_eq!(
        bridges[0]["downstream_pipeline"]["source"],
        "parent_pipeline"
    );
    let graph = json!({
        "query": "query ImportedGraph {
          project(fullPath: \"owner/history\") {
            parent: pipeline(iid: \"20\") {
              retryable downstream(first: 1) { nodes { id retryable sourceJob { name } } }
            }
            child: pipeline(iid: \"21\") { retryable upstream { id } }
          }
        }"
    })
    .to_string();
    let (status, body) = request(
        base,
        "/api/graphql",
        &[
            "-H",
            &owner,
            "-H",
            "Content-Type: application/json",
            "--data",
            &graph,
        ],
    );
    assert_eq!(status, 200);
    let response: Value = serde_json::from_str(&body).unwrap();
    assert!(response["errors"].is_null(), "{response}");
    let graph = &response["data"]["project"];
    assert_eq!(graph["parent"]["retryable"], false);
    assert_eq!(graph["child"]["retryable"], false);
    assert_eq!(
        graph["child"]["upstream"]["id"],
        format!("gid://gitlab/Ci::Pipeline/{root_id}")
    );
    assert_eq!(
        graph["parent"]["downstream"]["nodes"],
        json!([{
            "id":format!("gid://gitlab/Ci::Pipeline/{child_id}"),
            "retryable":false,"sourceJob":{"name":"dispatch_child"}
        }])
    );
    let child_jobs = json_get(
        base,
        &format!("{project}/pipelines/{child_id}/jobs"),
        &reporter_auth,
    );
    assert_eq!(child_jobs.as_array().unwrap().len(), 1);
    assert_eq!(child_jobs[0]["id"], child_job_id);
    assert_eq!(
        download(
            base,
            &format!("{project}/jobs/{child_job_id}/trace"),
            &reporter_auth,
            200
        ),
        trace
    );

    let schedule_api = format!("{project}/pipeline_schedules/{schedule_id}");
    assert_eq!(json_get(base, &schedule_api, &owner)["active"], false);
    let scheduled_runs = json_get(base, &format!("{schedule_api}/pipelines"), &owner);
    assert_eq!(scheduled_runs.as_array().unwrap().len(), 1);
    assert_eq!(scheduled_runs[0]["id"], scheduled_id);
    assert_eq!(scheduled_runs[0]["iid"], 19);
    assert_eq!(scheduled_runs[0]["source"], "schedule");
    let push_api = format!("{project}/pipelines/{push_id}");
    let rendered_push = json_get(base, &push_api, &reporter_auth);
    assert_eq!(rendered_push["iid"], 18);
    assert_eq!(rendered_push["source"], "push");
    assert_eq!(rendered_push["sha"], sha);
    assert_eq!(rendered_push["before_sha"], before);
    let pipeline_api = format!("{project}/pipelines/{local_pipeline}");
    let rendered = json_get(base, &pipeline_api, &reporter_auth);
    assert_eq!(rendered["id"], local_pipeline);
    assert_eq!(rendered["iid"], 17);
    assert_eq!(rendered["source"], "api");
    assert_eq!(rendered["sha"], sha);
    assert_eq!(rendered["ref"], "artifact-proof");
    assert_eq!(rendered["status"], "success");
    let jobs = json_get(base, &format!("{pipeline_api}/jobs"), &reporter_auth);
    assert_eq!(jobs.as_array().unwrap().len(), 1);
    assert_eq!(jobs[0]["id"], local_job);
    assert_eq!(jobs[0]["name"], "backup_artifact");
    assert_eq!(jobs[0]["queued_duration"].as_f64(), Some(0.0));
    assert_eq!(jobs[0]["duration"].as_f64(), Some(10.0));
    let job_api = format!("{project}/jobs/{local_job}");
    for (suffix, expected) in [
        ("artifacts", archive.as_slice()),
        ("trace", trace.as_slice()),
        ("artifacts?file_type=junit", junit.as_slice()),
    ] {
        for id in [local_job, push_job] {
            let path = format!("{project}/jobs/{id}/{suffix}");
            assert_eq!(download(base, &path, &reporter_auth, 200), expected);
            let denied = download(base, &path, &outsider, 404);
            assert!(denied != expected);
        }
    }
    let check_reports = |base: &str, pipeline: &str, job: i64| {
        let read = |endpoint: &str| {
            let path = format!("{pipeline}/{endpoint}");
            assert_eq!(request(base, &path, &["-H", &outsider]).0, 404);
            json_get(base, &path, &reporter_auth)
        };
        let detail = read("test_report");
        let summary = read("test_report_summary");
        assert_eq!(detail["total_count"], 2);
        assert_eq!(detail["success_count"], 2);
        assert_eq!(detail["total_time"], 0.375);
        let suite = &detail["test_suites"][0];
        assert_eq!(suite.get("suite_error"), Some(&Value::Null));
        // The report orders successful cases by decreasing duration.
        assert_eq!(suite["test_cases"][0]["name"], "second");
        assert_eq!(suite["test_cases"][1]["name"], "retained");
        assert_eq!(summary["test_suites"][0]["build_ids"], json!([job]));
        assert_eq!(summary["total"].get("suite_error"), Some(&Value::Null));
        assert_eq!(summary["total"]["success"], 2);
        assert_eq!(summary["total"]["time"], 0.375);
    };
    check_reports(base, &pipeline_api, local_job);
    for path in [
        format!("{job_api}/retry"),
        format!("{pipeline_api}/retry"),
        format!("{push_api}/retry"),
        format!("{project}/pipelines/{root_id}/retry"),
        format!("{project}/pipelines/{child_id}/retry"),
        format!("{project}/pipelines/{scheduled_id}/retry"),
    ] {
        let (status, response) = request(base, &path, &["-H", &owner, "-X", "POST"]);
        assert_eq!(status, 403, "{path}");
        assert!(
            response.contains("Imported CI history cannot be executed"),
            "{path}"
        );
    }
    assert_eq!(
        json_get(base, &format!("{pipeline_api}/jobs"), &reporter_auth)
            .as_array()
            .unwrap()
            .len(),
        1
    );
    assert_eq!(before_import(), before_family_replay);
    assert_eq!(
        request(
            base,
            &format!("{job_api}/artifacts"),
            &["-H", &owner, "-X", "DELETE"]
        )
        .0,
        204
    );
    let child_path = format!("{project}/pipelines/{child_id}");
    for (auth, expected) in [(&reporter_auth, 403), (&owner, 204)] {
        let (status, _) = request(base, &child_path, &["-H", auth, "-X", "DELETE"]);
        assert_eq!(status, expected);
    }
    drop(app);
    let after_removal = before_import();
    assert_eq!(
        serde_json::from_slice::<Value>(&checked(&mut import(&source))).unwrap(),
        replay
    );
    let after_delete: Value = serde_json::from_slice(&checked(&mut import_variables())).unwrap();
    assert_eq!(after_delete["pipelines"][0]["action"], "matched");
    assert_eq!(after_delete["pipelines"][1]["action"], "removed");
    assert!(after_delete["pipelines"][1]["target_id"].is_null());
    assert_eq!(before_import(), after_removal);
    let (app, base) = serve_with_hooks();
    let bridge_after_delete = json_get(&base, &bridge_api, &reporter_auth);
    assert!(bridge_after_delete[0]["downstream_pipeline"].is_null());
    download(
        &base,
        &format!("{job_api}/artifacts?file_type=junit"),
        &reporter_auth,
        404,
    );
    // A live status in another project still occupies a globally shared job ID.
    // The target must remain free of live pipelines until its history is imported.
    let post = |base: &str, path: &str, data: Value| {
        let (status, body) = request(base, path, &["-H", &owner, "--json", &data.to_string()]);
        assert_eq!(status, 201);
        serde_json::from_str::<Value>(&body).unwrap()
    };
    let other = post(
        &base,
        "/api/v4/projects",
        json!({"name":"external-checks","initialize_with_readme":true,"default_branch":"main"}),
    );
    let other = format!("/api/v4/projects/{}", other["id"]);
    let head = json_get(&base, &format!("{other}/repository/commits/main"), &owner);
    let external = post(
        &base,
        &format!("{other}/statuses/{}", head["id"].as_str().unwrap()),
        json!({"state":"success","name":"external-check"}),
    );
    drop(app);

    let numeric_snapshot = root.join("numeric-history.ndjson");
    let mut numeric = pipeline.clone();
    numeric["id"] = json!(81);
    numeric["iid"] = json!(41);
    numeric["tag"] = json!(true);
    numeric["sha"] = json!(before);
    numeric["started_at"] = json!(null);
    numeric["finished_at"] = json!("2026-01-02T03:04:16Z");
    numeric["updated_at"] = numeric["finished_at"].clone();
    numeric["jobs"][0]["id"] = json!(91);
    numeric["jobs"][0]["tag"] = json!(true);
    numeric["jobs"][0]["tag_list"] = json!(["runner-x, linux ", "", "runner-x"]);
    numeric["jobs"][0]["artifacts_expire_at"] = json!("2099-01-02T03:04:15Z");
    numeric["jobs"][0]["artifacts"][0]["expires_at"] = json!("2099-01-02T03:04:15Z");
    numeric["jobs"][0]["artifacts"][0]["locked"] = json!(77);
    numeric["jobs"][0]["artifacts"]
        .as_array_mut()
        .unwrap()
        .push(asset(99, 2, Some(3), "metadata.gz", b"metadata"));
    let mut other_partition = numeric.clone();
    other_partition["partition_id"] = json!(101);
    other_partition["iid"] = json!(42);
    let preserve = || {
        let mut command = import(&numeric_snapshot);
        command.arg("--preserve-source-ids");
        command
    };
    let before_tag = before_import();
    let mut mixed = numeric.clone();
    mixed["jobs"][0]["artifacts"][2]["expires_at"] = json!("2099-01-02T03:04:15Z");
    // The first file establishes the root lock. Report the file that disagrees.
    for (id, kind, size) in [(5, 4, junit.len()), (3, 1, archive.len())] {
        fs::write(&numeric_snapshot, format!("{mixed}\n")).unwrap();
        let report = preview(&mut preserve(), false);
        assert_eq!(report["blockers"]["conflicting_artifact_locks"], 1);
        assert_eq!(
            report["examples"],
            json!([{"reason":"conflicting_artifact_locks","source_id":id,
                "artifact_type":kind,"store":1,"access":0,"size":size}])
        );
        refused(&mut preserve());
        mixed["jobs"][0]["artifacts"]
            .as_array_mut()
            .unwrap()
            .swap(0, 2);
    }
    // A late conflict must count without annotating an unrelated last example.
    let prefix = "{\"id\":123}\n".repeat(100);
    fs::write(&numeric_snapshot, format!("{prefix}{mixed}\n")).unwrap();
    let capped = preview(&mut preserve(), false);
    assert_eq!(capped["blockers"]["conflicting_artifact_locks"], 1);
    assert_eq!(capped["blockers"]["invalid_pipeline_record"], 100);
    assert_eq!(
        capped["examples"],
        Value::Array(vec![
            json!({"reason":"invalid_pipeline_record","source_id":123});
            100
        ])
    );
    assert_eq!(before_import(), before_tag);
    let mut newer = push.clone();
    newer["id"] = json!(83);
    newer["iid"] = json!(42);
    newer["jobs"][0]["id"] = json!(93);
    // A branch of the same name must not release a tag.
    fs::write(&numeric_snapshot, format!("{numeric}\n{newer}\n")).unwrap();
    assert_eq!(
        preview(&mut preserve(), true)["counts"]["locked_artifacts"],
        1
    );
    newer["tag"] = json!(true);
    newer["jobs"][0]["tag"] = json!(true);
    newer["sha"] = json!(before);
    newer["source"] = json!(5);
    newer["before_sha"] = numeric["before_sha"].clone();
    fs::write(&numeric_snapshot, format!("{numeric}\n{newer}\n")).unwrap();
    assert_eq!(
        preview(&mut preserve(), false)["blockers"]["superseded_artifact_lock"],
        1
    );
    refused(&mut preserve());
    assert_eq!(before_import(), before_tag);

    let mut mistaken = numeric.clone();
    mistaken["sha"] = json!(sha);
    fs::write(&numeric_snapshot, format!("{mistaken}\n")).unwrap();
    refused(&mut preserve());
    mistaken = numeric.clone();
    mistaken["project_id"] = json!(94);
    fs::write(&numeric_snapshot, format!("{mistaken}\n")).unwrap();
    refused(&mut preserve());
    fs::write(&numeric_snapshot, format!("{numeric}\n{other_partition}\n")).unwrap();
    refused(&mut preserve());
    other_partition["id"] = json!(82);
    fs::write(&numeric_snapshot, format!("{numeric}\n{other_partition}\n")).unwrap();
    refused(&mut preserve());

    let mut occupied = numeric.clone();
    occupied["id"] = json!(local_pipeline);
    fs::write(&numeric_snapshot, format!("{occupied}\n")).unwrap();
    refused(&mut preserve());
    occupied["id"] = json!(81);
    occupied["jobs"][0]["id"] = json!(local_job);
    fs::write(&numeric_snapshot, format!("{occupied}\n")).unwrap();
    refused(&mut preserve());
    occupied["jobs"][0]["id"] = json!(7);
    fs::write(&numeric_snapshot, format!("{occupied}\n")).unwrap();
    refused(&mut preserve());

    occupied["jobs"][0]["id"] = external["id"].clone();
    fs::write(&numeric_snapshot, format!("{occupied}\n")).unwrap();
    let collision = preserve().output().unwrap();
    assert!(!collision.status.success());
    assert!(String::from_utf8_lossy(&collision.stderr).contains("external commit status"));

    fs::write(&numeric_snapshot, format!("{numeric}\n")).unwrap();
    assert_eq!(
        preview(&mut preserve(), true)["counts"]["skipped_metadata"],
        1
    );
    let preserved: Value = serde_json::from_slice(&checked(&mut preserve())).unwrap();
    assert_eq!(preserved["skipped_metadata"], 1);
    assert_eq!(preserved["pipelines"][0]["target_id"], 81);
    assert_eq!(preserved["pipelines"][0]["jobs"]["91"], 91);
    // A replay must not silently reuse an import with different runner tags.
    let mut changed_tags = numeric.clone();
    changed_tags["jobs"][0]["tag_list"] = json!(["private-tag-mismatch"]);
    fs::write(&numeric_snapshot, format!("{changed_tags}\n")).unwrap();
    let changed = preview(&mut preserve(), false);
    assert_eq!(changed["blockers"]["source_pipeline_changed"], 1);
    assert!(!changed.to_string().contains("private-tag-mismatch"));
    let rejected = preserve().output().unwrap();
    assert!(!rejected.status.success());
    assert!(!String::from_utf8_lossy(&rejected.stderr).contains("private-tag-mismatch"));
    fs::write(&numeric_snapshot, format!("{numeric}\n")).unwrap();
    let replayed: Value = serde_json::from_slice(&checked(&mut import(&numeric_snapshot))).unwrap();
    assert_eq!(replayed["skipped_metadata"], 1);
    assert_eq!(replayed["pipelines"][0]["target_id"], 81);
    assert_eq!(replayed["pipelines"][0]["jobs"]["91"], 91);
    assert_eq!(replayed["pipelines"][0]["action"], "matched");
    let next = checked(Command::new("psql").args([
        "-XAt",
        "-d",
        db.dsn.as_str(),
        "-c",
        "SELECT nextval('ci_pipelines_id_seq'),nextval('ci_jobs_id_seq')",
    ]));
    let next = std::str::from_utf8(&next).unwrap().trim();
    assert_eq!(next, "82|92");
    let sql = |db: &Postgres, statement: &str| {
        String::from_utf8(checked(Command::new("psql").args([
            "-XAt",
            "-d",
            db.dsn.as_str(),
            "-c",
            statement,
        ])))
        .unwrap()
        .trim()
        .to_owned()
    };
    let path = repos.join(format!(
        "{}.git",
        sql(&db, "SELECT id FROM public.forge_projects WHERE api_id=93")
    ));
    let original = String::from_utf8(checked(
        git()
            .arg("--git-dir")
            .arg(&path)
            .args(["rev-parse", "refs/tags/artifact-proof"]),
    ))
    .unwrap();
    let point_tag = |target: &str| {
        checked(git().arg("--git-dir").arg(&path).args([
            "update-ref",
            "refs/tags/artifact-proof",
            target,
        ]));
    };
    point_tag(sha);
    assert_eq!(
        preview(&mut preserve(), false)["blockers"]["tag_missing_or_moved"],
        1
    );
    refused(&mut preserve());
    point_tag(original.trim());
    // The child was deleted. Keep a historical snapshot on the tag through restore.
    write_variables(&json!([{
        "project_id":93,"partition_id":100,"pipeline_id":81,"sha":before,"variables":variables
    }]));
    checked(
        preserve()
            .arg("--variables-snapshot")
            .arg(variable_file.path()),
    );
    // Observe the scheduler separately from the accounts exercising project permissions.
    let operator = credentials(&db, "operator");
    checked(db.forge().args(["grant-instance-admin", "operator"]));
    let operator_auth = header(&operator);
    // Age one imported row while the server is stopped. Collection must happen
    // in the coordinator's first cycle, without calling the delete endpoint.
    let age_push_artifact = |database: &Postgres, kind: &str, deadline: &str| {
        let update = format!(
            "UPDATE ci_job_artifacts SET expires_at=now()-interval '1 second'
             WHERE job_id={push_job} AND file_type='{kind}' AND expires_at='{deadline}'
             AND forge_ci_artifacts_released({push_id})
             AND (file_type='archive' OR NOT EXISTS (
                 SELECT FROM ci_job_artifacts WHERE job_id={push_job} AND file_type='archive'
             )) RETURNING file_type"
        );
        assert_eq!(
            checked(Command::new("psql").args([
                "-XqAt",
                "-d",
                database.dsn.as_str(),
                "-c",
                &update
            ])),
            format!("{kind}\n").as_bytes()
        );
    };
    let observe = |base: &str, database: &Postgres, before_restore: bool| {
        let url = format!("{project}/jobs/{scheduled_job}/trace");
        let downloaded = download(base, &url, &reporter_auth, 200);
        assert!(downloaded == live_trace);
        download(base, &url, &outsider, 404);
        let path = format!("{project}/pipelines/81");
        let historical = format!("{path}/variables");
        check_variables(base, &historical);
        wait_for(15, "schedule and CI worker cycles", || {
            let (code, body) =
                request(base, "/api/v4/admin/worker_status", &["-H", &operator_auth]);
            // Worker sampling has a separate, bounded timeout.
            if code == 503 {
                return None;
            }
            assert_eq!(code, 200);
            let status: Value = serde_json::from_str(&body).unwrap();
            assert_eq!(status["phase"], "serving");
            assert_eq!(status["workers_paused"], false);
            for name in ["schedule", "ci"] {
                let queue = &status["queues"][name];
                assert_eq!(queue["depth"], 0);
                queue["last_success_unix_seconds"]
                    .as_i64()
                    .filter(|t| *t > 0)?;
            }
            Some(())
        });
        assert_eq!(
            json_get(base, "/api/v4/user", &outsider)["username"],
            "outsider"
        );
        let retention = "SELECT p.keep_latest_artifact,forge_ci_artifacts_released(p.id),
            a.expires_at='2099-01-02T03:04:15Z'::timestamptz,a.expires_at<=statement_timestamp()
            FROM ci_pipelines p JOIN ci_jobs j ON j.pipeline_id=p.id
            JOIN ci_job_artifacts a ON a.job_id=j.id AND a.file_type='archive' WHERE p.id=81 AND j.id=91";
        assert_eq!(
            checked(Command::new("psql").args([
                "-XAt",
                "-d",
                database.dsn.as_str(),
                "-c",
                retention
            ])),
            if before_restore {
                b"t|f|t|f\n"
            } else {
                b"t|f|f|t\n"
            }
        );
        let job = format!("{project}/jobs/{push_job}");
        let detail = json_get(base, &job, &reporter_auth);
        assert_eq!(detail["tag_list"], json!([]));
        assert_eq!(detail["tag"], false);
        assert_eq!(detail["ref"], "artifact-proof");
        assert_eq!(detail["pipeline"]["id"], push_id);
        assert_eq!(detail["pipeline"]["iid"], 18);
        assert_eq!(detail["pipeline"]["sha"], sha);
        assert!(detail.get("artifacts_file").is_none());
        let mut kinds: Vec<_> = detail["artifacts"]
            .as_array()
            .unwrap()
            .iter()
            .map(|item| item["file_type"].as_str().unwrap())
            .collect();
        kinds.sort_unstable();
        if before_restore {
            assert_eq!(kinds, ["junit", "trace"]);
        } else {
            assert_eq!(kinds, ["trace"]);
        }
        for (suffix, expected) in [
            ("artifacts", None),
            (
                "artifacts?file_type=junit",
                before_restore.then_some(junit.as_slice()),
            ),
            ("trace", Some(trace.as_slice())),
        ] {
            let url = format!("{job}/{suffix}");
            if let Some(bytes) = expected {
                assert_eq!(download(base, &url, &reporter_auth, 200), bytes);
            } else {
                download(base, &url, &reporter_auth, 404);
            }
            download(base, &url, &outsider, 404);
        }
        let schedule = json_get(base, &schedule_api, &owner);
        assert_eq!(schedule["active"], false);
        assert_eq!(schedule["next_run_at"], "2000-01-01T00:00:00.000Z");
        let run = json_get(base, &path, &reporter_auth);
        assert_eq!(run["id"], 81);
        assert_eq!(run["iid"], 41);
        assert_eq!(run["ref"], "artifact-proof");
        assert_eq!(run["tag"], true);
        assert_eq!(run["sha"], before);
        assert_eq!(run["status"], "success");
        assert!(run["started_at"].is_null());
        assert!(
            run["finished_at"]
                .as_str()
                .unwrap()
                .starts_with("2026-01-02T03:04:16")
        );
        // A job started, but the source pipeline has no start time and finished one second later.
        assert_eq!(run["queued_duration"].as_f64(), Some(11.0));
        let query = json!({
            "query": "query ImportedTiming {
              project(fullPath: \"owner/history\") {
                branch: pipeline(iid: \"18\") { sha refPath }
                tag: pipeline(iid: \"41\") { sha refPath finishedAt queuedDuration }
                jobs { nodes { id tags pipeline { iid } } }
              }
            }"
        })
        .to_string();
        let (status, body) = request(
            base,
            "/api/graphql",
            &["-H", &reporter_auth, "--json", &query],
        );
        assert_eq!(status, 200);
        let response: Value = serde_json::from_str(&body).unwrap();
        assert!(response["errors"].is_null());
        let graph = &response["data"]["project"];
        // The GraphQL inventory keeps the original order of the distinct runner tags.
        let tagged = graph["jobs"]["nodes"]
            .as_array()
            .unwrap()
            .iter()
            .find(|job| job["id"] == "gid://gitlab/Ci::Build/91")
            .unwrap();
        assert_eq!(tagged["pipeline"]["iid"], "41");
        assert!(tagged["tags"] == json!(["runner-x", "linux"]));
        // Compare historical rows with the restored Git refs. The annotated tag peels to the parent.
        for (kind, key, ref_path, expected) in [
            ("branches", "branch", "refs/heads/artifact-proof", sha),
            ("tags", "tag", "refs/tags/artifact-proof", before),
        ] {
            let url = format!("{project}/repository/{kind}/artifact-proof");
            let reference = json_get(base, &url, &reporter_auth);
            assert_eq!(reference["commit"]["id"], expected);
            assert_eq!(graph[key]["refPath"], ref_path);
            assert_eq!(graph[key]["sha"], expected);
        }
        let timing = &graph["tag"];
        assert_eq!(timing["finishedAt"], "2026-01-02T03:04:16Z");
        assert_eq!(timing["queuedDuration"].as_f64(), Some(11.0));
        let jobs = json_get(base, &format!("{path}/jobs"), &reporter_auth);
        assert_eq!(jobs.as_array().unwrap().len(), 1);
        assert_eq!(jobs[0]["id"], 91);
        check_reports(base, &path, 91);
        let tag_detail = json_get(base, &format!("{project}/jobs/91"), &reporter_auth);
        for saved in [&jobs[0], &tag_detail] {
            assert_eq!(saved["tag_list"], json!(["linux", "runner-x"]));
        }
        assert_eq!(jobs[0]["tag"], true);
        assert_eq!(jobs[0]["artifacts_file"]["size"], archive.len());
        assert!(
            jobs[0]["artifacts_expire_at"]
                .as_str()
                .unwrap()
                .starts_with("2099-01-02")
        );
        for (suffix, bytes) in [
            ("artifacts", archive.as_slice()),
            ("artifacts?file_type=junit", junit.as_slice()),
            ("trace", trace.as_slice()),
        ] {
            let url = format!("{project}/jobs/91/{suffix}");
            assert_eq!(download(base, &url, &reporter_auth, 200), bytes);
            download(base, &url, &outsider, 404);
        }
        for url in [
            format!("{project}/jobs/91/retry"),
            format!("{path}/retry"),
            format!("{project}/pipelines/{root_id}/cancel"),
            format!("{project}/jobs/{bridge_id}/retry"),
            format!("{project}/jobs/{bridge_id}/play"),
            format!("{project}/pipelines/{scheduled_id}/retry"),
            format!("{project}/jobs/{scheduled_job}/retry"),
            format!("{project}/jobs/{scheduled_job}/play"),
        ] {
            let (status, body) = request(base, &url, &["-H", &owner, "-X", "POST"]);
            assert_eq!(status, 403, "{url}");
            assert!(
                body.contains("Imported CI history cannot be executed"),
                "{url}"
            );
        }
        // A direct bridge retry must not recreate the locally deleted child.
        let bridges = json_get(base, &bridge_api, &reporter_auth);
        assert_eq!(bridges.as_array().unwrap().len(), 1);
        assert_eq!(bridges[0]["id"], bridge_id);
        assert_eq!(bridges[0]["status"], "success");
        assert_eq!(bridges[0].get("downstream_pipeline"), Some(&Value::Null));
        assert_eq!(request(base, &child_path, &["-H", &owner]).0, 404);
    };
    let idle = |db: &Postgres| {
        // The API, push, schedule, parent and tag remain. The child was deleted.
        // Scope the count to the imported project, excluding the external status fixture.
        // A worker can drain an outbox before the count. In this isolated database
        // no delivery ID should be allocated, and the two nextval probes above
        // must remain the last pipeline and job allocations across restore.
        let statement = "SELECT count(DISTINCT p.id),count(j.id),
            bool_and(p.imported_history AND p.status='success' AND j.id IS NOT NULL AND j.status='success'),
            (SELECT count(*) FROM pipeline_webhook_deliveries),
            (SELECT count(*) FROM integration_deliveries),
            (SELECT count(*) FROM system_webhook_deliveries),
            (SELECT count(*) FROM delivery_effects),
            (SELECT count(*) FROM project_webhook_events),
            (SELECT count(*) FROM system_webhook_events),
            (SELECT count(*) FROM integration_hook_logs),
            (SELECT count(*) FROM ci_pipeline_schedule_plays),
            (SELECT is_called FROM pipeline_webhook_deliveries_id_seq),
            (SELECT is_called FROM integration_deliveries_id_seq),
            (SELECT is_called FROM system_webhook_deliveries_id_seq),
            (SELECT last_value FROM ci_pipelines_id_seq WHERE is_called),
            (SELECT last_value FROM ci_jobs_id_seq WHERE is_called)
            FROM ci_pipelines p JOIN public.forge_projects r ON r.id=p.project_id
            LEFT JOIN ci_jobs j ON j.pipeline_id=p.id WHERE r.api_id=93";
        assert_eq!(
            sql(db, statement),
            format!("5|5|t|0|0|0|0|0|0|0|0|f|f|f|{next}")
        );
    };
    idle(&db);
    age_push_artifact(&db, "archive", zip_deadline);
    let (app, base) = serve_with_hooks();
    observe(&base, &db, true);
    drop(app);
    idle(&db);
    let snapshot = root.join("backup");
    checked(
        db.forge()
            .args(["backup", "--repos"])
            .arg(&repos)
            .arg("--destination")
            .arg(&snapshot),
    );
    let fresh = root.join("fresh");
    fs::create_dir(&fresh).unwrap();
    let restored = Postgres::start(&fresh);
    checked(
        restored
            .forge()
            .args(["restore", "--source"])
            .arg(snapshot)
            .arg("--repos")
            .arg(fresh.join("repos")),
    );
    idle(&restored);
    age_push_artifact(&restored, "junit", junit_deadline);
    // Both files are now due. The latest successful tag must keep its ZIP
    // while the released branch loses its JUnit report in the same cycle.
    let age_tag = "UPDATE ci_job_artifacts a SET expires_at=now()-interval '1 second'
        FROM ci_jobs j JOIN ci_pipelines p ON p.id=j.pipeline_id
        WHERE a.job_id=j.id AND j.id=91 AND p.id=81 AND p.tag AND a.file_type='archive'
          AND a.expires_at='2099-01-02T03:04:15Z' AND p.keep_latest_artifact
          AND NOT forge_ci_artifacts_released(p.id) RETURNING a.file_type";
    assert_eq!(
        checked(Command::new("psql").args(["-XqAt", "-d", restored.dsn.as_str(), "-c", age_tag])),
        b"archive\n"
    );
    // Every server start replaces app.log. Check it before starting another worker.
    let stop_and_check_log = |app| {
        drop(app);
        check_history_absent(&fs::read_to_string(fresh.join("app.log")).unwrap());
    };
    let (app, base) = serve(restored.forge(), &fresh);
    observe(&base, &restored, false);

    // Check both sides of replay with the worker stopped so it cannot mask a reinserted file.
    stop_and_check_log(app);
    let remaining = format!("SELECT count(*) FROM ci_job_artifacts WHERE job_id={push_job}");
    let expired = || {
        idle(&restored);
        assert_eq!(sql(&restored, &remaining), "0");
    };
    expired();
    let mut retry = import_at(&restored, &fresh.join("repos"), &source);
    assert_eq!(
        serde_json::from_slice::<Value>(&checked(&mut retry)).unwrap(),
        replay
    );
    expired();
    // The tag has a separate receipt and variable snapshot. Its overdue ZIP is still locked.
    let mut retry_tag = import_at(&restored, &fresh.join("repos"), &numeric_snapshot);
    retry_tag
        .args(["--preserve-source-ids", "--variables-snapshot"])
        .arg(variable_file.path());
    assert_eq!(
        serde_json::from_slice::<Value>(&checked(&mut retry_tag)).unwrap(),
        replayed
    );
    expired();
    let (app, base) = serve(restored.forge(), &fresh);
    observe(&base, &restored, false);

    // Keep a readable historical snapshot on the same ref and commit as a
    // deliberately new pipeline. Only inspect the coordinator response.
    let history = format!("{project}/pipelines/{root_id}/variables");
    check_variables(&base, &history);
    // Deleting the hook also deletes its delivery history.
    idle(&restored);
    let hook = format!("{project}/hooks/{hook_id}");
    assert_eq!(
        request(&base, &hook, &["-H", &owner, "-X", "DELETE"]).0,
        204
    );
    let runner = post(
        &base,
        "/api/v4/user/runners",
        json!({"runner_type":"project_type","project_id":93,"run_untagged":true}),
    );
    // Inspect the coordinator response without executing the job or logging its credentials.
    let mut input = tempfile::NamedTempFile::new().unwrap();
    serde_json::to_writer(
        &mut input,
        &json!({"token":runner["token"],"system_id":"s_abcdef123456","info":{
            "name":"gitlab-runner","version":"19.6.0","platform":"linux","architecture":"amd64"
        }}),
    )
    .unwrap();
    let body_file = format!("@{}", input.path().display());
    let claim = || request(&base, "/api/v4/jobs/request", &["--json", &body_file]);
    assert_eq!(claim().0, 204);
    idle(&restored);

    // The importer refuses new history as soon as a live pipeline exists.
    stop_and_check_log(app);
    // A job can leave the queue without ever starting. Import those timestamps
    // after the restore and ensure replay keeps the same terminal queue interval.
    let mut canceled = pipeline.clone();
    canceled["id"] = json!(101);
    canceled["iid"] = json!(97);
    canceled["status"] = json!("canceled");
    canceled["started_at"] = Value::Null;
    let queued = |id: i64, status: &str, queued_at: Option<&str>| {
        let mut entry = pipeline["jobs"][0].clone();
        entry["id"] = json!(id);
        entry["name"] = json!(format!("never-started-{id}"));
        entry["status"] = json!(status);
        entry["queued_at"] = json!(queued_at);
        entry["started_at"] = Value::Null;
        entry["artifacts"] = json!([]);
        entry
    };
    canceled["jobs"] = json!([
        queued(1011, "canceled", Some("2026-01-02T03:04:13.765433Z")),
        queued(1012, "canceled", Some(finished)),
        queued(1013, "skipped", None),
        queued(1014, "skipped", Some("2026-01-02T03:04:13Z")),
    ]);
    let waiting = root.join("waiting.ndjson");
    fs::write(&waiting, format!("{canceled}\n")).unwrap();
    let read_receipt = || {
        let mut command = import_at(&restored, &fresh.join("repos"), &waiting);
        let result: Value = serde_json::from_slice(&checked(&mut command)).unwrap();
        result["pipelines"][0].clone()
    };
    let saved = read_receipt();
    assert_eq!(saved["action"], "imported");
    let check_queue_times = |base: &str| {
        let path = format!("{project}/pipelines/{}/jobs", saved["target_id"]);
        let listed = json_get(base, &path, &reporter_auth);
        let listed = listed.as_array().unwrap();
        assert_eq!(listed.len(), 4);
        for (source_id, status, seconds) in [
            ("1011", "canceled", Some(1.234567)),
            ("1012", "canceled", Some(0.0)),
            ("1013", "skipped", None),
            ("1014", "skipped", Some(2.0)),
        ] {
            let id = &saved["jobs"][source_id];
            let item = listed.iter().find(|entry| entry["id"] == *id).unwrap();
            let detail = json_get(base, &format!("{project}/jobs/{id}"), &reporter_auth);
            for row in [item, &detail] {
                assert_eq!(row["status"], status);
                assert_eq!(row.get("started_at"), Some(&Value::Null));
                assert_eq!(row.get("duration"), Some(&Value::Null));
                let wait = row.get("queued_duration").unwrap();
                if let Some(seconds) = seconds {
                    assert_eq!(wait.as_f64(), Some(seconds));
                } else {
                    assert!(wait.is_null());
                }
            }
        }
    };
    let (app, base) = serve(restored.forge(), &fresh);
    check_queue_times(&base);
    stop_and_check_log(app);
    let matched = read_receipt();
    assert_eq!(matched["action"], "matched");
    assert_eq!(matched["target_id"], saved["target_id"]);
    assert_eq!(matched["jobs"], saved["jobs"]);
    let (app, base) = serve(restored.forge(), &fresh);
    check_queue_times(&base);
    let claim = || request(&base, "/api/v4/jobs/request", &["--json", &body_file]);
    assert_eq!(claim().0, 204);

    // Exercise both the tag commit and the exact branch and commit of the restored parent.
    let fresh_job = |reference: &str, expected_sha: &str, historical_id: i64| {
        let pipeline = post(
            &base,
            &format!("{project}/pipeline"),
            json!({"ref":reference}),
        );
        assert_eq!(pipeline["sha"], expected_sha);
        assert_ne!(pipeline["id"], historical_id);
        let current = format!("{project}/pipelines/{}/variables", pipeline["id"]);
        assert!(json_get(&base, &current, &owner) == json!([]));
        let jobs = json_get(
            &base,
            &format!("{project}/pipelines/{}/jobs", pipeline["id"]),
            &owner,
        );
        assert_eq!(jobs.as_array().unwrap().len(), 1);
        assert_eq!(jobs[0]["name"], "fresh");
        let job: Value = wait_for(10, "a new CI job", || {
            let (status, body) = claim();
            if status == 204 {
                return None;
            }
            assert_eq!(status, 201);
            Some(serde_json::from_str(&body).unwrap())
        });
        assert_eq!(job["id"], jobs[0]["id"]);
        assert_eq!(job["job_info"]["pipeline_id"], pipeline["id"]);
        assert_eq!(job["git_info"]["sha"], expected_sha);
        let vars = job["variables"].as_array().unwrap();
        assert!(
            vars.iter()
                .any(|v| v["key"] == "CURRENT_TEST" && v["value"] == "fresh")
        );
        assert!(
            !vars
                .iter()
                .any(|v| v["key"] == "HISTORY_TEST" || v["value"] == value)
        );
        check_history_absent(&job.to_string());
        job
    };
    fresh_job("refs/heads/artifact-proof", sha, root_id);
    let job = fresh_job("fresh-job", before, 81);

    // Write one synthetic line via the runner protocol. No script runs.
    let id = job["id"].as_i64().unwrap();
    let mut auth = tempfile::NamedTempFile::new().unwrap();
    writeln!(auth, "JOB-TOKEN: {}", job["token"].as_str().unwrap()).unwrap();
    let (code, _) = request(
        &base,
        &format!("/api/v4/jobs/{id}/trace"),
        &[
            "-X",
            "PATCH",
            "-H",
            &header(&auth),
            "-H",
            "Content-Range: 0-4",
            "--data-binary",
            "fresh",
        ],
    );
    assert_eq!(code, 202);
    let trace = format!("{project}/jobs/{id}/trace");
    assert!(download(&base, &trace, &reporter_auth, 200) == b"fresh");
    download(&base, &trace, &outsider, 404);
    stop_and_check_log(app);
}
