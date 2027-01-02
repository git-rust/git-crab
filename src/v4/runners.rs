use super::{
    Pagination, bad_request, groups,
    input::{Input, NestedInput},
    issues,
};
use crate::{
    App,
    access::{
        Permission, WebError, WebResult, authenticated_v4, identify_v4, internal, lock_token,
        missing,
    },
};
use axum::{
    Json, Router,
    extract::{ConnectInfo, OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode, Uri},
    response::Response,
    routing::{get, post},
};
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use uuid::Uuid;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route("/user/runners", post(create))
        .route("/projects/{id}/runners", get(list))
        .route("/runners/verify", post(verify))
        .route("/runners/{id}", get(show).put(update).delete(remove))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct NewRunner {
    runner_type: String,
    project_id: i64,
    #[serde(default)]
    description: String,
    #[serde(default)]
    paused: bool,
    tag_list: Option<RunnerTags>,
    run_untagged: Option<bool>,
    access_level: Option<String>,
    maximum_timeout: Option<i32>,
}

#[derive(Deserialize)]
#[serde(untagged)]
enum RunnerTags {
    Values(Vec<String>),
    Csv(String),
}

impl RunnerTags {
    fn validated(self) -> WebResult<Vec<String>> {
        let mut tags = match self {
            Self::Values(values) => values,
            Self::Csv(csv) => split_tags(&csv),
        };
        if tags.len() > 50
            || tags.iter().any(|tag| {
                tag.trim().is_empty()
                    || tag.chars().count() > 255
                    || tag.chars().any(char::is_control)
            })
        {
            return Err(bad_request("Invalid runner tags"));
        }
        let mut seen = std::collections::HashSet::new();
        tags.retain(|tag| seen.insert(tag.clone()));
        Ok(tags)
    }
}

fn validate_admission(tags: &[String], run_untagged: bool, access: Option<&str>) -> WebResult<()> {
    if !run_untagged && tags.is_empty() {
        return Err(bad_request(
            "Runner needs tags or permission to run untagged jobs",
        ));
    }
    if access.is_some_and(|level| !matches!(level, "not_protected" | "ref_protected")) {
        return Err(bad_request("access_level does not have a valid value"));
    }
    Ok(())
}

fn validate_timeout(seconds: Option<i32>) -> WebResult<()> {
    if seconds.is_some_and(|seconds| seconds < 600) {
        return Err(bad_request(
            "Maximum timeout needs to be at least 10 minutes",
        ));
    }
    Ok(())
}

async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    NestedInput(input): NestedInput<NewRunner>,
) -> WebResult<(StatusCode, Json<Value>)> {
    let (actor, credential) = authenticated_v4(&app.db, &headers).await?;
    if input.runner_type != "project_type" {
        return Err(bad_request("Only project runners are supported"));
    }
    if input.description.chars().count() > 255 || input.description.contains('\0') {
        return Err(bad_request("Invalid runner description"));
    }
    let tags = input
        .tag_list
        .map(RunnerTags::validated)
        .transpose()?
        .unwrap_or_default();
    let run_untagged = input.run_untagged.unwrap_or(true);
    validate_admission(&tags, run_untagged, input.access_level.as_deref())?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock(&mut tx).await?;
    let row: Option<(Uuid, String)> =
        sqlx::query_as("SELECT id,role FROM project_access WHERE api_id=$1 AND actor=$2")
            .bind(input.project_id)
            .bind(&actor)
            .fetch_optional(&mut *tx)
            .await
            .map_err(internal)?;
    let (project, role) = row.ok_or_else(missing)?;
    if Permission::from_role(&role)? < Permission::Maintain {
        return Err(issues::forbidden());
    }
    lock_token(&mut tx, &actor, &credential).await?;
    validate_timeout(input.maximum_timeout)?;
    let token = format!(
        "glrt-{}{}",
        Uuid::new_v4().simple(),
        Uuid::new_v4().simple()
    );
    let digest = Sha256::digest(token.as_bytes());
    let id:i64=sqlx::query_scalar("INSERT INTO ci_project_runners(project_id,creator,token_digest,description,paused,tags,run_untagged,maximum_timeout,access_level)
        VALUES($1,$2,$3,$4,$5,$6,$7,$8,coalesce($9,'not_protected')) RETURNING id")
        .bind(project).bind(actor).bind(digest.as_slice()).bind(input.description).bind(input.paused).bind(tags).bind(run_untagged)
        .bind(input.maximum_timeout).bind(input.access_level)
        .fetch_one(&mut *tx).await.map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok((
        StatusCode::CREATED,
        Json(json!({"id":id,"token":token,"token_expires_at":Value::Null})),
    ))
}

#[derive(Deserialize)]
pub(super) struct Verification {
    pub(super) token: String,
    pub(super) system_id: Option<String>,
    info: Option<ManagerInfo>,
}
#[derive(Deserialize, Default)]
struct ManagerInfo {
    features: Option<RunnerFeatures>,
    version: Option<String>,
    revision: Option<String>,
    platform: Option<String>,
    architecture: Option<String>,
}
#[derive(Deserialize, Default)]
struct RunnerFeatures {
    #[serde(default)]
    cancel_gracefully: bool,
}
impl Verification {
    pub(super) fn graceful_cancel(&self) -> bool {
        self.info
            .as_ref()
            .and_then(|info| info.features.as_ref())
            .is_some_and(|f| f.cancel_gracefully)
    }
}
fn denied() -> WebError {
    WebError(StatusCode::FORBIDDEN, "Invalid runner credentials")
}

async fn verify(
    State(app): State<App>,
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    Input(input): Input<Verification>,
) -> WebResult<Json<Value>> {
    let mut tx = app.db.begin().await.map_err(internal)?;
    let id = contact(&mut tx, &input, peer.ip()).await?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(
        json!({"id":id,"token":input.token,"token_expires_at":Value::Null}),
    ))
}

