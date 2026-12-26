use super::*;
use crate::{
    access::{Permission, authenticated_v4, identify_v4, lock_token},
    ci::{annotations, artifact_expiry, dotenv, secrets::Scope},
    v4::{
        Project, READABLE_PROJECTS,
        ci_visibility::{self, QueryCredentials},
        find_from_connection, viewer,
    },
};
use axum::{
    body::Bytes,
    extract::{DefaultBodyLimit, Multipart, Query},
    http::{HeaderMap, header},
};
use serde::Deserialize;
use sqlx::{Postgres, Transaction};
use std::{
    collections::{BTreeMap, BTreeSet},
    io::{Cursor, Read},
};

mod bulk;
mod by_ref;
pub(in crate::v4) mod tree;

pub(in crate::v4) const MAX_ARCHIVE: usize = 16 * 1024 * 1024;
pub(in crate::v4) static ARCHIVE_READERS: tokio::sync::Semaphore =
    tokio::sync::Semaphore::const_new(4);

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route("/jobs/{id}/artifacts", post(upload).get(dependency))
        .route("/projects/{project}/jobs/{id}/erase", post(erase))
        .route(
            "/projects/{project}/artifacts",
            axum::routing::delete(bulk::expire_project),
        )
        .route(
            "/projects/{project}/jobs/artifacts/{*path}",
            get(by_ref::download),
        )
        .route(
            "/projects/{project}/jobs/{id}/artifacts",
            get(download).delete(remove),
        )
        .route(
            "/projects/{project}/jobs/{id}/artifacts/keep",
            get(download_keep_entry).post(keep),
        )
        .route(
            "/projects/{project}/jobs/{id}/artifacts/tree",
            get(tree::list),
        )
        .route(
            "/projects/{project}/jobs/{id}/artifacts/{*path}",
            get(download_entry),
        )
        .layer(DefaultBodyLimit::max(MAX_ARCHIVE + 64 * 1024))
}

pub(super) async fn for_job(
    db: &mut PgConnection,
    id: i64,
    pipeline: i64,
    token: &str,
) -> WebResult<Vec<Value>> {
    sqlx::query_scalar("SELECT jsonb_build_object('id',prior.id,'name',prior.name,'token',$2::text,
        'artifacts_file',jsonb_build_object('filename',artifact.filename,'size',octet_length(artifact.data)))
        FROM ci_job_artifact_sources source JOIN ci_jobs prior ON prior.id=source.producer
        JOIN ci_job_artifacts artifact ON artifact.job_id=prior.id AND artifact.file_type='archive'
        WHERE source.consumer=$1
        ORDER BY prior.pipeline_id<>$3,prior.stage_index,prior.id").bind(id).bind(token).bind(pipeline).fetch_all(db).await.map_err(internal)
}

pub(super) async fn grant_cross_pipeline(
    db: &mut PgConnection,
    job: &Assignment,
    variables: &Value,
) -> WebResult<bool> {
    let needs: Vec<_> = job
        .cross_pipeline_needs
        .iter()
        .filter(|need| need.artifacts != Some(false))
        .collect();
    if needs.is_empty() {
        return Ok(true);
    }
    let variables: BTreeMap<&str, &str> = variables
        .as_array()
        .into_iter()
        .flatten()
        .filter(|entry| entry["file"].as_bool() != Some(true))
        .filter_map(|entry| Some((entry["key"].as_str()?, entry["value"].as_str()?)))
        .collect();
    let mut pipelines = Vec::with_capacity(needs.len());
    let mut names = Vec::with_capacity(needs.len());
    let mut optional = Vec::with_capacity(needs.len());
    for need in needs {
        let id = crate::ci::expand_variables(&need.pipeline, &variables, false).parse::<i64>();
        let Ok(id) = id else { return Ok(false) };
        if id <= 0 || id == job.pipeline_id {
            return Ok(false);
        }
        let name = crate::ci::expand_variables(&need.job, &variables, false);
        pipelines.push(id);
        names.push(name);
        optional.push(need.optional);
    }
    // Resolve the family and the latest matching attempts in a single database snapshot.
    let sources: Vec<(bool, bool, Option<i64>, Option<String>)> = sqlx::query_as(
        "WITH RECURSIVE requests(pipeline,name,optional) AS (
          SELECT * FROM unnest($3::bigint[],$4::text[],$5::boolean[])
        ), ancestry(id,depth) AS (
          SELECT id,child_depth FROM ci_pipelines WHERE id=$1 AND project_id=$2
          UNION ALL SELECT p.id,p.child_depth FROM ancestry child
            JOIN ci_jobs bridge ON bridge.downstream_pipeline_id=child.id
            JOIN ci_pipelines p ON p.id=bridge.pipeline_id AND p.project_id=$2
            WHERE p.child_depth=child.depth-1
        ), root AS (SELECT id,depth FROM ancestry ORDER BY depth LIMIT 1), family(id,depth) AS (
          SELECT id,depth FROM root
          UNION ALL SELECT c.id,c.child_depth FROM family parent
            JOIN ci_jobs bridge ON bridge.pipeline_id=parent.id AND bridge.bridge_includes IS NOT NULL
            JOIN ci_pipelines c ON c.id=bridge.downstream_pipeline_id AND c.project_id=$2
            WHERE c.child_depth=parent.depth+1
        ) SELECT family.id IS NOT NULL,request.optional,source.id,source.status
        FROM requests request LEFT JOIN family ON family.id=request.pipeline
        LEFT JOIN LATERAL (
          SELECT id,status FROM ci_jobs
          WHERE pipeline_id=family.id AND name=request.name AND NOT retried AND bridge_includes IS NULL
          ORDER BY id DESC LIMIT 1
        ) source ON true",
    ).bind(job.pipeline_id).bind(job.project_uuid).bind(pipelines).bind(names).bind(optional)
      .fetch_all(&mut *db).await.map_err(internal)?;
    let mut producers = BTreeSet::new();
    for (in_family, optional, id, status) in sources {
        if !in_family {
            return Ok(false);
        }
        match (id, status.as_deref()) {
            (Some(id), Some("success")) => {
                producers.insert(id);
            }
            (None, _) if optional => {}
            _ => return Ok(false),
        }
    }
    // The issued job token authorizes only these specific attempts, even if a producer is retried.
    let producers: Vec<_> = producers.into_iter().collect();
    sqlx::query("INSERT INTO ci_job_cross_artifact_sources(consumer,producer) SELECT $1,unnest($2::bigint[])")
        .bind(job.id).bind(producers).execute(&mut *db).await.map_err(internal)?;
    Ok(true)
}

