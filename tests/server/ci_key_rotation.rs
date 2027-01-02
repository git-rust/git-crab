use super::{Postgres, assert_ready, checked, request, serve};
use serde_json::{Value, json};
use std::{fs, io::Write, os::unix::fs::MetadataExt, process::Output};

fn private_request(
    base: &str,
    path: &str,
    headers: &tempfile::NamedTempFile,
    body: Option<Value>,
    status: u16,
) -> Value {
    let auth_file = format!("@{}", headers.path().display());
    let mut options = vec!["-H", auth_file.as_str()];
    let data = body.map(|body| {
        let mut file = tempfile::NamedTempFile::new().unwrap();
        serde_json::to_writer(&mut file, &body).unwrap();
        file
    });
    let body_file = data
        .as_ref()
        .map(|file| format!("@{}", file.path().display()));
    if let Some(body_file) = body_file.as_deref() {
        options.extend([
            "-H",
            "Content-Type: application/json",
            "--data-binary",
            body_file,
        ]);
    }
    let (observed, reply) = request(base, path, &options);
    assert_eq!(observed, status, "unexpected private API status");
    serde_json::from_str(&reply).expect("valid JSON response")
}

fn safe_output(output: &Output, success: bool, secrets: &[&[u8]]) {
    assert_eq!(
        output.status.success(),
        success,
        "unexpected command status"
    );
    assert!(
        [&output.stdout, &output.stderr].into_iter().all(|stream| {
            secrets
                .iter()
                .all(|secret| !stream.windows(secret.len()).any(|bytes| bytes == *secret))
        }),
        "fixture secret appeared in command output"
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn rotates_ci_key_offline_and_resumes_after_database_commit() {
    let scratch = tempfile::tempdir().unwrap();
    let root = scratch.path();
    let postgres = Postgres::start(root);
    let repos = root.join("repos");
    let active = repos.join(".forge-ci-variable-key");
    let pending = repos.join(".forge-ci-variable-key-next");
    let credential = checked(postgres.forge().args(["create-user", "alice"]));
    let token = std::str::from_utf8(&credential).unwrap().trim();
    let mut headers = tempfile::NamedTempFile::new().unwrap();
    writeln!(headers, "PRIVATE-TOKEN: {token}").unwrap();
    let project_value = format!("project-secret-{}", uuid::Uuid::new_v4().simple());
    let schedule_value = format!("schedule-secret-{}", uuid::Uuid::new_v4().simple());
    let rotate = |resume: bool| {
        let mut command = postgres.forge();
        command
            .arg("rotate-ci-variable-key")
            .arg("--repos")
            .arg(&repos);
        if resume {
            command.arg("--resume");
        }
        command.output().unwrap()
    };

    let (app, base) = serve(postgres.forge(), root);
    let project = private_request(
        &base,
        "/api/v4/projects",
        &headers,
        Some(json!({"name":"rotation","initialize_with_readme":true,"default_branch":"main"})),
        201,
    );
    let project_id = project["id"].as_i64().unwrap();
    let project = format!("/api/v4/projects/{project_id}");
    private_request(
        &base,
        &format!("{project}/variables"),
        &headers,
        Some(json!({"key":"PROJECT_SECRET","value":project_value,"masked":true})),
        201,
    );
    let schedule = private_request(
        &base,
        &format!("{project}/pipeline_schedules"),
        &headers,
        Some(
            json!({"description":"Rotation fixture","ref":"refs/heads/main","cron":"0 9 15 1 *",
                    "cron_timezone":"UTC","active":false}),
        ),
        201,
    );
    let schedule_id = schedule["id"].as_i64().unwrap();
    let schedule_api = format!("{project}/pipeline_schedules/{schedule_id}/variables");
    private_request(
        &base,
        &schedule_api,
        &headers,
        Some(json!({"key":"SCHEDULE_SECRET","value":schedule_value})),
        201,
    );
    let trigger = private_request(
        &base,
        &format!("{project}/triggers"),
        &headers,
        Some(json!({"description":"Rotation fixture"})),
        201,
    );
    let trigger_id = trigger["id"].as_i64().unwrap();
    let trigger_token = trigger["token"].as_str().unwrap();
    assert!(trigger_token.starts_with("glptt-"));
    let old_key = fs::read(&active).unwrap();
    assert_eq!(old_key.len(), 32);
    let secrets = [
        token.as_bytes(),
        project_value.as_bytes(),
        schedule_value.as_bytes(),
        trigger_token.as_bytes(),
        old_key.as_slice(),
    ];
    let verify_secrets = |base: &str| {
        assert_ready(base, 200, &json!({"database":true,"storage":true}));
        for (path, field, expected) in [
            (
                format!("{project}/variables/PROJECT_SECRET"),
                "value",
                project_value.as_str(),
            ),
            (
                format!("{schedule_api}/SCHEDULE_SECRET"),
                "value",
                schedule_value.as_str(),
            ),
            (
                format!("{project}/triggers/{trigger_id}"),
                "token",
                trigger_token,
            ),
        ] {
            let resource = private_request(base, &path, &headers, None, 200);
            assert!(
                resource[field].as_str() == Some(expected),
                "rotation changed the requested secret"
            );
        }
        let log = fs::read(root.join("app.log")).unwrap();
        for secret in secrets {
            assert!(!log.windows(secret.len()).any(|bytes| bytes == secret));
        }
    };
    verify_secrets(&base);
    safe_output(&rotate(false), false, &secrets);
    assert!(fs::read(&active).unwrap() == old_key);
    assert!(!pending.exists());
    drop(app);

    let rotated = rotate(false);
    let new_key = fs::read(&active).unwrap();
    assert_eq!(new_key.len(), 32);
    assert!(new_key != old_key);
    let secrets = [&secrets[..], &[new_key.as_slice()]].concat();
    safe_output(&rotated, true, &secrets);
    assert!(!pending.exists());
    let (app, base) = serve(postgres.forge(), root);
    verify_secrets(&base);
    drop(app);

    // Reconstruct the durable files of a stopped process between DB commit and publication.
    fs::copy(&active, &pending).unwrap();
    fs::write(&active, &old_key).unwrap();
    let failed_backup = root.join("mismatched-key-backup");
    let output = postgres
        .forge()
        .arg("backup")
        .arg("--repos")
        .arg(&repos)
        .arg("--destination")
        .arg(&failed_backup)
        .output()
        .unwrap();
    safe_output(&output, false, &secrets);
    assert!(!failed_backup.join("manifest.json").exists());
    assert!(fs::read(&active).unwrap() == old_key);
    assert!(fs::read(&pending).unwrap() == new_key);

    safe_output(&rotate(true), true, &secrets);
    assert!(fs::read(&active).unwrap() == new_key);
    assert!(!pending.exists());
    let published = fs::metadata(&active).unwrap();
    safe_output(&rotate(true), true, &secrets);
    let after_resume = fs::metadata(&active).unwrap();
    assert_eq!(published.ino(), after_resume.ino());
    assert_eq!(
        published.modified().unwrap(),
        after_resume.modified().unwrap()
    );
    assert!(fs::read(&active).unwrap() == new_key);
    assert!(!pending.exists());
    let (_app, base) = serve(postgres.forge(), root);
    verify_secrets(&base);
}

fn rotation_sql(postgres: &Postgres, sql: &str) -> String {
    let output = checked(std::process::Command::new("psql").args([
        "-XqAt",
        "-v",
        "ON_ERROR_STOP=1",
        "-d",
        postgres.dsn.as_str(),
        "-c",
        sql,
    ]));
    String::from_utf8(output).unwrap().trim().to_owned()
}

fn fixture_key(key: &[u8]) -> ring::aead::LessSafeKey {
    ring::aead::LessSafeKey::new(
        ring::aead::UnboundKey::new(&ring::aead::AES_256_GCM, key).unwrap(),
    )
}

fn seal_fixture(key: &[u8], aad: &[u8], value: &[u8]) -> Vec<u8> {
    let nonce = rand::random::<[u8; 12]>();
    let mut ciphertext = value.to_vec();
    fixture_key(key)
        .seal_in_place_append_tag(
            ring::aead::Nonce::assume_unique_for_key(nonce),
            ring::aead::Aad::from(aad),
            &mut ciphertext,
        )
        .unwrap();
    [nonce.as_slice(), &ciphertext].concat()
}

fn verify_fixture(key: &[u8], aad: &[u8], original: &[u8], ciphertext: &mut [u8]) {
    let (nonce, body) = ciphertext.split_at_mut(12);
    let plain = fixture_key(key)
        .open_in_place(
            ring::aead::Nonce::try_assume_unique_for_key(nonce).unwrap(),
            ring::aead::Aad::from(aad),
            body,
        )
        .expect("ciphertext decrypts with the replacement key and original scope");
    assert!(
        plain == original,
        "rotation changed the authenticated plaintext"
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn rotates_pending_ci_values_and_imported_binary_files_across_projects() -> anyhow::Result<()> {
    use data_encoding::HEXLOWER;
    use sha2::{Digest, Sha256};
    use uuid::Uuid;

    let scratch = tempfile::tempdir().unwrap();
    let root = scratch.path();
    let postgres = Postgres::start(root);
    let repos = root.join("repos");
    let active = repos.join(".forge-ci-variable-key");
    let pending = repos.join(".forge-ci-variable-key-next");
    let credential = checked(postgres.forge().args(["create-user", "alice"]));
    let token = std::str::from_utf8(&credential).unwrap().trim();
    let mut headers = tempfile::NamedTempFile::new().unwrap();
    writeln!(headers, "PRIVATE-TOKEN: {token}").unwrap();
    let projects = [("rotation-alpha", 1701, 4), ("rotation-beta", 1702, 2)];
    let (app, base) = serve(postgres.forge(), root);
    let project_ids: Vec<i64> = projects
        .iter()
        .map(|(name, _, _)| {
            private_request(
                &base,
                "/api/v4/projects",
                &headers,
                Some(json!({"name":name,"initialize_with_readme":true,"default_branch":"main"})),
                201,
            )["id"]
                .as_i64()
                .unwrap()
        })
        .collect();
    drop(app);

    let old_key = fs::read(&active).unwrap();
    let project: Uuid = rotation_sql(
        &postgres,
        &format!(
            "SELECT id FROM public.forge_projects WHERE api_id={}",
            project_ids[0]
        ),
    )
    .parse()
    .unwrap();
    let pipeline: i64 = rotation_sql(
        &postgres,
        &format!("INSERT INTO ci_pipelines (project_id,iid,checkout_id,sha,branch,actor,status,source)
                 VALUES('{project}',1,gen_random_uuid(),repeat('a',40),'main','alice','success','api') RETURNING id"),
    ).parse().unwrap();
    let job: i64 = rotation_sql(
        &postgres,
        &format!("INSERT INTO ci_jobs (pipeline_id,name,stage,stage_index,script,after_script,tags,status,manual_job)
                 VALUES({pipeline},'rotation','test',1,'{{}}','{{}}','{{}}','success',true) RETURNING id"),
    ).parse().unwrap();
    let review = Uuid::new_v4();
    let queued = Uuid::new_v4();
    rotation_sql(&postgres, &format!(
        "INSERT INTO reviews (id,project_id,iid,author,title,source_branch,target_branch)
         VALUES('{review}','{project}',1,'alice','Rotation fixture','changes','main');
         INSERT INTO ci_merge_request_pipeline_requests
         (id,project_id,target_project_id,merge_request_id,actor,branch,sha,visible_in_merge_request)
         VALUES('{queued}','{project}','{project}','{review}','alice','changes',repeat('a',40),true)"
    ));

    let group: i64 = rotation_sql(
        &postgres,
        "INSERT INTO namespaces(kind,path,name) VALUES('group','rotation-team','Team') RETURNING id",
    )
    .parse()?;
    let integration = |owner: Uuid, group: i64, id: i64| {
        [
            b"forge.integration.properties.v1\0".as_slice(),
            owner.as_bytes(),
            &group.to_be_bytes(),
            &id.to_be_bytes(),
            b"mattermost",
        ]
        .concat()
    };
    let job_binding = job.to_be_bytes();
    let binding =
        |prefix: &[u8], id: &[u8], key: &[u8]| [prefix, project.as_bytes(), id, key].concat();
    let plaintexts = [
        br#"manual rotation value"#.as_slice(),
        br#"{"MESSAGE":"job input rotation value"}"#,
        br#"{"BUILD_SECRET":"dotenv rotation value"}"#,
        br#"{"variables":[{"key":"QUEUED","value":"request rotation value"}],"inputs":null}"#,
        br#"{"channel":"rotation-project"}"#,
        br#"{"channel":"rotation-group"}"#,
    ];
    let aad = [
        binding(
            b"forge.ci.job.manual-variable.v1\0",
            &job_binding,
            b"MANUAL",
        ),
        binding(b"forge.ci.job.inputs.v1\0", &job_binding, b"job_inputs"),
        binding(b"forge.ci.job.dotenv.v1\0", &job_binding, b""),
        binding(
            b"forge.ci.merge-request-pipeline-request.v1\0",
            queued.as_bytes(),
            b"payload",
        ),
        integration(project, 0, 501),
        integration(Uuid::nil(), group, 502),
    ];
    let before: Vec<_> = aad
        .iter()
        .zip(plaintexts)
        .map(|(aad, text)| seal_fixture(&old_key, aad, text))
        .collect();
    let binary = |index: usize| format!("decode('{}','hex')", HEXLOWER.encode(&before[index]));
    rotation_sql(&postgres, &format!(
        "INSERT INTO ci_manual_job_variables (job_id,key,encrypted_value,variable_type) VALUES({job},'MANUAL',{},'env_var');
         UPDATE ci_jobs SET job_input_values={} WHERE id={job};
         INSERT INTO ci_job_dotenv_reports (job_id,filename,size,digest,encrypted_variables)
         VALUES({job},'fixture.env',31,decode(repeat('00',32),'hex'),{});
         UPDATE ci_merge_request_pipeline_requests SET payload={} WHERE id='{queued}';
         INSERT INTO integrations(id,project_id,group_id,slug,active,events,properties) VALUES
          (501,{},NULL,'mattermost',true,'{{}}',{}),(502,NULL,{group},'mattermost',true,'{{}}',{})",
        binary(0), binary(1), binary(2), binary(3), project_ids[0], binary(4), binary(5),
    ));
    let columns = [
        format!("encrypted_value FROM ci_manual_job_variables WHERE job_id={job}"),
        format!("job_input_values FROM ci_jobs WHERE id={job}"),
        format!("encrypted_variables FROM ci_job_dotenv_reports WHERE job_id={job}"),
        format!("payload FROM ci_merge_request_pipeline_requests WHERE id='{queued}'"),
        format!(
            "properties FROM integrations WHERE id=501 AND project_id={}",
            project_ids[0]
        ),
        format!(
            "properties FROM integrations WHERE id=502 AND group_id={group} AND project_id IS NULL"
        ),
    ];
    let read = |column: &str| {
        let (field, table) = column.split_once(" FROM ").unwrap();
        HEXLOWER
            .decode(
                rotation_sql(
                    &postgres,
                    &format!("SELECT encode({field},'hex') FROM {table}"),
                )
                .as_bytes(),
            )
            .unwrap()
    };

    let secure_bytes = |source: i64, id: i64| {
        [
            b"fixture-secure-file\0\xff\x80".as_slice(),
            &source.to_be_bytes(),
            &id.to_be_bytes(),
        ]
        .concat()
    };
    let import = |name: &str, source: i64| {
        let directory = root.join(name);
        let output = checked(
            postgres
                .forge()
                .args([
                    "import-secure-files",
                    "--owner",
                    "alice",
                    "--name",
                    name,
                    "--source-instance",
                    "ce-key-rotation",
                    "--source-project",
                    &source.to_string(),
                    "--repos",
                ])
                .arg(&repos)
                .args(["--files"])
                .arg(&directory)
                .args(["--source"])
                .arg(directory.join("manifest.json")),
        );
        serde_json::from_slice::<Value>(&output).unwrap()
    };
    for (name, source, count) in projects {
        let directory = root.join(name);
        fs::create_dir(&directory).unwrap();
        let files: Vec<_> = (11..11 + count).map(|id| {
            let data = secure_bytes(source, id);
            fs::write(directory.join(format!("{id}.bin")), &data).unwrap();
            json!({"id": id, "name": format!("fixture-{id}.bin"), "checksum": format!("{:x}", Sha256::digest(data)),
                   "checksum_algorithm": "sha256", "created_at": "2026-01-02T03:04:05Z", "expires_at": null, "metadata": null})
        }).collect();
        fs::write(
            directory.join("manifest.json"),
            json!({"source_instance":"ce-key-rotation","project_id":source,"secure_files":files})
                .to_string(),
        )
        .unwrap();
        assert_eq!(import(name, source)["imported"], count);
    }
    rotation_sql(
        &postgres,
        &format!(
            "UPDATE ci_secure_files SET ciphertext=NULL WHERE project_id='{project}' AND id=14"
        ),
    );

    let rotate = |resume: bool| {
        let mut command = postgres.forge();
        command
            .args(["rotate-ci-variable-key", "--repos"])
            .arg(&repos);
        if resume {
            command.arg("--resume");
        }
        command.output().unwrap()
    };
    let mut corrupted = before[3].clone();
    corrupted[12] ^= 1;
    rotation_sql(
        &postgres,
        &format!(
            "UPDATE ci_merge_request_pipeline_requests SET payload=decode('{}','hex') WHERE id='{queued}'",
            HEXLOWER.encode(&corrupted)
        ),
    );
    let secrets = [&plaintexts[..], &[token.as_bytes(), old_key.as_slice()]].concat();
    safe_output(&rotate(false), false, &secrets);
    assert!(pending.is_file() && fs::read(&active).unwrap() == old_key);
    for (index, column) in columns.iter().enumerate() {
        let expected = if index == 3 {
            &corrupted
        } else {
            &before[index]
        };
        assert!(
            read(column) == *expected,
            "failed rotation partially rewrote another column"
        );
    }
    rotation_sql(
        &postgres,
        &format!(
            "UPDATE ci_merge_request_pipeline_requests SET payload={} WHERE id='{queued}'",
            binary(3)
        ),
    );
    let rotated = rotate(true);
    let current = fs::read(&active).unwrap();
    assert!(current != old_key && !pending.exists());
    let secrets = [&secrets[..], &[current.as_slice()]].concat();
    safe_output(&rotated, true, &secrets);
    assert!(String::from_utf8_lossy(&rotated.stdout).contains("re-encrypted 11 values"));
    for (index, column) in columns.iter().enumerate() {
        let mut ciphertext = read(column);
        assert!(ciphertext != before[index]);
        verify_fixture(&current, &aad[index], plaintexts[index], &mut ciphertext);
    }
    for (index, (name, source, count)) in projects.iter().enumerate() {
        let replay = import(name, *source);
        let deleted = i64::from(index == 0);
        assert_eq!(
            replay,
            json!({"imported":0,"matched":count-deleted,"locally_deleted":deleted})
        );
    }
    let (_app, base) = serve(postgres.forge(), root);
    let auth_file = format!("@{}", headers.path().display());
    for (api_id, (_, source, _)) in project_ids.iter().zip(projects) {
        let file = tempfile::NamedTempFile::new().unwrap();
        let path = format!("/api/v4/projects/{api_id}/secure_files/11/download");
        let (status, _) = request(
            &base,
            &path,
            &["-H", &auth_file, "--output", file.path().to_str().unwrap()],
        );
        assert_eq!(status, 200);
        assert!(fs::read(file.path()).unwrap() == secure_bytes(source, 11));
    }
    Ok(())
}