pub(super) async fn contact(
    db: &mut sqlx::PgConnection,
    input: &Verification,
    peer: std::net::IpAddr,
) -> WebResult<i64> {
    let token = &input.token;
    let system = input
        .system_id
        .as_deref()
        .filter(|s| {
            !s.is_empty()
                && s.len() <= 64
                && s.bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
        })
        .ok_or_else(denied)?;
    if !token.starts_with("glrt-") || token.len() > 256 {
        return Err(denied());
    }
    let digest = Sha256::digest(token.as_bytes());
    let id: i64 =
        sqlx::query_scalar("SELECT id FROM ci_project_runners WHERE token_digest=$1 FOR SHARE")
            .bind(digest.as_slice())
            .fetch_optional(&mut *db)
            .await
            .map_err(internal)?
            .ok_or_else(denied)?;
    let info = input.info.as_ref();
    let bounded = |value: Option<&String>| {
        value
            .filter(|s| s.len() <= 128 && !s.chars().any(char::is_control))
            .cloned()
    };
    sqlx::query("INSERT INTO ci_runner_managers(runner_id,system_id,version,revision,platform,architecture,ip_address)
        VALUES($1,$2,$3,$4,$5,$6,$7::text::inet) ON CONFLICT(runner_id,system_id) DO UPDATE SET contacted_at=now(),
        version=coalesce(excluded.version,ci_runner_managers.version),revision=coalesce(excluded.revision,ci_runner_managers.revision),
        platform=coalesce(excluded.platform,ci_runner_managers.platform),architecture=coalesce(excluded.architecture,ci_runner_managers.architecture),
        ip_address=excluded.ip_address")
        .bind(id).bind(system).bind(bounded(info.and_then(|i|i.version.as_ref()))).bind(bounded(info.and_then(|i|i.revision.as_ref())))
        .bind(bounded(info.and_then(|i|i.platform.as_ref()))).bind(bounded(info.and_then(|i|i.architecture.as_ref())))
        .bind(peer.to_string()).execute(&mut *db).await.map_err(internal)?;
    Ok(id)
}

pub(super) async fn heartbeat_job(
    db: &sqlx::PgPool,
    job: i64,
    digest: &[u8],
    peer: std::net::IpAddr,
) -> WebResult<()> {
    // CE caches every heartbeat and persists it after 40–55 minutes. GitCrab only stores contact in PostgreSQL.
    sqlx::query(
        "UPDATE ci_runner_managers m SET contacted_at=now(),ip_address=$3::text::inet
         FROM ci_jobs j JOIN ci_pipelines c ON c.id=j.pipeline_id JOIN forge_projects p ON p.id=c.project_id
         WHERE j.id=$1 AND j.job_token_digest=$2 AND j.status IN ('running','canceling')
           AND j.deadline_at>now()-make_interval(secs=>$4::integer) AND p.deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(p.namespace_id)
           AND m.runner_id=j.runner_id AND m.system_id=j.manager_system_id
           AND m.contacted_at <= now()-interval '40 minutes'",
    )
    .bind(job)
    .bind(digest)
    .bind(peer.to_string())
    .bind(super::coordinator::FINAL_UPDATE_GRACE_SECONDS)
    .execute(db)
    .await
    .map_err(internal)?;
    Ok(())
}

#[derive(Deserialize)]
struct RunnerQuery {
    #[serde(flatten)]
    pagination: Pagination,
    paused: Option<String>,
    status: Option<String>,
    version_prefix: Option<String>,
}

fn tag_filter(uri: &Uri) -> WebResult<Vec<String>> {
    let mut fields = Vec::new();
    let mut scalar = false;
    for (key, value) in url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes()) {
        match key.as_ref() {
            "tag_list" => {
                scalar = true;
                fields.clear();
                fields.push(value);
            }
            "tag_list[]" if scalar => return Err(bad_request("Invalid tag_list form")),
            "tag_list[]" => fields.push(value),
            _ => {}
        }
    }
    // CE splits and trims the CSV fields before parsing quoted tag names.
    let normalized = fields
        .iter()
        .flat_map(|field| field.split(',').map(str::trim))
        .collect::<Vec<_>>()
        .join(", ");
    let mut tags = split_tags(&normalized);
    tags.sort_unstable();
    tags.dedup();
    Ok(tags)
}

