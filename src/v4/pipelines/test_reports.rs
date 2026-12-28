use super::SAME_PROJECT_CHILD_PIPELINE;
use crate::{
    App,
    access::{Permission, WebError, WebResult, internal, missing},
    v4::{
        READABLE_PROJECTS,
        ci_visibility::{self, Level, QueryCredentials},
        coordinator::{ARCHIVE_READERS, MAX_ARCHIVE},
        find_from_connection, issues, viewer,
    },
};
use axum::{
    Json,
    extract::{Path, Query, State},
    http::{HeaderMap, StatusCode},
};
use flate2::bufread::GzDecoder;
use futures_util::TryStreamExt;
use roxmltree::{Document, Node, ParsingOptions};
use serde::Serialize;
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, HashMap},
    io::Read,
};

pub(in crate::v4) mod history;

const MAX_AGGREGATE_BYTES: usize = 2 * MAX_ARCHIVE;
const MAX_CASES: usize = 20_000;
const MAX_XML_NODES: u32 = 200_000;
const MAX_DOCUMENTS: usize = 512;

pub(super) async fn detail(
    State(app): State<App>,
    headers: HeaderMap,
    Path((project, pipeline)): Path<(String, i64)>,
    Query(credentials): Query<QueryCredentials>,
) -> WebResult<Json<Value>> {
    let reports = load(
        &app,
        &headers,
        &project,
        pipeline,
        false,
        &credentials,
        None,
    )
    .await?;
    Ok(Json(render(&reports, false)))
}

pub(super) async fn summary(
    State(app): State<App>,
    headers: HeaderMap,
    Path((project, pipeline)): Path<(String, i64)>,
    Query(credentials): Query<QueryCredentials>,
) -> WebResult<Json<Value>> {
    let reports = load(&app, &headers, &project, pipeline, true, &credentials, None).await?;
    Ok(Json(render(&reports, true)))
}

pub(in crate::v4) async fn web_summary(
    app: &App,
    headers: &HeaderMap,
    project: &str,
    pipeline: i64,
) -> WebResult<Value> {
    let reports = load(
        app,
        headers,
        project,
        pipeline,
        true,
        &QueryCredentials::default(),
        None,
    )
    .await?;
    Ok(render(&reports, true))
}

pub(in crate::v4) async fn web_suite(
    app: &App,
    headers: &HeaderMap,
    project: &str,
    pipeline: i64,
    query: &str,
) -> WebResult<Value> {
    let mut ids = Vec::new();
    for (field, values) in url::form_urlencoded::parse(query.as_bytes()) {
        if matches!(field.as_ref(), "build_ids" | "build_ids[]") {
            for value in values.split(',') {
                if let Ok(id) = value.parse::<i64>()
                    && id > 0
                {
                    ids.push(id);
                }
                if ids.len() > MAX_DOCUMENTS {
                    return Err(too_large());
                }
            }
        }
    }
    let reports = load(
        app,
        headers,
        project,
        pipeline,
        false,
        &QueryCredentials::default(),
        Some(&ids),
    )
    .await?;
    let first = reports.first().ok_or_else(missing)?;
    let jobs: Vec<_> = reports.iter().collect();
    Ok(render_suite(&first.name, &jobs, false).1)
}