fn digest(headers: &HeaderMap) -> WebResult<[u8; 32]> {
    let token = headers
        .get("job-token")
        .and_then(|s| s.to_str().ok())
        .ok_or_else(denied)?;
    Ok(Sha256::digest(token.as_bytes()).into())
}

#[derive(Deserialize, Default)]
struct Format {
    artifact_type: Option<String>,
    artifact_format: Option<String>,
    expire_in: Option<String>,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Kind {
    Archive,
    Junit,
    Dotenv,
    CodeQuality,
    Cobertura,
    Jacoco,
    Annotations,
}

enum Parsed {
    Stored,
    Dotenv(BTreeMap<String, String>),
    Annotations(Value),
}

pub(crate) fn validate_gzip_report(data: &[u8]) -> WebResult<()> {
    let gzip = flate2::read::MultiGzDecoder::new(data);
    let decoded = std::io::copy(&mut gzip.take(MAX_ARCHIVE as u64 + 1), &mut std::io::sink())
        .map_err(|_| bad_request("Invalid gzip report"))?;
    if decoded > MAX_ARCHIVE as u64 {
        return Err(WebError(
            StatusCode::PAYLOAD_TOO_LARGE,
            "Expanded report exceeds 16 MiB",
        ));
    }
    Ok(())
}

impl Kind {
    fn file_type(self) -> &'static str {
        match self {
            Self::Archive => "archive",
            Self::Junit => "junit",
            Self::Dotenv => "dotenv",
            Self::CodeQuality => "codequality",
            Self::Cobertura => "cobertura",
            Self::Jacoco => "jacoco",
            Self::Annotations => "annotations",
        }
    }

    fn upload(format: &Format) -> WebResult<Self> {
        match (
            format.artifact_type.as_deref(),
            format.artifact_format.as_deref(),
        ) {
            (None | Some("archive"), None | Some("zip")) => Ok(Self::Archive),
            (Some("junit"), Some("gzip")) => Ok(Self::Junit),
            (Some("junit"), _) => Err(bad_request("JUnit job reports must use gzip")),
            (Some("dotenv"), Some("gzip")) => Ok(Self::Dotenv),
            (Some("dotenv"), _) => Err(bad_request("Dotenv job reports must use gzip")),
            (Some("codequality"), Some("raw")) => Ok(Self::CodeQuality),
            (Some("codequality"), _) => {
                Err(bad_request("Code Quality job reports must use raw format"))
            }
            (Some("cobertura"), Some("gzip")) => Ok(Self::Cobertura),
            (Some("jacoco"), Some("gzip")) => Ok(Self::Jacoco),
            (Some("cobertura" | "jacoco"), _) => {
                Err(bad_request("Coverage job reports must use gzip"))
            }
            (Some("annotations"), Some("gzip")) => Ok(Self::Annotations),
            (Some("annotations"), _) => Err(bad_request("Job annotations must use gzip")),
            _ => Err(bad_request("Only ZIP job archives are supported")),
        }
    }

    fn validate(self, data: &[u8]) -> WebResult<Parsed> {
        match self {
            Self::Archive => {
                let zip = zip::ZipArchive::new(Cursor::new(data))
                    .map_err(|_| bad_request("Invalid ZIP archive"))?;
                if zip.len() > 65535 {
                    return Err(bad_request("Too many archive entries"));
                }
            }
            Self::Junit | Self::Cobertura | Self::Jacoco => validate_gzip_report(data)?,
            Self::Dotenv => return dotenv::parse(data).map(Parsed::Dotenv),
            Self::Annotations => return annotations::parse(data).map(Parsed::Annotations),
            // Code Quality is retained as uploaded. Parsing findings belongs to the MR feature.
            Self::CodeQuality => {}
        }
        Ok(Parsed::Stored)
    }
}