fn split_tags(csv: &str) -> Vec<String> {
    let mut tags = Vec::new();
    let mut rest = csv.trim_start();
    while !rest.is_empty() {
        let quoted = rest
            .chars()
            .next()
            .filter(|kind| matches!(kind, '"' | '\''))
            .and_then(|kind| rest[1..].split_once(kind))
            .and_then(|(tag, suffix)| {
                let suffix = suffix.trim_start();
                if suffix.is_empty() {
                    Some((tag, suffix))
                } else {
                    suffix.strip_prefix(',').map(|tail| (tag, tail))
                }
            });
        let (tag, tail) = quoted.unwrap_or_else(|| rest.split_once(',').unwrap_or((rest, "")));
        let tag = tag.trim();
        if !tag.is_empty() {
            tags.push(tag.to_owned());
        }
        rest = tail.trim_start();
    }
    tags
}

fn version_filter(mut prefix: String) -> WebResult<(String, &'static str)> {
    if !prefix
        .as_bytes()
        .first()
        .is_some_and(|byte| byte.is_ascii_digit() || matches!(byte, b'+' | b'.'))
        || prefix.contains('\0')
    {
        return Err(bad_request("Invalid runner version prefix"));
    }
    let components = prefix.split_terminator('.').count();
    let pattern = match components {
        1 => r"^[0-9]+\.",
        2 => r"^[0-9]+\.[0-9]+\.",
        _ => r"^[0-9]+\.[0-9]+\.[0-9]+",
    };
    if components <= 2 && !prefix.ends_with('.') {
        prefix.push('.');
    }
    Ok((prefix, pattern))
}