async fn load(
    app: &App,
    headers: &HeaderMap,
    project: &str,
    pipeline: i64,
    summary: bool,
    credentials: &QueryCredentials,
    builds: Option<&[i64]>,
) -> WebResult<Vec<JobReport>> {
    let actor = viewer(app, headers).await?;
    let credentials_required = || WebError(StatusCode::UNAUTHORIZED, "Credentials required");
    if actor.is_empty() && credentials.supplied(headers) {
        return Err(credentials_required());
    }
    let mut snapshot = issues::snapshot(&app.db).await?;
    let project = find_from_connection(&mut *snapshot, &actor, project, READABLE_PROJECTS).await?;
    let level = project.direct_level.max(project.group_level);
    let settings = ci_visibility::stored(&mut *snapshot, &project).await?;
    if level.is_none() && (project.visibility != "public" || settings.is_none()) {
        return Err(if actor.is_empty() {
            credentials_required()
        } else {
            missing()
        });
    }
    if settings.is_some_and(|settings| settings.builds_access_level == Level::Disabled) {
        return Err(missing());
    }
    let exists: bool =
        sqlx::query_scalar("SELECT EXISTS(SELECT FROM ci_pipelines WHERE id=$1 AND project_id=$2)")
            .bind(pipeline)
            .bind(project.id)
            .fetch_one(&mut *snapshot)
            .await
            .map_err(internal)?;
    if !exists {
        return Err(missing());
    }
    if settings.is_some_and(|settings| !settings.permits(&project.visibility, level)) {
        return Err(issues::forbidden());
    }
    let access = if level.is_some() {
        i16::from(Permission::from_role(&project.role)?.level())
    } else {
        0
    };
    let mut permit = ARCHIVE_READERS.acquire().await.map_err(internal)?;

    let query = format!(
        "WITH RECURSIVE hierarchy(id,child_depth) AS (
            SELECT id,child_depth FROM ci_pipelines WHERE project_id=$1 AND id=$2
            UNION {SAME_PROJECT_CHILD_PIPELINE}
        )
        SELECT j.id,j.name,a.data FROM hierarchy h JOIN ci_jobs j ON j.pipeline_id=h.id
        JOIN ci_job_artifacts a ON a.job_id=j.id AND a.file_type='junit'
        WHERE NOT j.retried AND j.bridge_includes IS NULL AND j.artifact_access<=$3
            AND (NOT $4 OR j.finished_at IS NOT NULL)
            AND ($5::bigint[] IS NULL OR j.id=ANY($5))
        ORDER BY j.id"
    );
    let mut rows = sqlx::query_as::<_, (i64, String, Vec<u8>)>(&query)
        .bind(project.id)
        .bind(pipeline)
        .bind(access)
        .bind(summary)
        .bind(builds)
        .fetch(&mut *snapshot);
    let mut budget = Budget::default();
    let mut compressed = MAX_AGGREGATE_BYTES;
    let mut reports = Vec::new();
    while let Some((id, name, data)) = rows.try_next().await.map_err(internal)? {
        compressed = compressed.checked_sub(data.len()).ok_or_else(too_large)?;
        // Keep the shared permit in the blocking task even if the request is cancelled.
        let (parsed, next_budget, next_permit) = tokio::task::spawn_blocking(move || {
            let parsed = parse_job(id, name, &data, &mut budget);
            (parsed, budget, permit)
        })
        .await
        .map_err(internal)?;
        permit = next_permit;
        budget = next_budget;
        let mut job = parsed.map_err(|_| too_large())?;
        let id = id.to_string();
        for case in &mut job.cases {
            if let Some(path) = case.attachment_url.take() {
                let segments = project
                    .owner
                    .split('/')
                    .chain([project.name.as_str(), "-", "jobs", &id, "artifacts", "file"])
                    .chain(path.split('/'));
                case.attachment_url = Some(
                    crate::v4::web_repository::stock_shell::with_path(&app.origin, segments)?
                        .to_string(),
                );
            }
        }
        reports.push(job);
    }
    drop(rows);
    if builds.is_some() {
        history::apply(
            &mut snapshot,
            project.id,
            &project.default_branch,
            &mut reports,
        )
        .await?;
    }
    snapshot.commit().await.map_err(internal)?;
    Ok(reports)
}

fn too_large() -> WebError {
    WebError(
        StatusCode::PAYLOAD_TOO_LARGE,
        "Pipeline test reports exceed the supported size",
    )
}

struct Budget {
    bytes: usize,
    suite_name_bytes: usize,
    cases: usize,
    documents: usize,
}

impl Default for Budget {
    fn default() -> Self {
        Self {
            bytes: MAX_AGGREGATE_BYTES,
            suite_name_bytes: MAX_AGGREGATE_BYTES,
            cases: MAX_CASES,
            documents: MAX_DOCUMENTS,
        }
    }
}

#[derive(Debug)]
struct Limit;

#[derive(Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize)]
#[serde(rename_all = "snake_case")]
enum Status {
    Error,
    Failed,
    Success,
    Skipped,
}

#[derive(Serialize)]
struct TestCase {
    #[serde(skip)]
    xml_suite: String,
    status: Status,
    name: String,
    classname: Option<String>,
    file: Option<String>,
    execution_time: f64,
    system_output: Option<String>,
    stack_trace: Option<String>,
    recent_failures: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    attachment_url: Option<String>,
}