async fn upload(
    State(app): State<App>,
    Path(id): Path<i64>,
    Query(format): Query<Format>,
    headers: HeaderMap,
    mut form: Multipart,
) -> WebResult<Response> {
    let key = digest(&headers)?;
    let kind = Kind::upload(&format)?;
    let grant = "SELECT p.project_id,coalesce(j.artifact_expire_in,
           (SELECT default_artifacts_expire_in FROM ci_artifact_settings)) FROM ci_jobs j
        JOIN ci_pipelines p ON p.id=j.pipeline_id
        WHERE j.id=$1 AND j.job_token_digest=$2
        AND j.status='running' AND j.deadline_at>now()
        AND CASE $3::text WHEN 'archive' THEN cardinality(j.artifact_paths)>0
                WHEN 'junit' THEN cardinality(j.artifact_junit_paths)>0
                WHEN 'dotenv' THEN cardinality(j.artifact_dotenv_paths)>0
                WHEN 'codequality' THEN cardinality(j.artifact_codequality_paths)>0
                WHEN 'cobertura' THEN j.artifact_coverage_format='cobertura'
                WHEN 'jacoco' THEN j.artifact_coverage_format='jacoco'
                WHEN 'annotations' THEN cardinality(j.artifact_annotations_paths)>0 ELSE false END";
    sqlx::query(grant)
        .bind(id)
        .bind(key.as_slice())
        .bind(kind.file_type())
        .fetch_optional(&app.db)
        .await
        .map_err(internal)?
        .ok_or_else(denied)?;
    let mut file = None;
    while let Some(field) = form
        .next_field()
        .await
        .map_err(|_| bad_request("Malformed artifact form"))?
    {
        if field.name() != Some("file") {
            continue;
        }
        if file.is_some() {
            return Err(bad_request("Duplicate file"));
        }
        let filename = field
            .file_name()
            .filter(|n| {
                !n.is_empty()
                    && n.len() <= 180
                    && !n.chars().any(|c| c.is_control() || c == '/' || c == '\\')
            })
            .ok_or_else(|| bad_request("Invalid archive name"))?
            .to_owned();
        let data = field
            .bytes()
            .await
            .map_err(|_| bad_request("Incomplete archive"))?;
        if data.len() > MAX_ARCHIVE {
            return Err(WebError(
                StatusCode::PAYLOAD_TOO_LARGE,
                "Artifact exceeds 16 MiB",
            ));
        }
        file = Some((filename, data));
    }
    let (filename, data) = file.ok_or_else(|| bad_request("Missing artifact file"))?;
    // Validate without extracting files and preserve the exact uploaded bytes.
    let validator = ARCHIVE_READERS.acquire().await.map_err(internal)?;
    let payload = data.clone();
    let parsed = tokio::task::spawn_blocking(move || {
        let _validator = validator;
        kind.validate(&payload)
    })
    .await
    .map_err(internal)??;
    let sha = Sha256::digest(&data);
    let mut tx = app.db.begin().await.map_err(internal)?;
    let (project, configured): (Uuid, Option<String>) =
        sqlx::query_as(&format!("{grant} FOR UPDATE OF j"))
            .bind(id)
            .bind(key.as_slice())
            .bind(kind.file_type())
            .fetch_optional(&mut *tx)
            .await
            .map_err(internal)?
            .ok_or_else(denied)?;
    let duration = format.expire_in.or(configured);
    let seconds = artifact_expiry::seconds(duration.as_deref().unwrap_or(artifact_expiry::DEFAULT))
        .map_err(|_| bad_request("Invalid artifact expiration"))?;
    if let Parsed::Dotenv(variables) = parsed {
        let variables = serde_json::to_string(&variables).map_err(internal)?;
        let encrypted = app
            .ci_key
            .seal(project, "", Scope::JobDotenv(id), &variables)
            .map_err(internal)?;
        let expires_at: Option<Option<chrono::DateTime<chrono::Utc>>> = sqlx::query_scalar(
            "INSERT INTO ci_job_dotenv_reports(job_id,filename,size,digest,encrypted_variables,expires_at)
              VALUES($1,$2,$3,$4,$5,CASE WHEN EXISTS(
                  SELECT FROM ci_job_artifacts WHERE job_id=$1 AND file_type='archive' AND expires_at IS NULL
              ) THEN NULL ELSE statement_timestamp()+make_interval(secs => $6) END)
             ON CONFLICT(job_id) DO NOTHING RETURNING expires_at",
        )
        .bind(id).bind(filename).bind(data.len() as i32).bind(sha.as_slice()).bind(encrypted).bind(seconds)
        .fetch_optional(&mut *tx).await.map_err(internal)?;
        if let Some(expires_at) = expires_at {
            sqlx::query("UPDATE ci_jobs SET artifacts_expire_at=$2 WHERE id=$1")
                .bind(id)
                .bind(expires_at)
                .execute(&mut *tx)
                .await
                .map_err(internal)?;
        } else {
            let same: bool =
                sqlx::query_scalar("SELECT digest=$2 FROM ci_job_dotenv_reports WHERE job_id=$1")
                    .bind(id)
                    .bind(sha.as_slice())
                    .fetch_one(&mut *tx)
                    .await
                    .map_err(internal)?;
            if !same {
                return Err(bad_request(
                    "Another artifact of the same type already exists",
                ));
            }
        }
        tx.commit().await.map_err(internal)?;
        return Ok(StatusCode::CREATED.into_response());
    }
    let saved: Option<Option<chrono::DateTime<chrono::Utc>>> = sqlx::query_scalar(
        "INSERT INTO ci_job_artifacts(job_id,file_type,filename,data,digest,expires_at)
         VALUES($1,$2,$3,$4,$5,CASE WHEN $2<>'archive' AND EXISTS(
             SELECT FROM ci_job_artifacts WHERE job_id=$1 AND file_type='archive' AND expires_at IS NULL
         ) THEN NULL ELSE statement_timestamp()+make_interval(secs => $6) END)
         ON CONFLICT(job_id,file_type) DO NOTHING RETURNING expires_at",
    )
    .bind(id)
    .bind(kind.file_type())
    .bind(&filename)
    .bind(data.as_ref())
    .bind(sha.as_slice())
    .bind(seconds)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?;
    if let Some(expires_at) = saved {
        let annotations = match parsed {
            Parsed::Annotations(value) => Some(sqlx::types::Json(value)),
            _ => None,
        };
        sqlx::query(
            "UPDATE ci_jobs SET artifacts_expire_at=$2,job_annotations=coalesce($3,job_annotations)
             WHERE id=$1",
        )
        .bind(id)
        .bind(expires_at)
        .bind(annotations)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    } else {
        let same: bool = sqlx::query_scalar(
            "SELECT digest=$2 AND filename=$3 FROM ci_job_artifacts WHERE job_id=$1 AND file_type=$4",
        )
        .bind(id)
        .bind(sha.as_slice())
        .bind(filename)
        .bind(kind.file_type())
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
        if !same {
            return Err(match kind {
                Kind::Archive => WebError(StatusCode::CONFLICT, "Job archive already exists"),
                Kind::Junit
                | Kind::Dotenv
                | Kind::CodeQuality
                | Kind::Cobertura
                | Kind::Jacoco
                | Kind::Annotations => {
                    bad_request("another artifact of the same type already exists")
                }
            });
        }
    }
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::CREATED.into_response())
}