async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    OriginalUri(uri): OriginalUri,
    Query(q): Query<RunnerQuery>,
) -> WebResult<Response> {
    let ctx = issues::Context::load(&app, &headers, &id).await?;
    if ctx.permission < Permission::Maintain {
        return Err(issues::forbidden());
    }
    let page = q.pagination.validate()?;
    // Grape coerces an empty boolean to nil. GitLab treats a present nil as false.
    let paused = match q.paused.as_deref() {
        None => None,
        Some(
            "1" | "on" | "On" | "ON" | "t" | "true" | "True" | "TRUE" | "T" | "y" | "yes" | "Yes"
            | "YES" | "Y",
        ) => Some(true),
        Some(
            "" | "0" | "off" | "Off" | "OFF" | "f" | "false" | "False" | "FALSE" | "F" | "n" | "no"
            | "No" | "NO" | "N",
        ) => Some(false),
        Some(_) => return Err(bad_request("Invalid paused value")),
    };
    let status = match q.status.as_deref() {
        status @ (None
        | Some(
            "online" | "offline" | "stale" | "never_contacted" | "active" | "paused",
        )) => status,
        Some(_) => return Err(bad_request("Invalid runner status")),
    };
    let tags = tag_filter(&uri)?;
    let (version, pattern) = q.version_prefix.map(version_filter).transpose()?.unzip();
    // CE returns a row for each matching manager when a version filter is present.
    const FILTERED_RUNNERS: &str = "FROM forge_filtered_project_runners($1,$2,$3) r
        LEFT JOIN ci_runner_managers m ON $5::text IS NOT NULL AND m.runner_id=r.id
        WHERE $4::text[] <@ r.tags AND ($5 IS NULL OR substring(m.version from $6::text)=$5)";
    let mut tx = issues::snapshot(&app.db).await?;
    let count_query = format!("SELECT count(*) {FILTERED_RUNNERS}");
    let total: i64 = sqlx::query_scalar(&count_query)
        .bind(ctx.project.id)
        .bind(paused)
        .bind(status)
        .bind(&tags)
        .bind(version.as_deref())
        .bind(pattern)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let rows_query = format!(
        "SELECT forge_runner_entity(r,$9) {FILTERED_RUNNERS} ORDER BY r.id DESC LIMIT $7 OFFSET $8"
    );
    let rows: Vec<Value> = sqlx::query_scalar(&rows_query)
        .bind(ctx.project.id)
        .bind(paused)
        .bind(status)
        .bind(&tags)
        .bind(version.as_deref())
        .bind(pattern)
        .bind(i64::from(page.size))
        .bind(page.offset() as i64)
        .bind(app.origin.as_str())
        .fetch_all(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    page.response(&app.origin, &uri, rows, total as u64)
}

async fn show(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<i64>,
) -> WebResult<Json<Value>> {
    let actor = identify_v4(&app.db, &headers).await?;
    let details: Option<Option<Value>> = sqlx::query_scalar(
        "SELECT CASE WHEN p.role IN ('owner','maintainer') THEN forge_runner_details(r,$3) END
         FROM ci_project_runners r LEFT JOIN project_access p ON p.id=r.project_id AND p.actor=$2
         WHERE r.id=$1",
    )
    .bind(id)
    .bind(actor)
    .bind(app.origin.as_str())
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?;
    Ok(Json(
        details.ok_or_else(missing)?.ok_or_else(issues::forbidden)?,
    ))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RunnerUpdate {
    paused: Option<bool>,
    active: Option<bool>,
    tag_list: Option<RunnerTags>,
    run_untagged: Option<bool>,
    access_level: Option<String>,
    #[serde(default, deserialize_with = "super::present")]
    maximum_timeout: Option<Option<i32>>,
}

async fn update(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<i64>,
    NestedInput(input): NestedInput<RunnerUpdate>,
) -> WebResult<Json<Value>> {
    let (actor, credential) = authenticated_v4(&app.db, &headers).await?;
    if input.active.is_some() && input.paused.is_some() {
        return Err(bad_request("active, paused are mutually exclusive"));
    }
    let paused = input.paused.or(input.active.map(|active| !active));
    if paused.is_none()
        && input.tag_list.is_none()
        && input.run_untagged.is_none()
        && input.access_level.is_none()
        && input.maximum_timeout.is_none()
    {
        return Err(bad_request("At least one runner setting is required"));
    }
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock(&mut tx).await?;
    let (permitted, tags, run_untagged): (bool, Vec<String>, bool) = sqlx::query_as(
        "SELECT coalesce(p.role IN ('owner','maintainer'),false),r.tags,r.run_untagged FROM ci_project_runners r
         LEFT JOIN project_access p ON p.id=r.project_id AND p.actor=$2 WHERE r.id=$1",
    )
    .bind(id)
    .bind(&actor)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    if !permitted {
        return Err(issues::forbidden());
    }
    lock_token(&mut tx, &actor, &credential).await?;
    let tags = input
        .tag_list
        .map(RunnerTags::validated)
        .transpose()?
        .unwrap_or(tags);
    let run_untagged = input.run_untagged.unwrap_or(run_untagged);
    validate_admission(&tags, run_untagged, input.access_level.as_deref())?;
    validate_timeout(input.maximum_timeout.flatten())?;
    let details: Value = sqlx::query_scalar(
        "UPDATE ci_project_runners r SET paused=coalesce($2,r.paused),tags=$3,run_untagged=$4,
         access_level=coalesce($5,r.access_level),maximum_timeout=CASE WHEN $6 THEN $7 ELSE r.maximum_timeout END
         WHERE r.id=$1 RETURNING forge_runner_details(r,$8)",
    )
    .bind(id)
    .bind(paused)
    .bind(tags)
    .bind(run_untagged)
    .bind(input.access_level)
    .bind(input.maximum_timeout.is_some())
    .bind(input.maximum_timeout.flatten())
    .bind(app.origin.as_str())
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(details))
}

async fn remove(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<i64>,
) -> WebResult<StatusCode> {
    let actor = identify_v4(&app.db, &headers).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock(&mut tx).await?;
    let count=sqlx::query("DELETE FROM ci_project_runners r USING project_access p WHERE r.id=$1 AND p.id=r.project_id
        AND p.actor=$2 AND p.role IN ('owner','maintainer')").bind(id).bind(actor).execute(&mut *tx).await.map_err(internal)?.rows_affected();
    if count != 1 {
        return Err(missing());
    }
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}