struct JobReport {
    id: i64,
    name: String,
    duration: f64,
    cases: Vec<TestCase>,
    error: Option<&'static str>,
}

fn parse_job(
    id: i64,
    name: String,
    mut data: &[u8],
    budget: &mut Budget,
) -> Result<JobReport, Limit> {
    let mut job = JobReport {
        id,
        name,
        duration: 0.0,
        cases: Vec::new(),
        error: None,
    };
    // Runner can concatenate gzip members, each carrying an independent XML document.
    while !data.is_empty() {
        budget.documents = budget.documents.checked_sub(1).ok_or(Limit)?;
        let before = data.len();
        let mut bytes = Vec::new();
        let mut decoder = GzDecoder::new(&mut data).take((budget.bytes + 1) as u64);
        let result = decoder.read_to_end(&mut bytes);
        drop(decoder);
        budget.bytes = budget.bytes.checked_sub(bytes.len()).ok_or(Limit)?;
        if result.is_err() || data.len() >= before {
            job.error = Some("JUnit data parsing failed: Invalid gzip report");
            break;
        }
        let options = ParsingOptions {
            allow_dtd: false,
            entity_resolver: None,
            nodes_limit: MAX_XML_NODES,
        };
        let document = std::str::from_utf8(&bytes)
            .ok()
            .and_then(|xml| Document::parse_with_options(xml, options).ok());
        let Some(document) = document else {
            job.error = Some("JUnit XML parsing failed: Invalid report XML");
            break;
        };
        let root = document.root_element();
        if !root.has_tag_name("testsuite") && !root.has_tag_name("testsuites") {
            continue;
        }
        let mut case_time = 0.0;
        let mut nodes = vec![root];
        while let Some(node) = nodes.pop() {
            if node.has_tag_name("testcase") {
                budget.cases = budget.cases.checked_sub(1).ok_or(Limit)?;
                let suite = node
                    .parent()
                    .and_then(|suite| suite.attribute("name"))
                    .unwrap_or(&job.name);
                budget.suite_name_bytes = budget
                    .suite_name_bytes
                    .checked_sub(suite.len())
                    .ok_or(Limit)?;
                let case = test_case(node, suite);
                case_time = add_seconds(case_time, case.execution_time);
                job.cases.push(case);
            } else {
                nodes.extend(node.children().rev().filter(|child| {
                    child.has_tag_name("testsuite")
                        || (node.has_tag_name("testsuite") && child.has_tag_name("testcase"))
                }));
            }
        }
        let declared = if root.has_tag_name("testsuites") {
            root.attribute("time")
                .map(|time| seconds(Some(time)))
                .unwrap_or_else(|| {
                    root.children()
                        .filter(|node| node.has_tag_name("testsuite"))
                        .map(|suite| seconds(suite.attribute("time")))
                        .fold(0.0, add_seconds)
                })
        } else {
            seconds(root.attribute("time"))
        };
        job.duration = add_seconds(
            job.duration,
            if declared > 0.0 { declared } else { case_time },
        );
    }
    Ok(job)
}

fn seconds(attribute: Option<&str>) -> f64 {
    attribute
        .and_then(|time| time.parse().ok())
        .filter(|time: &f64| time.is_finite() && *time >= 0.0)
        .unwrap_or_default()
}

fn add_seconds(left: f64, right: f64) -> f64 {
    (left + right).min(f64::MAX)
}

fn text(node: Node<'_, '_>) -> String {
    node.descendants()
        .filter(|node| node.is_text())
        .filter_map(|node| node.text())
        .collect()
}

fn system_text(node: Node<'_, '_>, element: &str, label: &str) -> Option<String> {
    let value = node
        .children()
        .filter(|child| child.has_tag_name(element))
        .map(text)
        .collect::<Vec<_>>()
        .join("\n\n");
    (!value.trim().is_empty()).then(|| format!("{label}:\n\n{value}"))
}