fn file_response(file: Vec<u8>) -> Response {
    (
        [
            (header::CONTENT_TYPE, "application/zip"),
            (
                header::CONTENT_DISPOSITION,
                "attachment; filename=\"artifacts.zip\"",
            ),
            (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
        ],
        Bytes::from(file),
    )
        .into_response()
}

#[derive(Deserialize)]
struct DownloadFormat {
    file_type: Option<String>,
    #[serde(flatten)]
    credentials: QueryCredentials,
}

pub(in crate::v4) async fn native_download(
    app: &App,
    route: &str,
    id: i64,
    headers: &HeaderMap,
    file_type: Option<String>,
) -> WebResult<Response> {
    download(
        State(app.clone()),
        Path((route.to_owned(), id)),
        Query(DownloadFormat {
            file_type,
            credentials: QueryCredentials::default(),
        }),
        headers.clone(),
    )
    .await
}

async fn download(
    State(app): State<App>,
    Path((project, id)): Path<(String, i64)>,
    Query(format): Query<DownloadFormat>,
    headers: HeaderMap,
) -> WebResult<Response> {
    let file_type = format.file_type.as_deref().unwrap_or("archive");
    let downloadable = match file_type {
        "archive" => Some(Kind::Archive),
        "junit" => Some(Kind::Junit),
        "codequality" => Some(Kind::CodeQuality),
        "cobertura" => Some(Kind::Cobertura),
        "jacoco" => Some(Kind::Jacoco),
        _ => None,
    };
    if let Some(kind) = downloadable {
        let (mut tx, project) =
            archive_reader(&app, &project, &headers, &format.credentials, true).await?;
        let response = download_artifact(&mut tx, &project, id, kind, &headers).await?;
        tx.commit().await.map_err(internal)?;
        return Ok(response);
    }
    match file_type {
        "dotenv" => {
            let actor = identify_v4(&app.db, &headers).await?;
            let mut tx = issues::snapshot(&app.db).await?;
            let project =
                find_from_connection(&mut *tx, &actor, &project, READABLE_PROJECTS).await?;
            let exists: bool = sqlx::query_scalar(
                "SELECT EXISTS(SELECT FROM ci_job_dotenv_reports d JOIN ci_jobs j ON j.id=d.job_id
                 JOIN ci_pipelines p ON p.id=j.pipeline_id WHERE d.job_id=$1 AND p.project_id=$2)",
            )
            .bind(id)
            .bind(project.id)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
            Err(if exists {
                issues::forbidden()
            } else {
                missing()
            })
        }
        // These are valid GitLab download types. No corresponding reports are stored yet.
        "accessibility"
        | "api_fuzzing"
        | "container_scanning"
        | "dast"
        | "dependency_scanning"
        | "license_scanning"
        | "lsif"
        | "metrics"
        | "performance"
        | "browser_performance"
        | "load_performance"
        | "sast"
        | "secret_detection"
        | "requirements"
        | "requirements_v2"
        | "cluster_image_scanning"
        | "cyclonedx"
        | "sarif" => Err(missing()),
        _ => Err(bad_request("file_type does not have a valid value")),
    }
}

