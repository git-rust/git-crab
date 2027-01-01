use super::{Postgres, checked, request, serve, wait_for};
use flate2::{Compression, write::GzEncoder};
use serde_json::{Value, json};
use std::{
    fs,
    io::{Cursor, Write},
};
use zip::{ZipWriter, write::SimpleFileOptions};

fn suite<'a>(report: &'a Value, name: &str) -> &'a Value {
    report["test_suites"]
        .as_array()
        .unwrap()
        .iter()
        .find(|suite| suite["name"] == name)
        .unwrap_or_else(|| panic!("missing test suite {name}"))
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn junit_reports_and_zip_archives_use_the_runner_and_job_artifact_contracts() {
    let root = tempfile::Builder::new()
        .prefix("forge-junit-")
        .tempdir()
        .unwrap();
    let postgres = Postgres::start(root.path());
    let header = |name: &str, value: &str| {
        let path = root.path().join(name);
        fs::write(&path, value).unwrap();
        format!("@{}", path.display())
    };
    let user = |name: &str| {
        let value =
            String::from_utf8(checked(postgres.forge().args(["create-user", name]))).unwrap();
        header(name, &format!("PRIVATE-TOKEN: {}\n", value.trim()))
    };
    let owner = user("owner");
    let reporter = user("reporter");
    let developer = user("developer");
    let maintainer = user("maintainer");
    let outsider = user("outsider");
    let (_app, base) = serve(postgres.forge(), root.path());
    let body_path = root.path().join("request.json");
    let body_arg = format!("@{}", body_path.display());
    let api =
        |method: &str, path: &str, actor: Option<&str>, data: Option<Value>, expected: u16| {
            let mut options = vec!["--request", method];
            if let Some(actor) = actor {
                options.extend(["--header", actor]);
            }
            if let Some(data) = data {
                fs::write(&body_path, data.to_string()).unwrap();
                options.extend(["--json", &body_arg]);
            }
            let (status, body) = request(&base, &format!("/api/v4{path}"), &options);
            assert_eq!(status, expected, "{method} {path}");
            if body.is_empty() {
                Value::Null
            } else {
                serde_json::from_str(&body).unwrap()
            }
        };
    let project = api(
        "POST",
        "/projects",
        Some(&owner),
        Some(json!({
            "name":"report", "visibility":"private", "default_branch":"main", "initialize_with_readme":true
        })),
        201,
    );
    let project_id = project["id"].as_i64().unwrap();
    assert_eq!(project["ci_separated_caches"], true);
    let scope = format!("/projects/{project_id}");
    for (actor, level) in [(&reporter, 20), (&developer, 30), (&maintainer, 40)] {
        let member = api("GET", "/user", Some(actor), None, 200);
        api(
            "POST",
            &format!("{scope}/members"),
            Some(&owner),
            Some(json!({"user_id":member["id"],"access_level":level})),
            201,
        );
    }
    let setting = || Some(json!({"ci_separated_caches":false}));
    assert!(
        api("GET", &scope, Some(&reporter), None, 200)
            .get("ci_separated_caches")
            .is_none()
    );
    assert_eq!(
        api("GET", &scope, Some(&maintainer), None, 200)["ci_separated_caches"],
        true
    );
    api("PUT", &scope, Some(&developer), setting(), 403);
    let created = api(
        "POST",
        "/projects",
        Some(&owner),
        Some(json!({
            "name":"unseparated","visibility":"public","ci_separated_caches":false,
        })),
        201,
    );
    assert_eq!(created["ci_separated_caches"], false);
    let public = format!("/projects/{}", created["id"].as_i64().unwrap());
    assert_eq!(created["public_jobs"], true);
    assert_eq!(created["builds_access_level"], "enabled");
    let visibility_only = api(
        "PUT",
        &public,
        Some(&owner),
        Some(json!({"public_jobs":false,"builds_access_level":"private"})),
        200,
    );
    assert_eq!(visibility_only["ci_separated_caches"], false);
    let cache_only = api(
        "PUT",
        &public,
        Some(&owner),
        Some(json!({"ci_separated_caches":true})),
        200,
    );
    assert_eq!(cache_only["ci_separated_caches"], true);
    assert_eq!(cache_only["public_jobs"], false);
    assert_eq!(cache_only["builds_access_level"], "private");
    assert!(
        api("GET", &public, Some(&outsider), None, 200)
            .get("ci_separated_caches")
            .is_none()
    );
    let configuration = |actor: &str| {
        let path = format!("/api/ui{scope}/pipeline-list/configuration");
        let (status, body) = request(&base, &path, &["--header", actor]);
        assert_eq!(status, 200);
        serde_json::from_str::<Value>(&body).unwrap()
    };
    assert_eq!(configuration(&reporter)["can_clear_cache"], false);
    assert_eq!(configuration(&developer)["can_clear_cache"], true);
    let config = r#"
default:
  cache: {paths: [target/], key: build, policy: push, fallback_keys: [older]}
combined:
  tags: [junit]
  script: echo archive
  artifacts:
    paths: [archive.txt]
    expire_in: 5 minutes
    access: developer
    when: on_success
    reports:
      junit: [report.xml]
      codequality: gl-code-quality-report.json
      coverage_report: {coverage_format: cobertura, path: coverage.xml}
      annotations: [annotations.json]
report_only:
  tags: [junit]
  script: exit 1
  cache:
    - {paths: [target/], key: miss, policy: pull, when: always, fallback_keys: [build], unprotect: true}
    - {paths: [target/], key: {files: [dependency.lock], prefix: package}}
    - {paths: [target/], key: {files_commits: [dependency.lock]}}
  artifacts:
    expire_in: 5 minutes
    reports:
      junit: report.xml
      coverage_report: {coverage_format: jacoco, path: jacoco.xml}
"#;
    api(
        "POST",
        &format!("{scope}/repository/commits"),
        Some(&owner),
        Some(json!({
            "branch":"main", "commit_message":"CI report fixture [skip ci]", "actions":[
                {"action":"create", "file_path":".gitlab-ci.yml", "content":config},
                {"action":"create", "file_path":"dependency.lock", "content":"locked package\n"}
            ],
        })),
        201,
    );
    let lint = api(
        "POST",
        &format!("{scope}/ci/lint"),
        Some(&owner),
        Some(json!({"content":config,"include_jobs":true})),
        200,
    );
    assert_eq!(lint["valid"], true, "{}", lint["errors"]);
    let pipeline = api(
        "POST",
        &format!("{scope}/pipeline"),
        Some(&owner),
        Some(json!({"ref":"main"})),
        201,
    );
    let pipeline_id = pipeline["id"].as_i64().unwrap();
    let results_path = format!("{scope}/pipelines/{pipeline_id}/test_report");
    let summary_path = format!("{results_path}_summary");
    let empty = api("GET", &results_path, Some(&owner), None, 200);
    assert_eq!(empty["test_suites"], json!([]));
    let runner = api(
        "POST",
        "/user/runners",
        Some(&owner),
        Some(json!({
            "runner_type":"project_type", "project_id":project_id, "tag_list":["junit"], "run_untagged":false,
        })),
        201,
    );
    let claim = || -> Value {
        let payload = json!({
            "token":runner["token"], "system_id":"s_junit_fixture",
            "info":{"name":"gitlab-runner","version":"19.6.0","platform":"linux","architecture":"amd64"}
        });
        fs::write(&body_path, payload.to_string()).unwrap();
        wait_for(10, "a pending JUnit job", || {
            let (status, body) = request(&base, "/api/v4/jobs/request", &["--json", &body_arg]);
            if status == 204 {
                return None;
            }
            assert_eq!(status, 201);
            Some(serde_json::from_str(&body).unwrap())
        })
    };
    let first = claim();
    let second = claim();
    let (archive_job, report_job) = if first["job_info"]["name"] == "combined" {
        (first, second)
    } else {
        (second, first)
    };
    assert_eq!(archive_job["job_info"]["name"], "combined");
    assert_eq!(
        archive_job["cache"],
        json!([{
            "key":"build-protected","paths":["target/"],"policy":"push","when":"on_success",
            "untracked":null,"fallback_keys":["older-protected"],
        }])
    );
    assert_eq!(
        archive_job["artifacts"],
        json!([
            {"name":"artifacts","paths":["archive.txt"],"when":"on_success",
              "artifact_type":"archive","artifact_format":"zip","expire_in":"5 minutes"},
            {"name":"junit.xml","paths":["report.xml"],"when":"always",
              "artifact_type":"junit","artifact_format":"gzip","expire_in":"5 minutes"},
            {"name":"gl-code-quality-report.json","paths":["gl-code-quality-report.json"],"when":"always",
              "artifact_type":"codequality","artifact_format":"raw","expire_in":"5 minutes"},
            {"name":"cobertura-coverage.xml","paths":["coverage.xml"],"when":"always",
              "artifact_type":"cobertura","artifact_format":"gzip","expire_in":"5 minutes"},
            {"name":"gl-annotations.json","paths":["annotations.json"],"when":"always",
              "artifact_type":"annotations","artifact_format":"gzip","expire_in":"5 minutes"},
        ])
    );
    assert_eq!(report_job["job_info"]["name"], "report_only");
    let sha = report_job["git_info"]["sha"].as_str().unwrap();
    let history = ring::digest::digest(&ring::digest::SHA1_FOR_LEGACY_USE_ONLY, sha.as_bytes());
    let history: String = history
        .as_ref()
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect();
    assert_eq!(
        report_job["cache"],
        json!([
            {"key":"miss-non_protected","paths":["target/"],"policy":"pull","when":"always",
                "untracked":null,"fallback_keys":["build-non_protected"]},
            {"key":"package-f5243f2d9200ccf00532dac86b4b04d80c694c9c-protected",
                "paths":["target/"],"policy":"pull-push","when":"on_success",
                "untracked":null,"fallback_keys":[]},
            {"key":format!("2-{history}-protected"),
                "paths":["target/"],"policy":"pull-push","when":"on_success",
                "untracked":null,"fallback_keys":[]},
        ])
    );
    assert_eq!(
        report_job["artifacts"],
        json!([
            archive_job["artifacts"][1],
            {"name":"jacoco-coverage.xml","paths":["jacoco.xml"],"when":"always",
             "artifact_type":"jacoco","artifact_format":"gzip","expire_in":"5 minutes"},
        ])
    );
    let gzip = |xml: &[u8]| {
        let mut report = GzEncoder::new(Vec::new(), Compression::default());
        report.write_all(xml).unwrap();
        report.finish().unwrap()
    };
    let report = gzip(
        br#"<testsuite name="xml-not-job" time="2.75">
        <testcase name="pass" classname="fixture" time="1"/>
        <testcase name="fail" time="1"><failure>broken</failure></testcase>
    </testsuite>"#,
    );
    let failed_report = gzip(
        br#"<testsuite name="different-xml-name">
        <testcase name="skip" time="0.5"><skipped>later</skipped></testcase>
    </testsuite>"#,
    );
    let mut archive = ZipWriter::new(Cursor::new(Vec::new()));
    archive
        .start_file("archive.txt", SimpleFileOptions::default())
        .unwrap();
    archive.write_all(b"archive fixture\n").unwrap();
    archive
        .start_file("empty.txt", SimpleFileOptions::default())
        .unwrap();
    let archive = archive.finish().unwrap().into_inner();
    let report_path = root.path().join("junit.xml.gz");
    let failed_report_path = root.path().join("failed/junit.xml.gz");
    let archive_path = root.path().join("artifacts.zip");
    let codequality = br#"[{"description":"fixture warning","fingerprint":"ci-fixture"}]"#;
    let codequality_path = root.path().join("gl-code-quality-report.json");
    let cobertura = gzip(br#"<coverage line-rate="1"><packages/></coverage>"#);
    let jacoco = gzip(br#"<report name="fixture"/>"#);
    let cobertura_path = root.path().join("cobertura-coverage.xml.gz");
    let jacoco_path = root.path().join("jacoco-coverage.xml.gz");
    fs::write(&cobertura_path, &cobertura).unwrap();
    fs::write(&jacoco_path, &jacoco).unwrap();
    let annotations = json!({"fixture":[{"external_link":{
        "label":"Synthetic reference","url":"https://example.invalid/reference",
    }}]});
    let annotations_bytes = gzip(&serde_json::to_vec(&annotations).unwrap());
    let annotations_path = root.path().join("gl-annotations.json.gz");
    fs::write(&annotations_path, &annotations_bytes).unwrap();
    fs::write(&codequality_path, codequality).unwrap();
    fs::create_dir(root.path().join("failed")).unwrap();
    fs::write(&report_path, &report).unwrap();
    fs::write(&failed_report_path, &failed_report).unwrap();
    fs::write(&archive_path, &archive).unwrap();
    for (job, final_state, report_path) in [
        (&archive_job, "success", &report_path),
        (&report_job, "failed", &failed_report_path),
    ] {
        let id = job["id"].as_i64().unwrap();
        let token = job["token"].as_str().unwrap();
        let auth = header("job-header", &format!("JOB-TOKEN: {token}\n"));
        let upload = |kind, format, path: &std::path::Path, expected| {
            let path = format!("file=@{}", path.display());
            let (status, _) = request(
                &base,
                &format!(
                    "/api/v4/jobs/{id}/artifacts?artifact_type={kind}&artifact_format={format}"
                ),
                &["--header", &auth, "--form", &path],
            );
            assert_eq!(status, expected);
        };
        upload(
            "archive",
            "zip",
            &archive_path,
            if final_state == "success" { 201 } else { 403 },
        );
        upload("junit", "gzip", report_path, 201);
        upload("junit", "gzip", report_path, 201);
        upload("codequality", "gzip", &codequality_path, 400);
        let expected = if final_state == "success" { 201 } else { 403 };
        upload("codequality", "raw", &codequality_path, expected);
        if expected == 201 {
            upload("codequality", "raw", &codequality_path, 201);
        }
        let (allowed, denied, coverage_path) = if final_state == "success" {
            ("cobertura", "jacoco", &cobertura_path)
        } else {
            ("jacoco", "cobertura", &jacoco_path)
        };
        upload(allowed, "raw", coverage_path, 400);
        upload(allowed, "gzip", &codequality_path, 400);
        upload(denied, "gzip", coverage_path, 403);
        upload(allowed, "gzip", coverage_path, 201);
        upload(allowed, "gzip", coverage_path, 201);
        if final_state == "success" {
            upload("annotations", "gzip", coverage_path, 400);
            upload("annotations", "gzip", &annotations_path, 201);
            upload("annotations", "gzip", &annotations_path, 201);
        } else {
            upload("annotations", "gzip", &annotations_path, 403);
        }
        let (status, _) = request(
            &base,
            &format!("/api/v4/jobs/{id}/trace"),
            &[
                "--request",
                "PATCH",
                "--header",
                &auth,
                "--header",
                "Content-Range: 0-5",
                "--data-binary",
                "trace",
            ],
        );
        assert_eq!(status, 202);
        api(
            "PUT",
            &format!("/jobs/{id}"),
            None,
            Some(json!({"token":token,"state":final_state})),
            200,
        );
    }

    let archive_job_id = archive_job["id"].as_i64().unwrap();
    let archive_job_artifacts = archive_job["artifacts"].clone();
    let mut archive_job_cache = archive_job["cache"].clone();
    let report_job_id = report_job["id"].as_i64().unwrap();
    let details = api("GET", &results_path, Some(&owner), None, 200);
    for (key, expected) in [
        ("total_time", json!(3.25)),
        ("total_count", json!(3)),
        ("success_count", json!(1)),
        ("failed_count", json!(1)),
        ("skipped_count", json!(1)),
        ("error_count", json!(0)),
    ] {
        assert_eq!(details[key], expected, "{key}");
    }
    assert_eq!(details["test_suites"].as_array().unwrap().len(), 2);
    let combined = suite(&details, "combined");
    assert_eq!(combined["test_cases"][0]["status"], "failed");
    assert_eq!(combined["test_cases"][0]["system_output"], "broken");
    assert_eq!(
        suite(&details, "report_only")["test_cases"][0]["status"],
        "skipped"
    );
    let summary = api("GET", &summary_path, Some(&owner), None, 200);
    assert_eq!(
        summary["total"],
        json!({
            "time":3.25,"count":3,"success":1,"failed":1,"skipped":1,"error":0,"suite_error":null,
        })
    );
    assert_eq!(
        suite(&summary, "combined")["build_ids"],
        json!([archive_job_id])
    );
    assert_eq!(
        suite(&summary, "report_only")["build_ids"],
        json!([report_job_id])
    );
    assert!(suite(&summary, "combined").get("test_cases").is_none());
    let details = api("GET", &results_path, Some(&reporter), None, 200);
    assert_eq!(details["total_count"], 1);
    assert_eq!(details["test_suites"][0]["name"], "report_only");
    let summary = api("GET", &summary_path, Some(&reporter), None, 200);
    assert_eq!(summary["total"]["skipped"], 1);
    assert_eq!(summary["test_suites"].as_array().unwrap().len(), 1);
    api("GET", &results_path, Some(&outsider), None, 404);
    api("GET", &summary_path, Some(&outsider), None, 404);
    let archive_job = format!("{scope}/jobs/{archive_job_id}");
    let report_job = format!("{scope}/jobs/{report_job_id}");
    let downloaded = root.path().join("download");
    let download = |path: &str, auth: &str, expected| {
        let (status, _) = request(
            &base,
            &format!("/api/v4{path}"),
            &["--header", auth, "--output", downloaded.to_str().unwrap()],
        );
        assert_eq!(status, expected, "{path}");
        fs::read(&downloaded).unwrap()
    };
    let combined = format!("{archive_job}/artifacts");
    let combined_report = format!("{combined}?file_type=junit");
    let combined_quality = format!("{combined}?file_type=codequality");
    let combined_coverage = format!("{combined}?file_type=cobertura");
    let combined_annotations = format!("{combined}?file_type=annotations");
    let report_only = format!("{report_job}/artifacts");
    let only_report = format!("{report_only}?file_type=junit");
    assert_eq!(download(&combined, &owner, 200), archive);
    for (path, expected) in [
        (combined.clone(), 404),
        (format!("{combined}?file_type=archive"), 404),
        (
            format!("/projects/9223372036854775807/jobs/{archive_job_id}/artifacts"),
            404,
        ),
        (format!("{public}/jobs/{archive_job_id}/artifacts"), 403),
        (combined_report.clone(), 404),
        (combined_quality.clone(), 404),
        (format!("{combined}?file_type=dotenv"), 401),
        (format!("{archive_job}/trace"), 401),
        (
            format!("{scope}/jobs/artifacts/main/download?job=combined"),
            404,
        ),
    ] {
        let (status, _) = request(&base, &format!("/api/v4{path}"), &[]);
        assert_eq!(status, expected, "{path}");
    }
    for (name, value) in [
        (
            "invalid-token",
            "PRIVATE-TOKEN: invalid-artifact-fixture".to_owned(),
        ),
        (
            "invalid-cookie",
            format!("Cookie: forge_session={}", "2".repeat(64)),
        ),
    ] {
        let credential = header(name, &format!("{value}\n"));
        download(&combined, &credential, 401);
    }
    let cookie_secret = "a".repeat(64);
    let digest = <sha2::Sha256 as sha2::Digest>::digest(cookie_secret.as_bytes());
    checked(std::process::Command::new("psql").args([
        "-d",
        postgres.dsn.as_str(),
        "-At",
        "-c",
        &format!(
            "INSERT INTO browser_sessions (digest,username,expires_at) \
            VALUES (decode('{digest:x}','hex'),'owner',now()+interval '10 minutes')"
        ),
    ]));
    let cookie = header(
        "valid-cookie",
        &format!("Cookie: forge_session={cookie_secret}\n"),
    );
    assert_eq!(download(&combined, &cookie, 200), archive);
    download(&combined, &reporter, 403);
    download(&combined, &outsider, 404);
    assert_eq!(download(&combined_report, &owner, 200), report);
    download(&combined_report, &reporter, 403);
    download(&combined_report, &outsider, 404);
    assert_eq!(download(&combined_quality, &owner, 200), codequality);
    assert_eq!(download(&combined_coverage, &owner, 200), cobertura);
    download(&combined_annotations, &owner, 400);
    download(&combined_coverage, &reporter, 403);
    download(&combined_coverage, &outsider, 404);
    download(&format!("{combined}?file_type=jacoco"), &owner, 404);
    assert_eq!(
        download(&format!("{report_only}?file_type=jacoco"), &reporter, 200),
        jacoco
    );
    download(&combined_quality, &reporter, 403);
    download(&combined_quality, &outsider, 404);
    download(&format!("{report_only}?file_type=codequality"), &owner, 404);
    download(&report_only, &reporter, 404);
    assert_eq!(download(&only_report, &reporter, 200), failed_report);
    download(&format!("{combined}?file_type=dotenv"), &owner, 404);
    download(&format!("{combined}?file_type=unknown"), &owner, 400);
    let detail = api("GET", &archive_job, Some(&owner), None, 200);
    assert_eq!(detail["artifacts_file"]["filename"], "artifacts.zip");
    assert_eq!(
        detail["artifacts"][1],
        json!({
            "file_type":"junit","file_format":"gzip","filename":"junit.xml.gz","size":report.len(),
        })
    );
    assert_eq!(
        detail["artifacts"][2],
        json!({
            "file_type":"codequality","file_format":"raw",
            "filename":"gl-code-quality-report.json","size":codequality.len(),
        })
    );
    assert_eq!(
        detail["artifacts"][3],
        json!({
            "file_type":"cobertura","file_format":"gzip",
            "filename":"cobertura-coverage.xml.gz","size":cobertura.len(),
        })
    );
    assert_eq!(
        detail["artifacts"][4],
        json!({
            "file_type":"annotations","file_format":"gzip",
            "filename":"gl-annotations.json.gz","size":annotations_bytes.len(),
        })
    );
    let detail = api("GET", &report_job, Some(&owner), None, 200);
    assert!(detail["artifacts_file"].is_null());
    assert_eq!(detail["status"], "failed");
    assert!(detail["artifacts_expire_at"].is_string());
    api(
        "POST",
        &format!("{report_only}/keep"),
        Some(&owner),
        None,
        404,
    );
    api(
        "POST",
        &format!("{combined}/keep"),
        Some(&reporter),
        None,
        403,
    );
    let kept = api("POST", &format!("{combined}/keep"), Some(&owner), None, 200);
    assert!(kept["artifacts_expire_at"].is_null());
    let rows = checked(std::process::Command::new("psql").args([
        "-d", postgres.dsn.as_str(), "-At", "-c",
        &format!("SELECT count(*) FROM ci_job_artifacts WHERE job_id={archive_job_id} AND expires_at IS NULL"),
    ]));
    assert_eq!(rows, b"5\n");
    api("DELETE", &combined, Some(&reporter), None, 403);
    api("DELETE", &combined, Some(&owner), None, 204);
    download(&combined, &owner, 404);
    download(&combined_report, &owner, 404);
    download(&combined_quality, &owner, 404);
    download(&combined_coverage, &owner, 404);
    let annotations_after_delete = checked(std::process::Command::new("psql").args([
        "-d",
        postgres.dsn.as_str(),
        "-At",
        "-c",
        &format!("SELECT job_annotations FROM ci_jobs WHERE id={archive_job_id}"),
    ]));
    assert_eq!(
        serde_json::from_slice::<Value>(&annotations_after_delete).unwrap(),
        json!([{"name":"fixture","data":annotations["fixture"]}])
    );
    assert_eq!(
        download(&format!("{archive_job}/trace"), &owner, 200),
        b"trace"
    );
    assert_eq!(download(&only_report, &owner, 200), failed_report);
    let details = api("GET", &results_path, Some(&owner), None, 200);
    assert_eq!(details["total_count"], 1);
    assert_eq!(details["test_suites"][0]["name"], "report_only");
    let retry = api(
        "POST",
        &format!("{archive_job}/retry"),
        Some(&owner),
        None,
        201,
    );
    let clear = |actor: &str, client_id: &str| -> Value {
        let body = json!({
            "query":"mutation Clear($input: RunnerCacheClearInput!) { runnerCacheClear(input:$input) { clientMutationId errors } }",
            "variables":{"input":{"projectId":format!("gid://gitlab/Project/{project_id}"),"clientMutationId":client_id}},
        }).to_string();
        let (status, response) =
            request(&base, "/api/graphql", &["--header", actor, "--json", &body]);
        assert_eq!(status, 200);
        serde_json::from_str(&response).unwrap()
    };
    for actor in [&reporter, &outsider] {
        let denied = clear(actor, "denied");
        assert!(denied["data"]["runnerCacheClear"].is_null());
        assert!(
            denied["errors"][0]["message"]
                .as_str()
                .unwrap()
                .contains("don't have permission")
        );
    }
    std::thread::scope(|scope| {
        let owner_clear = scope.spawn(|| clear(&owner, "owner"));
        let developer_clear = scope.spawn(|| clear(&developer, "developer"));
        for (result, actor) in [
            (owner_clear.join().unwrap(), "owner"),
            (developer_clear.join().unwrap(), "developer"),
        ] {
            assert_eq!(
                result,
                json!({"data":{"runnerCacheClear":{"clientMutationId":null,"errors":[]}}}),
                "{actor}"
            );
        }
    });
    let retry_assignment = claim();
    assert_eq!(retry["id"], retry_assignment["id"]);
    assert_eq!(retry_assignment["artifacts"], archive_job_artifacts);
    archive_job_cache[0]["key"] = json!("build-2-protected");
    archive_job_cache[0]["fallback_keys"] = json!(["older-2-protected"]);
    assert_eq!(retry_assignment["cache"], archive_job_cache);
    let id = retry_assignment["id"].as_i64().unwrap();
    api(
        "PUT",
        &format!("/jobs/{id}"),
        None,
        Some(json!({
            "token":retry_assignment["token"],"state":"success",
        })),
        200,
    );
    api(
        "POST",
        &format!("{scope}/jobs/{id}/retry"),
        Some(&owner),
        None,
        201,
    );
    assert_eq!(
        api("PUT", &scope, Some(&maintainer), setting(), 200)["ci_separated_caches"],
        false
    );
    let (status, body) = request(
        &base,
        "/owner/report/-/settings/ci_cd/reset_cache",
        &[
            "--request",
            "POST",
            "--header",
            &developer,
            "--header",
            "Accept: application/json",
        ],
    );
    assert_eq!((status, body.as_str()), (200, ""));
    let unseparated = claim();
    archive_job_cache[0]["key"] = json!("build-3");
    archive_job_cache[0]["fallback_keys"] = json!(["older-3"]);
    assert_eq!(unseparated["cache"], archive_job_cache);

    let finish = |job: &Value| {
        let id = job["id"].as_i64().unwrap();
        api(
            "PUT",
            &format!("/jobs/{id}"),
            None,
            Some(json!({"token":job["token"],"state":"success"})),
            200,
        );
    };
    finish(&unseparated);
    let expired = checked(std::process::Command::new("psql").args([
        "-d",
        postgres.dsn.as_str(),
        "-qAt",
        "-c",
        &format!(
            "UPDATE ci_job_artifacts SET expires_at=now()-interval '1 second' \
             WHERE job_id={report_job_id} AND file_type='junit' RETURNING job_id"
        ),
    ]));
    assert_eq!(expired, format!("{report_job_id}\n").as_bytes());
    assert_eq!(download(&only_report, &owner, 200), failed_report);

    let successor = api(
        "POST",
        &format!("{scope}/pipeline"),
        Some(&owner),
        Some(json!({"ref":"main"})),
        201,
    );
    let mut successor_archive_id = None;
    for _ in 0..2 {
        let job = claim();
        let id = job["id"].as_i64().unwrap();
        let token = job["token"].as_str().unwrap();
        let auth = header("successor-job-header", &format!("JOB-TOKEN: {token}\n"));
        let combined_uploads = [
            ("archive", "zip", &archive_path),
            ("junit", "gzip", &report_path),
            ("codequality", "raw", &codequality_path),
        ];
        let report_only_uploads = [("junit", "gzip", &failed_report_path)];
        let uploads: &[(&str, &str, &std::path::PathBuf)] = if job["job_info"]["name"] == "combined"
        {
            successor_archive_id = Some(id);
            &combined_uploads
        } else {
            &report_only_uploads
        };
        for (kind, format, path) in uploads {
            let (status, _) = request(
                &base,
                &format!(
                    "/api/v4/jobs/{id}/artifacts?artifact_type={kind}&artifact_format={format}"
                ),
                &[
                    "--header",
                    &auth,
                    "--form",
                    &format!("file=@{}", path.display()),
                ],
            );
            assert_eq!(status, 201, "{kind}");
        }
        finish(&job);
    }
    let path = format!("{scope}/pipelines/{}", successor["id"]);
    assert_eq!(
        api("GET", &path, Some(&owner), None, 200)["status"],
        "success"
    );
    wait_for(35, "the periodic worker to remove expired JUnit", || {
        let job = api("GET", &report_job, Some(&owner), None, 200);
        job["artifacts"]
            .as_array()
            .unwrap()
            .iter()
            .all(|artifact| artifact["file_type"] != "junit")
            .then_some(())
    });
    download(&only_report, &owner, 404);

    let aggregates = [
        format!("{path}/test_report"),
        format!("{path}/test_report_summary"),
    ];
    let id = successor_archive_id.unwrap();
    let direct = format!("{scope}/jobs/{id}/artifacts");
    let by_ref = format!("{scope}/jobs/artifacts/main/download?job=combined");
    let entry = format!("{direct}/archive.txt");
    let tree = format!("{direct}/tree");
    let ref_entry = format!("{scope}/jobs/artifacts/main/raw/archive.txt?job=combined");
    // The same text in a private archive has distinct CE media types by job ID and by ref.
    for (path, media_type) in [
        (&entry, "text/plain; charset=utf-8"),
        (&ref_entry, "application/octet-stream"),
    ] {
        let (status, headers, body) = super::request_with_headers(
            &base,
            &format!("/api/v4{path}"),
            &["-H", &owner],
            &root.path().join("private-entry-headers"),
        );
        assert_eq!(status, 200);
        assert_eq!(body, "archive fixture\n");
        assert_eq!(
            super::header_value(&headers, "Content-Type"),
            Some(media_type)
        );
    }
    let empty = format!("/api/v4{scope}/jobs/artifacts/main/raw/empty.txt?job=combined");
    let (status, headers, body) = super::request_with_headers(
        &base,
        &empty,
        &["-H", &owner],
        &root.path().join("empty-entry-headers"),
    );
    assert_eq!(status, 200);
    assert!(body.is_empty());
    assert_eq!(
        super::header_value(&headers, "Content-Type"),
        Some("text/plain; charset=utf-8")
    );
    let typed_reports = [
        (format!("{direct}?file_type=junit"), report.as_slice()),
        (
            format!("{direct}?file_type=codequality"),
            codequality.as_slice(),
        ),
    ];
    for visibility in ["private", "public", "private"] {
        // Model a legacy project whose CI settings predate persisted defaults.
        checked(std::process::Command::new("psql").args([
            "-d",
            postgres.dsn.as_str(),
            "-c",
            &format!("UPDATE public.forge_projects SET visibility='{visibility}',public_jobs=NULL,builds_access_level=NULL WHERE api_id={project_id}"),
        ]));
        let public = visibility == "public";
        for (path, expected) in &typed_reports {
            assert_eq!(download(path, &owner, 200), *expected);
            download(path, &outsider, 404);
            let (status, _) = request(&base, &format!("/api/v4{path}"), &[]);
            assert_eq!(status, if public { 401 } else { 404 });
        }
        for route in &aggregates {
            api("GET", route, Some(&outsider), None, 404);
            api("GET", route, None, None, if public { 401 } else { 404 });
        }
        let detail = api("GET", &scope, None, None, if public { 200 } else { 404 });
        if public {
            assert_eq!(detail["visibility"], "public");
        }
        assert_eq!(download(&direct, &owner, 200), archive);
        assert_eq!(download(&by_ref, &owner, 200), archive);
        for route in [&direct, &by_ref] {
            download(route, &reporter, 403);
            download(route, &outsider, 404);
        }
        for (route, expected) in [
            (direct.clone(), if public { 401 } else { 404 }),
            (by_ref.clone(), 404),
            (entry.clone(), 404),
            (tree.clone(), 404),
            (ref_entry.clone(), 404),
            (format!("{scope}/pipelines"), 401),
            (format!("{scope}/jobs"), 401),
        ] {
            let (status, _) = request(&base, &format!("/api/v4{route}"), &[]);
            assert_eq!(status, expected, "{visibility} {route}");
        }
    }

    let explicit = format!("{direct}?file_type=archive");
    let conditional = header(
        "archive-conditional",
        &format!(
            "{}If-None-Match: *\n",
            fs::read_to_string(&owner[1..]).unwrap()
        ),
    );
    let archive_routes = [&direct, &explicit, &by_ref, &entry, &tree, &ref_entry];
    let trace = format!("{archive_job}/trace");
    let invalid = header("invalid-trace", "PRIVATE-TOKEN: invalid-artifact-fixture\n");
    for (settings, owner_status) in [
        (
            json!({"public_jobs": false, "builds_access_level": "enabled"}),
            200,
        ),
        (
            json!({"public_jobs": true, "builds_access_level": "private"}),
            200,
        ),
        (json!({"builds_access_level": "disabled"}), 403),
        (json!({"builds_access_level": "enabled"}), 200),
    ] {
        api("PUT", &scope, Some(&owner), Some(settings), 200);
        for path in archive_routes {
            download(path, &owner, owner_status);
            download(path, &maintainer, owner_status);
            download(path, &reporter, 403);
            download(path, &outsider, 404);
        }
        for actor in [&owner, &reporter] {
            let trace_body = download(&trace, actor, owner_status);
            if owner_status == 200 {
                assert_eq!(trace_body, b"trace");
            }
        }
        download(&trace, &outsider, 404);
        download(&trace, &invalid, 401);
        assert_eq!(request(&base, &format!("/api/v4{trace}"), &[]).0, 401);
        download(
            &direct,
            &conditional,
            if owner_status == 200 { 304 } else { 403 },
        );
    }

    checked(std::process::Command::new("psql").args([
        "-d",
        postgres.dsn.as_str(),
        "-c",
        &format!("UPDATE public.forge_projects SET visibility='public' WHERE api_id={project_id}"),
    ]));
    for route in &aggregates {
        assert_eq!(
            api("GET", route, Some(&owner), None, 200)["test_suites"]
                .as_array()
                .unwrap()
                .len(),
            2
        );
        for actor in [Some(reporter.as_str()), Some(outsider.as_str()), None] {
            let report = api("GET", route, actor, None, 200);
            let suites = report["test_suites"].as_array().unwrap();
            assert_eq!(suites.len(), 1);
            assert_eq!(suites[0]["name"], "report_only");
            assert!(!report.to_string().contains("combined"));
        }
        api("GET", route, Some(&invalid), None, 401);
        api(
            "GET",
            &format!("{route}?job_token=synthetic-invalid"),
            None,
            None,
            401,
        );
    }
    let anonymous = |path: &str| {
        request(
            &base,
            &format!("/api/v4{path}"),
            &["--output", downloaded.to_str().unwrap()],
        )
        .0
    };
    for path in archive_routes {
        // The Runner uploaded this archive with artifacts:access: developer.
        download(path, &outsider, 403);
        assert_eq!(anonymous(path), 403);
    }
    for (path, _) in &typed_reports {
        download(path, &outsider, 403);
        assert_eq!(anonymous(path), 403);
    }
    checked(std::process::Command::new("psql").args([
        "-d",
        postgres.dsn.as_str(),
        "-c",
        &format!("UPDATE ci_jobs SET artifact_access=0 WHERE id={id}"),
    ]));
    for (path, expected) in &typed_reports {
        assert_eq!(download(path, &outsider, 200), *expected);
        assert_eq!(anonymous(path), 200);
        assert_eq!(fs::read(&downloaded).unwrap(), *expected);
    }
    let malformed = header("malformed-archive-session", "Cookie: forge_session=bad\n");
    let invalid_job_token = header("invalid-archive-job-token", "JOB-TOKEN: invalid-fixture\n");
    for path in archive_routes {
        let outsider_body = download(path, &outsider, 200);
        assert_eq!(anonymous(path), 200);
        assert_eq!(fs::read(&downloaded).unwrap(), outsider_body);
        if [&direct, &explicit, &by_ref].contains(&path) {
            assert_eq!(outsider_body, archive);
        } else if path == &tree {
            assert_eq!(
                serde_json::from_slice::<Value>(&outsider_body).unwrap()[0]["path"],
                "archive.txt"
            );
        } else {
            assert_eq!(outsider_body, b"archive fixture\n");
        }
        for credential in [&invalid, &malformed, &invalid_job_token] {
            download(path, credential, 401);
        }
    }
    for (path, _) in &typed_reports {
        for credential in [&invalid, &malformed, &invalid_job_token] {
            download(path, credential, 401);
        }
    }
    let headers_file = root.path().join("public-entry-headers");
    for (path, media_type) in [
        (&entry, "text/plain; charset=utf-8"),
        (&ref_entry, "application/octet-stream"),
        (&tree, "application/json"),
    ] {
        let (status, _) = request(
            &base,
            &format!("/api/v4{path}"),
            &[
                "--dump-header",
                headers_file.to_str().unwrap(),
                "--output",
                downloaded.to_str().unwrap(),
            ],
        );
        assert_eq!(status, 200);
        let headers = fs::read_to_string(&headers_file)
            .unwrap()
            .to_ascii_lowercase();
        assert!(
            headers.contains(&format!("content-type: {media_type}\r\n")),
            "{headers}"
        );
        assert!(headers.contains("x-content-type-options: nosniff\r\n"));
        assert!(headers.contains("cache-control: private, no-store\r\n"));
        if path != &tree {
            assert!(
                headers.contains("content-disposition: attachment; filename=\"archive.txt\"\r\n")
            );
        }
    }
    assert_eq!(
        anonymous(&format!("{direct}?job_token=invalid-fixture")),
        401
    );
    assert_eq!(
        anonymous(&format!("{by_ref}&private_token=invalid-fixture")),
        401
    );
    assert_eq!(anonymous(&trace), 401);
    for settings in [
        json!({"public_jobs": false, "builds_access_level": "enabled"}),
        json!({"public_jobs": true, "builds_access_level": "private"}),
        json!({"builds_access_level": "disabled"}),
    ] {
        let member_status = if settings["builds_access_level"] == "disabled" {
            403
        } else {
            200
        };
        api("PUT", &scope, Some(&owner), Some(settings), 200);
        for path in archive_routes {
            download(path, &outsider, 403);
            assert_eq!(anonymous(path), 403);
        }
        for route in &aggregates {
            api(
                "GET",
                route,
                Some(&owner),
                None,
                if member_status == 200 { 200 } else { 404 },
            );
            let denied = if member_status == 200 { 403 } else { 404 };
            for actor in [Some(outsider.as_str()), None] {
                let (status, body) = request(
                    &base,
                    &format!("/api/v4{route}"),
                    &actor.map(|actor| vec!["-H", actor]).unwrap_or_default(),
                );
                assert_eq!(status, denied, "{route}");
                assert!(!body.contains("report_only") && !body.contains("combined"));
            }
        }
        for (path, _) in &typed_reports {
            download(path, &owner, member_status);
            download(path, &reporter, member_status);
            download(path, &outsider, 403);
            assert_eq!(anonymous(path), 403);
            let (status, _) = request(
                &base,
                &format!("/api/v4{path}"),
                &["--header", "If-None-Match: *"],
            );
            assert_eq!(status, 403);
        }
        for path in [&entry, &ref_entry] {
            let (status, _) = request(
                &base,
                &format!("/api/v4{path}"),
                &["--header", "If-None-Match: *"],
            );
            assert_eq!(status, 403);
        }
    }
}
