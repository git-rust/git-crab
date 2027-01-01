use super::*;

pub(super) struct CiOutputs {
    pub(super) archive: Vec<u8>,
    pub(super) junit: Vec<u8>,
}

impl CiOutputs {
    const ENTRY: &[u8] = b"archive before interruption\n";

    pub(super) fn create() -> Self {
        use std::io::{Cursor, Write};

        let mut zip = zip::ZipWriter::new(Cursor::new(Vec::new()));
        zip.start_file("resume.txt", zip::write::SimpleFileOptions::default())
            .unwrap();
        zip.write_all(Self::ENTRY).unwrap();
        let mut gzip = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::default());
        gzip.write_all(br#"<testsuite name="Resume"><testcase name="retained"/></testsuite>"#)
            .unwrap();
        Self {
            archive: zip.finish().unwrap().into_inner(),
            junit: gzip.finish().unwrap(),
        }
    }

    pub(super) fn verify(&self, db: &Postgres) {
        assert_eq!(
            sql(
                db,
                "SELECT (SELECT count(*) FROM ci_pipelines), (SELECT count(*) FROM ci_jobs),
                 (SELECT count(*) FROM ci_job_artifacts), (SELECT count(*) FROM ci_pipeline_schedules WHERE active),
                 (SELECT count(*) FROM pipeline_webhook_deliveries), (SELECT count(*) FROM integration_deliveries),
                 (SELECT count(*) FROM system_webhook_deliveries), (SELECT count(*) FROM delivery_effects)"
            ),
            "1|1|2|0|0|0|0|0"
        );
        // Zero enabled schedules must not hide a missing import.
        assert_eq!(
            sql(
                db,
                "SELECT s.id,r.source_active,s.active FROM ci_pipeline_schedules s
                 JOIN gitlab_ci_schedule_imports r ON r.schedule_id=s.id AND r.target_project=s.project_id
                 JOIN public.forge_projects p ON p.id=s.project_id WHERE p.api_id=42"
            ),
            "19|t|f"
        );
        // Hash the actual bytes independently of the stored digest and the other target.
        assert_eq!(
            sql(
                db,
                "SELECT a.file_type,a.filename,encode(sha256(a.data),'hex')
                 FROM ci_job_artifacts a JOIN ci_jobs j ON j.id=a.job_id
                 JOIN ci_pipelines p ON p.id=j.pipeline_id JOIN public.forge_projects r ON r.id=p.project_id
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

    pub(super) fn read(&self, target: &Target<'_>) {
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
            ("artifacts/resume.txt", Self::ENTRY, 404),
            ("artifacts?file_type=junit", self.junit.as_slice(), 404),
            ("trace", DATA, 401),
        ] {
            let path = format!("/api/v4/projects/42/jobs/7/{suffix}");
            let (code, body) = crate::request_bytes(&base, &path, &["--header", &owner.private]);
            assert_eq!(code, 200, "{suffix}");
            assert!(body == expected, "{suffix}");
            let (code, body) = crate::request_bytes(&base, &path, &[]);
            assert_eq!(code, denied, "{suffix}");
            assert!(body != expected, "{suffix}");
        }

        let api = Api::new(&base, &owner);
        let detail = "/api/v4/projects/42/pipelines/5/test_report";
        let summary = "/api/v4/projects/42/pipelines/5/test_report_summary";
        for path in [detail, summary] {
            assert_eq!(crate::request_bytes(&base, path, &[]).0, 404);
        }
        let report = api.get(detail);
        assert!(report["total_count"] == 1 && report["success_count"] == 1);
        let suite = &report["test_suites"][0];
        assert!(suite["name"] == "proof" && suite["test_cases"][0]["name"] == "retained");
        let totals = api.get(summary);
        assert!(totals["total"]["success"] == 1);
        assert!(totals["test_suites"][0]["build_ids"] == json!([7]));

        // Even the owner cannot put the imported work back in the queue.
        for path in [
            "/api/v4/projects/42/jobs/7/retry",
            "/api/v4/projects/42/jobs/7/play",
            "/api/v4/projects/42/pipelines/5/retry",
        ] {
            let body = api.expect("POST", path, None, 403);
            assert!(body.contains("Imported CI history cannot be executed"));
        }
    }
}

pub(super) fn attempt(
    resumed: &Target<'_>,
    name: &str,
    verify_only: bool,
    action: Option<&str>,
    failure: Option<&str>,
) {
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
        assert_eq!(report["ready_for_rehearsal"].as_bool(), Some(false));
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
}