pub(in crate::v4) fn archive_access(project: &Project) -> WebResult<i16> {
    if project.direct_level.is_none() && project.group_level.is_none() {
        Ok(0)
    } else {
        Ok(i16::from(Permission::from_role(&project.role)?.level()))
    }
}

async fn download_artifact(
    db: &mut PgConnection,
    project: &Project,
    id: i64,
    kind: Kind,
    headers: &HeaderMap,
) -> WebResult<Response> {
    let (any, digests) = validators(headers);
    // Conditional requests need the digest without loading the stored payload.
    let access = archive_access(project)?;
    let (allowed, digest, filename, file): (bool, String, String, Option<Vec<u8>>) =
        sqlx::query_as(
            "SELECT j.artifact_access<=$5,encode(a.digest,'hex'),a.filename,
            CASE WHEN j.artifact_access>$5 OR $3 OR encode(a.digest,'hex')=ANY($4::text[])
                THEN NULL ELSE a.data END
        FROM ci_job_artifacts a JOIN ci_jobs j ON j.id=a.job_id
        JOIN ci_pipelines c ON c.id=j.pipeline_id WHERE j.id=$1 AND c.project_id=$2
            AND a.file_type=$6",
        )
        .bind(id)
        .bind(project.id)
        .bind(any)
        .bind(digests)
        .bind(access)
        .bind(kind.file_type())
        .fetch_optional(db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    if !allowed {
        return Err(issues::forbidden());
    }
    let response = match (kind, file) {
        (Kind::Dotenv | Kind::Annotations, _) => return Err(issues::forbidden()),
        (_, None) => StatusCode::NOT_MODIFIED.into_response(),
        (Kind::Archive, Some(file)) => file_response(file),
        (Kind::Junit | Kind::CodeQuality | Kind::Cobertura | Kind::Jacoco, Some(file)) => {
            let filename = filename.replace('"', "_");
            let disposition = format!("attachment; filename=\"{filename}\"");
            (
                [
                    (header::CONTENT_TYPE, "application/octet-stream"),
                    (header::CONTENT_DISPOSITION, disposition.as_str()),
                    (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
                ],
                Bytes::from(file),
            )
                .into_response()
        }
    };
    with_etag(response, &digest)
}

fn validators(headers: &HeaderMap) -> (bool, Vec<&str>) {
    let mut any = false;
    let mut digests = Vec::new();
    for value in headers
        .get_all(header::IF_NONE_MATCH)
        .iter()
        .filter_map(|value| value.to_str().ok())
        .flat_map(|value| value.split(','))
        .map(str::trim)
    {
        if value == "*" {
            any = true;
        } else if let Some(value) = value.trim_start_matches("W/").strip_prefix('"')
            && let Some(digest) = value.strip_suffix('"')
        {
            digests.push(digest);
        }
    }
    (any, digests)
}

fn with_etag(mut response: Response, digest: &str) -> WebResult<Response> {
    response.headers_mut().insert(
        header::ETAG,
        format!("\"{digest}\"").parse().map_err(internal)?,
    );
    Ok(response)
}

async fn download_keep_entry(
    State(app): State<App>,
    Path((project, id)): Path<(String, i64)>,
    credentials: Query<QueryCredentials>,
    headers: HeaderMap,
) -> WebResult<Response> {
    download_entry(
        State(app),
        Path((project, id, "keep".into())),
        credentials,
        headers,
    )
    .await
}

async fn download_entry(
    State(app): State<App>,
    Path((project, id, path)): Path<(String, i64, String)>,
    Query(credentials): Query<QueryCredentials>,
    headers: HeaderMap,
) -> WebResult<Response> {
    let (tx, project) = archive_reader(&app, &project, &headers, &credentials, false).await?;
    entry_response(tx, &project, id, &path, &headers, true).await
}

pub(in crate::v4) async fn native_entry(
    app: &App,
    route: &str,
    id: i64,
    path: &str,
    headers: &HeaderMap,
) -> WebResult<Response> {
    let (tx, project) =
        archive_reader(app, route, headers, &QueryCredentials::default(), false).await?;
    entry_response(tx, &project, id, path, headers, true).await
}

// CE's by-ref route asks Workhorse to detect the content of an attachment.
// SafeContentHeaders forces binary downloads except for SVG images. The
// legacy job-ID route instead keeps the MIME type inferred from the name.
fn ref_entry_type(bytes: &[u8]) -> &'static str {
    use regex::bytes::Regex;
    use std::sync::LazyLock;

    static COMMENTS: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"(?s-u)<!--.*?-->").unwrap());
    static SVG: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"(?i-u)^\s*(?:<\?xml[^>]*>\s*)?(?:<!doctype svg[^>]*>\s*)?<svg").unwrap()
    });
    let prefix = &bytes[..bytes.len().min(4096)];
    let binary = prefix.len() >= 24 && prefix[..24].iter().any(|&byte| byte <= 8);
    if !binary && SVG.is_match(&COMMENTS.replace_all(prefix, &b""[..])) {
        "image/svg+xml"
    } else {
        "application/octet-stream"
    }
}