fn test_case(node: Node<'_, '_>, xml_suite: &str) -> TestCase {
    let problem = [
        ("failure", Status::Failed),
        ("error", Status::Error),
        ("skipped", Status::Skipped),
    ]
    .into_iter()
    .find_map(|(tag, status)| {
        node.children()
            .find(|child| child.has_tag_name(tag))
            .map(|child| (status, child))
    });
    let stdout = system_text(node, "system-out", "System Out");
    let attachment_url = stdout
        .as_deref()
        .and_then(attachment_path)
        .map(str::to_owned);
    let (status, system_output) = match problem {
        Some((Status::Skipped, child)) => (Status::Skipped, Some(text(child))),
        Some((status, child)) => {
            let stderr = system_text(node, "system-err", "System Err");
            let output = [Some(text(child)), stdout, stderr]
                .into_iter()
                .flatten()
                .collect::<Vec<_>>()
                .join("\n\n");
            (status, Some(output))
        }
        None => (Status::Success, stdout),
    };
    TestCase {
        xml_suite: xml_suite.into(),
        status,
        name: node.attribute("name").unwrap_or("(No name)").into(),
        classname: node.attribute("classname").map(str::to_owned),
        file: node.attribute("file").map(str::to_owned),
        execution_time: seconds(node.attribute("time")),
        system_output,
        stack_trace: None,
        recent_failures: None,
        attachment_url: if status == Status::Skipped {
            None
        } else {
            attachment_url
        },
    }
}

fn attachment_path(output: &str) -> Option<&str> {
    const TAG: &str = "[[ATTACHMENT|";
    output.match_indices(TAG).find_map(|(start, _)| {
        let (path, _) = output[start + TAG.len()..].split_once("]]")?;
        (!path.contains(['[', ']', '|', '\\'])
            && !path.chars().any(char::is_control)
            && path
                .split('/')
                .all(|segment| !matches!(segment, "" | "." | "..")))
        .then_some(path)
    })
}

fn unique_cases<'a>(cases: impl Iterator<Item = &'a TestCase>) -> Vec<&'a TestCase> {
    let mut indices = HashMap::new();
    let mut ordered = Vec::new();
    for case in cases {
        let key = (
            case.status,
            case.xml_suite.as_str(),
            case.classname.as_deref(),
            case.name.as_str(),
        );
        let index = *indices.entry(key).or_insert(ordered.len());
        if index == ordered.len() {
            ordered.push(case);
        } else {
            ordered[index] = case;
        }
    }
    ordered
}

#[derive(Default)]
struct Totals {
    duration: f64,
    counts: [usize; 4],
}

impl Totals {
    fn include(&mut self, cases: &[&TestCase]) {
        for case in cases {
            self.counts[case.status as usize] += 1;
        }
    }

    fn add(&mut self, other: &Self) {
        self.duration = add_seconds(self.duration, other.duration);
        for (total, count) in self.counts.iter_mut().zip(other.counts) {
            *total += count;
        }
    }

    fn detail(&self) -> Value {
        let [error, failed, success, skipped] = self.counts;
        json!({
            "total_time": self.duration, "total_count": error + failed + success + skipped,
            "error_count": error, "failed_count": failed, "success_count": success,
            "skipped_count": skipped,
        })
    }

    fn summary(&self, error: Option<&str>) -> Value {
        let [errors, failed, success, skipped] = self.counts;
        json!({
            "time": self.duration, "count": errors + failed + success + skipped,
            "error": errors, "failed": failed, "success": success, "skipped": skipped,
            "suite_error": error,
        })
    }
}

fn render(reports: &[JobReport], summary: bool) -> Value {
    let mut by_name = BTreeMap::<_, Vec<_>>::new();
    for job in reports {
        by_name.entry(job.name.as_str()).or_default().push(job);
    }
    let mut groups: Vec<_> = by_name.into_iter().collect();
    groups.sort_by_key(|(_, jobs)| jobs[0].id);
    let mut total = Totals::default();
    let mut suites = Vec::new();
    for (name, jobs) in groups {
        let (stats, suite) = render_suite(name, &jobs, summary);
        total.add(&stats);
        suites.push(suite);
    }
    if summary {
        json!({"total": total.summary(reports.iter().find_map(|job| job.error)), "test_suites":suites})
    } else {
        let mut output = total.detail();
        output["test_suites"] = json!(suites);
        output
    }
}