async fn entry_response(
    mut tx: Transaction<'static, Postgres>,
    project: &Project,
    id: i64,
    path: &str,
    headers: &HeaderMap,
    by_job_id: bool,
) -> WebResult<Response> {
    if path.chars().any(char::is_control) {
        return Err(bad_request("Invalid artifact path"));
    }
    let (digest, archive, permit) = load_archive(&mut tx, project, id, by_job_id).await?;
    tx.commit().await.map_err(internal)?;
    let tag = format!("{:x}", Sha256::digest(format!("{digest}:{path}")));
    let (any, candidates) = validators(headers);
    let matched = any || candidates.contains(&tag.as_str());
    let filename = path.rsplit('/').next().unwrap_or_default().to_owned();
    let path = path.to_owned();
    let file = tokio::task::spawn_blocking(move || {
        let _permit = permit;
        read_entry(archive, &path, matched)
    })
    .await
    .map_err(internal)??;
    let Some(file) = file else {
        return with_etag(StatusCode::NOT_MODIFIED.into_response(), &tag);
    };
    // Workhorse skips content detection for an empty buffer. In that case
    // even the by-ref route retains the type set by the ZIP entry writer.
    let mut media = if by_job_id || file.is_empty() {
        mime_guess::from_path(&filename)
            .first_or_octet_stream()
            .to_string()
    } else {
        ref_entry_type(&file).to_owned()
    };
    if media.starts_with("text/") {
        media.push_str("; charset=utf-8");
    }
    let escaped = filename.replace('\\', "\\\\").replace('"', "\\\"");
    let disposition =
        header::HeaderValue::from_bytes(format!("attachment; filename=\"{escaped}\"").as_bytes())
            .map_err(internal)?;
    let response = (
        [
            (header::CONTENT_TYPE, media.parse().map_err(internal)?),
            (header::CONTENT_DISPOSITION, disposition),
            (
                header::X_CONTENT_TYPE_OPTIONS,
                header::HeaderValue::from_static("nosniff"),
            ),
        ],
        Bytes::from(file),
    )
        .into_response();
    with_etag(response, &tag)
}

pub(in crate::v4) async fn archive_reader(
    app: &App,
    route: &str,
    headers: &HeaderMap,
    credentials: &QueryCredentials,
    direct_download: bool,
) -> WebResult<(Transaction<'static, Postgres>, Project)> {
    let actor = viewer(app, headers).await?;
    let mut tx = issues::snapshot(&app.db).await?;
    let project = find_from_connection(&mut *tx, &actor, route, READABLE_PROJECTS).await?;
    let level = project.direct_level.max(project.group_level);
    let settings = ci_visibility::stored(&mut *tx, &project).await?;
    if level.is_none() {
        if project.visibility != "public" || settings.is_none() {
            if direct_download && actor.is_empty() && project.visibility == "public" {
                return Err(WebError(StatusCode::UNAUTHORIZED, "Credentials required"));
            }
            return Err(missing());
        }
        if actor.is_empty() && credentials.supplied(headers) {
            return Err(WebError(StatusCode::UNAUTHORIZED, "Credentials required"));
        }
    }
    if settings.is_some_and(|settings| !settings.permits(&project.visibility, level)) {
        return Err(issues::forbidden());
    }
    Ok((tx, project))
}

async fn available_archive(
    app: &App,
    project: &str,
    id: i64,
    headers: &HeaderMap,
    credentials: &QueryCredentials,
) -> WebResult<(String, Vec<u8>, tokio::sync::SemaphorePermit<'static>)> {
    let (mut tx, project) = archive_reader(app, project, headers, credentials, false).await?;
    let archive = load_archive(&mut tx, &project, id, true).await?;
    tx.commit().await.map_err(internal)?;
    Ok(archive)
}

async fn load_archive(
    db: &mut PgConnection,
    project: &Project,
    id: i64,
    require_available: bool,
) -> WebResult<(String, Vec<u8>, tokio::sync::SemaphorePermit<'static>)> {
    let permit = ARCHIVE_READERS.acquire().await.map_err(internal)?;
    let access = archive_access(project)?;
    let (digest, archive): (String, Option<Vec<u8>>) = sqlx::query_as(
        "SELECT encode(a.digest,'hex'),CASE WHEN j.artifact_access<=$4 THEN a.data END
         FROM ci_job_artifacts a JOIN ci_jobs j ON j.id=a.job_id AND a.file_type='archive'
         JOIN ci_pipelines p ON p.id=j.pipeline_id WHERE j.id=$1 AND p.project_id=$2
         AND ($3=false OR (a.expires_at<=statement_timestamp() AND j.finished_at IS NOT NULL
            AND forge_ci_artifacts_released(p.id)) IS NOT TRUE)",
    )
    .bind(id)
    .bind(project.id)
    .bind(require_available)
    .bind(access)
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    Ok((digest, archive.ok_or_else(issues::forbidden)?, permit))
}

fn read_entry(archive: Vec<u8>, path: &str, matched: bool) -> WebResult<Option<Vec<u8>>> {
    let mut zip = zip::ZipArchive::new(Cursor::new(archive))
        .map_err(|_| bad_request("Invalid artifact ZIP"))?;
    let entry = zip.by_name(path).map_err(|_| missing())?;
    if !entry.is_file() || entry.is_symlink() || entry.enclosed_name().is_none() {
        return Err(missing());
    }
    let size = entry.size();
    if size > MAX_ARCHIVE as u64 {
        return Err(WebError(
            StatusCode::PAYLOAD_TOO_LARGE,
            "Artifact member exceeds 16 MiB",
        ));
    }
    if matched {
        return Ok(None);
    }
    let mut data = Vec::with_capacity(size as usize);
    entry
        .take(size + 1)
        .read_to_end(&mut data)
        .map_err(|_| bad_request("Invalid artifact ZIP member"))?;
    if data.len() as u64 != size {
        return Err(bad_request("Invalid artifact ZIP member size"));
    }
    Ok(Some(data))
}

async fn erase(
    State(app): State<App>,
    Path((project, id)): Path<(String, i64)>,
    headers: HeaderMap,
) -> WebResult<(StatusCode, Json<Value>)> {
    let (scope, repo, token) = crate::v4::refs::write::writable(&app, &headers, &project).await?;
    let (_guard, mut tx, permission) =
        crate::v4::pipeline_create::management_lease(&app, &repo, &token).await?;
    ci_visibility::existing_reader(&mut *tx, &scope).await?;
    let (actor, branch, tag): (String, String, bool) = sqlx::query_as(
        "SELECT coalesce(j.retry_actor,c.actor),c.branch,c.tag
         FROM ci_jobs j JOIN ci_pipelines c ON c.id=j.pipeline_id
         WHERE j.id=$1 AND c.project_id=$2 AND j.bridge_includes IS NULL FOR UPDATE OF j",
    )
    .bind(id)
    .bind(scope.id)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    if permission < Permission::Maintain
        && (repo.actor != actor
            || crate::ci::is_protected(&repo, &branch, tag).map_err(internal)?)
    {
        return Err(issues::forbidden());
    }
    // A canceled manual attempt may never have produced either a trace or artifacts.
    sqlx::query(
        "UPDATE ci_jobs SET trace=''::bytea,erased_at=now(),artifacts_expire_at=NULL
         WHERE id=$1 AND status IN ('success','failed','canceled','skipped')
           AND (octet_length(trace)>0 OR EXISTS(SELECT FROM ci_job_artifacts WHERE job_id=$1)
                OR EXISTS(SELECT FROM ci_job_dotenv_reports WHERE job_id=$1)) RETURNING id",
    )
    .bind(id)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or(WebError(
        StatusCode::FORBIDDEN,
        "403 Forbidden - Job is not erasable!",
    ))?;
    remove_artifacts(&mut tx, id).await?;
    tx.commit().await.map_err(internal)?;
    Ok((
        StatusCode::CREATED,
        crate::v4::ci_jobs::one(&app, &project, id, &headers, false).await?,
    ))
}

async fn remove(
    State(app): State<App>,
    Path((project, id)): Path<(String, i64)>,
    headers: HeaderMap,
) -> WebResult<StatusCode> {
    let mut tx = lock_job(&app, &project, &headers, id, Permission::Maintain).await?;
    remove_artifacts(&mut tx, id).await?;
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

async fn remove_artifacts(db: &mut PgConnection, id: i64) -> WebResult<()> {
    sqlx::query(
        "WITH removed AS (DELETE FROM ci_job_artifacts WHERE job_id=$1)
         DELETE FROM ci_job_dotenv_reports WHERE job_id=$1",
    )
    .bind(id)
    .execute(db)
    .await
    .map_err(internal)?;
    Ok(())
}

async fn keep(
    State(app): State<App>,
    Path((project, id)): Path<(String, i64)>,
    headers: HeaderMap,
) -> WebResult<Json<Value>> {
    keep_with_policy(&app, &project, id, &headers, false).await?;
    super::super::ci_jobs::detail(State(app), Path((project, id)), headers).await
}

pub(in crate::v4) async fn keep_archive(
    app: &App,
    project: &str,
    id: i64,
    headers: &HeaderMap,
) -> WebResult<()> {
    keep_with_policy(app, project, id, headers, true).await
}

async fn keep_with_policy(
    app: &App,
    project: &str,
    id: i64,
    headers: &HeaderMap,
    retain_expired: bool,
) -> WebResult<()> {
    let mut tx = lock_job(app, project, headers, id, Permission::Write).await?;
    sqlx::query(
        "WITH archive AS (
           UPDATE ci_job_artifacts a SET expires_at=NULL FROM ci_jobs j
           WHERE a.job_id=$1 AND j.id=a.job_id AND a.file_type='archive'
             AND (a.expires_at IS NULL OR a.expires_at>=statement_timestamp()
                 OR ($2 AND (j.finished_at IS NULL OR NOT forge_ci_artifacts_released(j.pipeline_id))))
           RETURNING a.job_id
         ), typed AS (
           UPDATE ci_job_artifacts a SET expires_at=NULL FROM ci_jobs j,archive
           WHERE a.job_id=archive.job_id AND j.id=a.job_id AND a.file_type<>'archive'
             AND (a.expires_at<=statement_timestamp() AND j.finished_at IS NOT NULL
                 AND forge_ci_artifacts_released(j.pipeline_id)) IS NOT TRUE
         ), report AS (
           UPDATE ci_job_dotenv_reports d SET expires_at=NULL FROM ci_jobs j,archive
           WHERE d.job_id=archive.job_id AND j.id=d.job_id
             AND (d.expires_at<=statement_timestamp() AND j.finished_at IS NOT NULL
                 AND forge_ci_artifacts_released(j.pipeline_id)) IS NOT TRUE
         ) SELECT job_id FROM archive",
    )
    .bind(id)
    .bind(retain_expired)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    sqlx::query("UPDATE ci_jobs SET artifacts_expire_at=NULL WHERE id=$1")
        .bind(id)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(())
}