fn render_suite(name: &str, jobs: &[&JobReport], summary: bool) -> (Totals, Value) {
    let error = jobs.iter().find_map(|job| job.error);
    let mut stats = Totals {
        duration: jobs.iter().map(|job| job.duration).fold(0.0, add_seconds),
        ..Totals::default()
    };
    let mut cases = Vec::new();
    if summary {
        for job in jobs.iter().filter(|job| job.error.is_none()) {
            stats.include(&unique_cases(job.cases.iter()));
        }
    } else if error.is_none() {
        cases = unique_cases(jobs.iter().flat_map(|job| job.cases.iter()));
        cases.sort_by(|a, b| {
            a.status
                .cmp(&b.status)
                .then_with(|| b.execution_time.total_cmp(&a.execution_time))
        });
        stats.include(&cases);
    }
    let mut suite = stats.detail();
    suite["name"] = json!(name);
    suite["suite_error"] = json!(error);
    if summary {
        suite["build_ids"] = json!(jobs.iter().map(|job| job.id).collect::<Vec<_>>());
    } else {
        suite["test_cases"] = json!(cases);
    }
    (stats, suite)
}

#[cfg(test)]
mod tests {
    use super::*;
    use flate2::{Compression, write::GzEncoder};
    use std::io::Write;

    fn gzip(xml: &[u8]) -> Vec<u8> {
        let mut stream = GzEncoder::new(Vec::new(), Compression::default());
        stream.write_all(xml).unwrap();
        stream.finish().unwrap()
    }

    #[test]
    fn junit_reports_group_literal_job_names_and_guard_bad_documents() {
        let mut multi = gzip(br#"<testsuites time="4.25"><testsuite name="first">
            <testcase name="passes" classname="fixture" time="1"/>
            <testcase name="fails" time="2"><failure>broken</failure><system-out>logs</system-out></testcase>
        </testsuite></testsuites>"#);
        multi.extend(gzip(
            br#"<testsuite name="second">
            <testcase name="skipped" time="0.5"><skipped>later</skipped></testcase>
        </testsuite>"#,
        ));
        let mut budget = Budget::default();
        let first = parse_job(1, "unit".into(), &multi, &mut budget).unwrap();
        let invalid = gzip(b"<!DOCTYPE testsuite><testsuite/>");
        let second = parse_job(2, "integration".into(), &invalid, &mut budget).unwrap();
        let details = render(&[first, second], false);
        assert_eq!(details["total_count"], 3);
        assert_eq!(details["total_time"], 4.75);
        assert_eq!(details["test_suites"][0]["name"], "unit");
        let cases = details["test_suites"][0]["test_cases"].as_array().unwrap();
        assert_eq!(
            cases
                .iter()
                .map(|case| case["status"].as_str().unwrap())
                .collect::<Vec<_>>(),
            ["failed", "success", "skipped"]
        );
        assert_eq!(cases[0]["system_output"], "broken\n\nSystem Out:\n\nlogs");
        assert_eq!(
            attachment_path("[[ATTACHMENT|images/report 1.png]]"),
            Some("images/report 1.png")
        );
        assert_eq!(attachment_path("[[ATTACHMENT|/image.png]]"), None);
        assert_eq!(attachment_path("[[ATTACHMENT|images/../image.png]]"), None);
        assert_eq!(details["test_suites"][1]["total_count"], 0);
        assert!(details["test_suites"][1]["suite_error"].is_string());
    }

    #[test]
    fn gzip_validation_and_junit_rendering_have_separate_limits() {
        let mut split = gzip(b"<testsuite>");
        split.extend(gzip(b"</testsuite>"));
        crate::v4::validate_gzip_report(&split).unwrap();
        let job = parse_job(1, "unit".into(), &split, &mut Budget::default()).unwrap();
        let summary = render(&[job], true);
        assert_eq!(summary["total"]["count"], 0);
        assert!(summary["total"]["suite_error"].is_string());

        let many = gzip(b"<testsuite/>").repeat(MAX_DOCUMENTS + 1);
        crate::v4::validate_gzip_report(&many).unwrap();
        assert!(parse_job(1, "unit".into(), &many, &mut Budget::default()).is_err());
    }

    #[test]
    fn junit_reports_limit_accumulated_input() {
        let report = gzip(br#"<testsuite name="suite"><testcase name="first"/></testsuite>"#);
        for mut budget in [
            Budget {
                bytes: 4,
                ..Budget::default()
            },
            Budget {
                suite_name_bytes: 4,
                ..Budget::default()
            },
            Budget {
                cases: 0,
                ..Budget::default()
            },
            Budget {
                documents: 0,
                ..Budget::default()
            },
        ] {
            assert!(parse_job(1, "unit".into(), &report, &mut budget).is_err());
        }
    }
}