async fn lock_job(
    app: &App,
    project: &str,
    headers: &HeaderMap,
    id: i64,
    required: Permission,
) -> WebResult<Transaction<'static, Postgres>> {
    let (actor, digest) = authenticated_v4(&app.db, headers).await?;
    let project = super::super::find(app, &actor, project).await?;
    let permission = Permission::from_role(&project.role)?;
    if permission < required {
        return Err(issues::forbidden());
    }
    let mut tx = app.db.begin().await.map_err(internal)?;
    let permission =
        crate::push_access::lock_membership(&mut tx, project.id, &actor, permission).await?;
    lock_token(&mut tx, &actor, &digest).await?;
    if permission < required {
        return Err(issues::forbidden());
    }
    // Serialize with uploads for the same job and refuse IDs outside the requested project.
    sqlx::query(
        "SELECT j.id FROM ci_jobs j JOIN ci_pipelines p ON p.id=j.pipeline_id
         WHERE j.id=$1 AND p.project_id=$2 AND j.bridge_includes IS NULL FOR UPDATE OF j",
    )
    .bind(id)
    .bind(project.id)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    Ok(tx)
}

pub(super) async fn expire_archives(db: &sqlx::PgPool) -> WebResult<()> {
    // Child artifacts inherit retention from their root. Protect both the latest completed
    // pipeline and the latest successful one for each branch or tag.
    sqlx::query(
        "WITH expired AS (
            SELECT a.job_id,a.file_type FROM ci_job_artifacts a JOIN ci_jobs j ON j.id=a.job_id
            WHERE a.expires_at<=statement_timestamp() AND j.finished_at IS NOT NULL
            AND forge_ci_artifacts_released(j.pipeline_id)
            ORDER BY a.expires_at,a.job_id,a.file_type LIMIT 100 FOR UPDATE OF a SKIP LOCKED
        )
        DELETE FROM ci_job_artifacts a USING expired e
        WHERE a.job_id=e.job_id AND a.file_type=e.file_type AND a.expires_at<=statement_timestamp()",
    )
    .execute(db)
    .await
    .map_err(internal)?;
    sqlx::query(
        "WITH expired AS (
            SELECT d.job_id FROM ci_job_dotenv_reports d JOIN ci_jobs j ON j.id=d.job_id
            WHERE d.expires_at<=statement_timestamp() AND j.finished_at IS NOT NULL
            AND forge_ci_artifacts_released(j.pipeline_id)
            ORDER BY d.expires_at,d.job_id LIMIT 100 FOR UPDATE OF d SKIP LOCKED
        )
        DELETE FROM ci_job_dotenv_reports d USING expired e
        WHERE d.job_id=e.job_id AND d.expires_at<=statement_timestamp()",
    )
    .execute(db)
    .await
    .map_err(internal)?;
    Ok(())
}

async fn dependency(
    State(app): State<App>,
    Path(producer): Path<i64>,
    headers: HeaderMap,
) -> WebResult<Response> {
    let key = digest(&headers)?;
    let file=sqlx::query_scalar("SELECT a.data FROM ci_jobs consumer
        JOIN ci_job_artifact_sources source ON source.consumer=consumer.id
        JOIN ci_job_artifacts a ON a.job_id=source.producer AND a.file_type='archive'
        WHERE consumer.job_token_digest=$1 AND consumer.deadline_at>now() AND consumer.status='running' AND source.producer=$2")
        .bind(key.as_slice()).bind(producer).fetch_optional(&app.db).await.map_err(internal)?.ok_or_else(denied)?;
    Ok(file_response(file))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn by_ref_attachments_use_content_and_never_inline_markup() {
        for bytes in [
            b"route-probe\n".as_slice(),
            b"<html><svg></svg></html>",
            b"<svg>\0binary data in attachment",
        ] {
            assert_eq!(ref_entry_type(bytes), "application/octet-stream");
        }
        let svg = b"<?xml version=\"1.0\"?>\n<!-- title --><!DOCTYPE svg><svg></svg>";
        assert_eq!(ref_entry_type(svg), "image/svg+xml");
    }

    #[test]
    fn checks_the_declared_member_limit_before_reading() {
        let mut writer = zip::ZipWriter::new(Cursor::new(Vec::new()));
        writer
            .start_file(
                "large.txt",
                zip::write::SimpleFileOptions::default()
                    .compression_method(zip::CompressionMethod::Deflated),
            )
            .unwrap();
        std::io::copy(
            &mut std::io::repeat(b'a').take(MAX_ARCHIVE as u64 + 1),
            &mut writer,
        )
        .unwrap();
        let archive = writer.finish().unwrap().into_inner();
        let result = read_entry(archive, "large.txt", false).unwrap_err();
        assert_eq!(result.0, StatusCode::PAYLOAD_TOO_LARGE);
    }
}
