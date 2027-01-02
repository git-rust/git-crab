use super::{
    Pagination, bad_request, ci_job_token_scope, groups, input, issues, pipeline_create,
    pipeline_variables, pipelines, profiles, refs::write,
};
use crate::{
    App,
    access::{Permission, WebError, WebResult, identify_v4, internal, missing},
    ci::{self, PipelineSource, secrets::Scope},
};
use axum::{
    Json, Router,
    extract::{FromRequest, Multipart, OriginalUri, Path, Query, RawForm, Request, State},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Response},
    routing::{get, post},
};
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use chrono::{DateTime, Days, SecondsFormat, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use sqlx::{Executor, PgConnection, Postgres, Transaction};
use std::{collections::BTreeMap, fs::File};
use uuid::Uuid;

const PREFIX: &str = "glptt-";
const STORE: &str = "SELECT t.id, t.project_id, t.owner, a.api_id AS owner_id, t.description,
    t.encrypted_token, t.short_token, t.expires_at, t.created_at, t.updated_at,
    COALESCE((SELECT p.created_at FROM ci_pipelines p
              WHERE p.project_id=t.project_id AND p.trigger_id=t.id
              ORDER BY p.id DESC LIMIT 1), t.last_used) AS last_used
    FROM ci_pipeline_triggers t JOIN accounts a ON a.username=t.owner";
const NO_STORE: [(header::HeaderName, &str); 1] = [(header::CACHE_CONTROL, "no-store")];

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route("/projects/{id}/triggers", get(list).post(create))
        .route(
            "/projects/{id}/triggers/{number}",
            get(detail).put(update).delete(remove),
        )
        .route("/projects/{id}/trigger/pipeline", post(trigger))
        .route(
            "/projects/{id}/ref/{reference}/trigger/pipeline",
            post(trigger_on_ref),
        )
}

#[derive(sqlx::FromRow)]
struct Stored {
    id: i64,
    project_id: Uuid,
    owner: String,
    owner_id: i64,
    description: Option<String>,
    encrypted_token: Vec<u8>,
    short_token: String,
    expires_at: Option<DateTime<Utc>>,
    last_used: Option<DateTime<Utc>>,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
}

impl Stored {
    fn value(&self, app: &App, actor: &str) -> WebResult<Value> {
        let token = if actor == self.owner {
            app.ci_key
                .open(
                    self.project_id,
                    "",
                    Scope::Trigger(self.id),
                    &self.encrypted_token,
                )
                .map_err(internal)?
        } else {
            self.short_token.clone()
        };
        let date = |value: DateTime<Utc>| value.to_rfc3339_opts(SecondsFormat::Millis, true);
        Ok(json!({
            "id":self.id,"token":token,"description":self.description,
            "created_at":date(self.created_at),"updated_at":date(self.updated_at),
            "last_used":self.last_used.map(date),"expires_at":self.expires_at.map(date),
            "owner":profiles::basic(app, self.owner_id, &self.owner)
        }))
    }
}

async fn load<'a>(
    db: impl Executor<'a, Database = Postgres>,
    project: Uuid,
    number: i64,
) -> WebResult<Stored> {
    sqlx::query_as(&format!("{STORE} WHERE t.project_id=$1 AND t.id=$2"))
        .bind(project)
        .bind(number)
        .fetch_optional(db)
        .await
        .map_err(internal)?
        .ok_or(WebError(StatusCode::NOT_FOUND, "404 Trigger Not Found"))
}

async fn read_context(
    app: &App,
    headers: &HeaderMap,
    id: &str,
) -> WebResult<(String, super::Project)> {
    let actor = identify_v4(&app.db, headers).await?;
    let project = super::find(app, &actor, id).await?;
    if Permission::from_role(&project.role)? < Permission::Maintain {
        return Err(issues::forbidden());
    }
    Ok((actor, project))
}

async fn write_context(
    app: &App,
    headers: &HeaderMap,
    id: &str,
) -> WebResult<(
    File,
    Transaction<'static, Postgres>,
    crate::repository::Repo,
)> {
    let (_, repo, token) = write::writable(app, headers, id).await?;
    let (guard, tx, permission) = pipeline_create::management_lease(app, &repo, &token).await?;
    if permission < Permission::Maintain {
        return Err(issues::forbidden());
    }
    Ok((guard, tx, repo))
}

async fn list(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Query(paging): Query<Pagination>,
) -> WebResult<Response> {
    let (actor, project) = read_context(&app, &headers, &id).await?;
    let page = paging.validate()?;
    let count: i64 =
        sqlx::query_scalar("SELECT count(*) FROM ci_pipeline_triggers WHERE project_id=$1")
            .bind(project.id)
            .fetch_one(&app.db)
            .await
            .map_err(internal)?;
    let rows: Vec<Stored> = sqlx::query_as(&format!(
        "{STORE} WHERE t.project_id=$1 ORDER BY t.id LIMIT $2 OFFSET $3"
    ))
    .bind(project.id)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&app.db)
    .await
    .map_err(internal)?;
    let values = rows
        .iter()
        .map(|row| row.value(&app, &actor))
        .collect::<WebResult<Vec<_>>>()?;
    Ok((
        NO_STORE,
        page.response(&app.origin, &uri, values, count as u64)?,
    )
        .into_response())
}

async fn detail(
    State(app): State<App>,
    Path((id, number)): Path<(String, i64)>,
    headers: HeaderMap,
) -> WebResult<impl IntoResponse> {
    let (actor, project) = read_context(&app, &headers, &id).await?;
    let row = load(&app.db, project.id, number).await?;
    Ok((NO_STORE, Json(row.value(&app, &actor)?)))
}

#[derive(Deserialize)]
struct NewTrigger {
    description: String,
    expires_at: Option<DateTime<Utc>>,
}

#[derive(Deserialize)]
struct ChangeTrigger {
    description: Option<String>,
}

fn validate_description(description: &str) -> WebResult<()> {
    if description.chars().count() > 2048 || description.contains('\0') {
        return Err(bad_request("Invalid trigger description"));
    }
    Ok(())
}

async fn create(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    input::Input(new): input::Input<NewTrigger>,
) -> WebResult<impl IntoResponse> {
    validate_description(&new.description)?;
    if new
        .expires_at
        .is_some_and(|expires| expires.date_naive() >= Utc::now().date_naive() + Days::new(365))
    {
        return Err(bad_request(
            "Trigger expiration exceeds the maximum lifetime",
        ));
    }
    let (_guard, mut tx, repo) = write_context(&app, &headers, &id).await?;
    let number: i64 =
        sqlx::query_scalar("SELECT nextval(pg_get_serial_sequence('ci_pipeline_triggers','id'))")
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
    let secret = format!(
        "{PREFIX}{}",
        URL_SAFE_NO_PAD.encode(rand::random::<[u8; 24]>())
    );
    let digest = Sha256::digest(secret.as_bytes());
    let sealed = app
        .ci_key
        .seal(repo.id, "", Scope::Trigger(number), &secret)
        .map_err(internal)?;
    sqlx::query(
        "INSERT INTO ci_pipeline_triggers
        (id,project_id,owner,description,token_digest,encrypted_token,short_token,expires_at)
        VALUES($1,$2,$3,$4,$5,$6,$7,$8)",
    )
    .bind(number)
    .bind(repo.id)
    .bind(&repo.actor)
    .bind(&new.description)
    .bind(digest.as_slice())
    .bind(sealed)
    .bind(&secret[PREFIX.len()..PREFIX.len() + 4])
    .bind(new.expires_at)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    let result = load(&mut *tx, repo.id, number)
        .await?
        .value(&app, &repo.actor)?;
    tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, NO_STORE, Json(result)))
}

async fn update(
    State(app): State<App>,
    Path((id, number)): Path<(String, i64)>,
    headers: HeaderMap,
    input::Input(change): input::Input<ChangeTrigger>,
) -> WebResult<impl IntoResponse> {
    let (_guard, mut tx, repo) = write_context(&app, &headers, &id).await?;
    let row = load(&mut *tx, repo.id, number).await?;
    if row.owner != repo.actor {
        return Err(issues::forbidden());
    }
    if let Some(description) = change.description {
        validate_description(&description)?;
        sqlx::query("UPDATE ci_pipeline_triggers SET description=$3,updated_at=now() WHERE project_id=$1 AND id=$2")
            .bind(repo.id).bind(number).bind(description).execute(&mut *tx).await.map_err(internal)?;
    }
    let result = load(&mut *tx, repo.id, number)
        .await?
        .value(&app, &repo.actor)?;
    tx.commit().await.map_err(internal)?;
    Ok((NO_STORE, Json(result)))
}

async fn remove(
    State(app): State<App>,
    Path((id, number)): Path<(String, i64)>,
    headers: HeaderMap,
) -> WebResult<StatusCode> {
    let (_guard, mut tx, repo) = write_context(&app, &headers, &id).await?;
    let updated = sqlx::query_scalar(
        "SELECT updated_at FROM ci_pipeline_triggers WHERE project_id=$1 AND id=$2 FOR UPDATE",
    )
    .bind(repo.id)
    .bind(number)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or(WebError(StatusCode::NOT_FOUND, "404 Trigger Not Found"))?;
    super::require_unmodified_since(&headers, updated)?;
    sqlx::query("DELETE FROM ci_pipeline_triggers WHERE project_id=$1 AND id=$2")
        .bind(repo.id)
        .bind(number)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

#[derive(Default, Deserialize)]
struct TriggerInput {
    token: Option<String>,
    #[serde(rename = "ref")]
    reference: Option<String>,
    variables: Option<BTreeMap<String, String>>,
    inputs: Option<yaml_serde::Mapping>,
}

fn parse_form(bytes: &[u8]) -> WebResult<TriggerInput> {
    serde_qs::Config::new()
        .use_form_encoding(true)
        .max_depth(5)
        .deserialize_bytes(bytes)
        .map_err(|_| bad_request("Invalid pipeline trigger parameters"))
}

async fn available(db: &mut PgConnection, project: Uuid, token: &[u8]) -> WebResult<i64> {
    sqlx::query_scalar(
        "SELECT id FROM ci_pipeline_triggers WHERE project_id=$1 AND token_digest=$2
        AND (expires_at IS NULL OR expires_at>clock_timestamp()) FOR UPDATE",
    )
    .bind(project)
    .bind(token)
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)
}

enum TriggerCredential {
    Project(Uuid),
    Job { id: i64, project: Uuid },
}

#[derive(sqlx::FromRow)]
struct TriggerJob {
    id: i64,
    project_id: Uuid,
    actor: String,
    executing: bool,
    unexpired: bool,
    project_available: bool,
}

async fn available_job<'c>(
    db: impl Executor<'c, Database = Postgres>,
    digest: &[u8],
    lock: bool,
) -> WebResult<TriggerJob> {
    let lock = if lock { "FOR SHARE OF j" } else { "" };
    let job: TriggerJob = sqlx::query_as(&format!(
        "SELECT j.id,c.project_id,coalesce(j.retry_actor,c.actor) AS actor,
            j.status='running' AS executing,
            coalesce(j.deadline_at>clock_timestamp(),false) AS unexpired,
            p.ready AND p.deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(p.namespace_id) AS project_available
         FROM ci_jobs j JOIN ci_pipelines c ON c.id=j.pipeline_id
         JOIN forge_projects p ON p.id=c.project_id WHERE j.job_token_digest=$1 {lock}"
    ))
    .bind(digest)
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    if !job.executing {
        return Err(WebError(StatusCode::UNAUTHORIZED, "Job is not running"));
    }
    if !job.unexpired {
        return Err(WebError(StatusCode::UNAUTHORIZED, "Job token has expired"));
    }
    if !job.project_available {
        return Err(missing());
    }
    Ok(job)
}

async fn trigger(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    request: Request,
) -> WebResult<Response> {
    start_pipeline(app, id, None, headers, request).await
}

async fn trigger_on_ref(
    State(app): State<App>,
    Path((id, reference)): Path<(String, String)>,
    headers: HeaderMap,
    request: Request,
) -> WebResult<Response> {
    start_pipeline(app, id, Some(reference), headers, request).await
}

async fn multipart_input(app: &App, request: Request) -> WebResult<TriggerInput> {
    let invalid = || bad_request("Invalid multipart trigger form");
    let mut form = Multipart::from_request(request, app)
        .await
        .map_err(|_| invalid())?;
    let mut fields = Vec::new();
    while let Some(field) = form.next_field().await.map_err(|_| invalid())? {
        if fields.len() >= 512 || field.file_name().is_some() {
            return Err(invalid());
        }
        let name = field.name().ok_or_else(invalid)?.to_owned();
        fields.push((name, field.text().await.map_err(|_| invalid())?));
    }
    let encoded = url::form_urlencoded::Serializer::new(String::new())
        .extend_pairs(fields)
        .finish();
    parse_form(encoded.as_bytes())
}

async fn start_pipeline(
    app: App,
    id: String,
    path_ref: Option<String>,
    headers: HeaderMap,
    request: Request,
) -> WebResult<Response> {
    if headers
        .get("x-gitlab-event")
        .and_then(|header| header.to_str().ok())
        .is_some_and(|event| event == "Pipeline Hook")
    {
        return Err(issues::forbidden());
    }
    let query = parse_form(request.uri().query().unwrap_or_default().as_bytes())?;
    let multipart = headers
        .get(header::CONTENT_TYPE)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.split(';').next())
        .is_some_and(|value| value.trim().eq_ignore_ascii_case("multipart/form-data"));
    let body = if multipart {
        multipart_input(&app, request).await?
    } else if input::is_form(&request) {
        let RawForm(raw) = RawForm::from_request(request, &app)
            .await
            .map_err(|_| bad_request("Invalid trigger form"))?;
        parse_form(&raw)?
    } else if headers.contains_key(header::CONTENT_TYPE)
        && !headers
            .get(header::CONTENT_LENGTH)
            .is_some_and(|value| value == "0")
    {
        Json::<TriggerInput>::from_request(request, &app)
            .await
            .map_err(|_| bad_request("Invalid pipeline trigger parameters"))?
            .0
    } else {
        TriggerInput::default()
    };
    let token = body
        .token
        .or(query.token)
        .ok_or_else(|| bad_request("Missing trigger token"))?;
    let reference = path_ref
        .or(body.reference)
        .or(query.reference)
        .filter(|value| !value.is_empty())
        .ok_or_else(|| bad_request("Missing ref"))?;
    if token.is_empty() || token.len() > 512 {
        return Err(missing());
    }
    let digest = Sha256::digest(token.as_bytes());
    let (owner, credential) = if token.starts_with(PREFIX) {
        let (project, owner) = sqlx::query_as(
            "SELECT project_id,owner FROM ci_pipeline_triggers
            WHERE token_digest=$1 AND (expires_at IS NULL OR expires_at>clock_timestamp())",
        )
        .bind(digest.as_slice())
        .fetch_optional(&app.db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
        (owner, TriggerCredential::Project(project))
    } else {
        let job = available_job(&app.db, digest.as_slice(), false).await?;
        (
            job.actor,
            TriggerCredential::Job {
                id: job.id,
                project: job.project_id,
            },
        )
    };
    let (_, repo) = super::repository_for(&app, owner, &id).await?;
    let source_project = match credential {
        TriggerCredential::Project(project) if repo.id != project => return Err(missing()),
        TriggerCredential::Job { project, .. } if repo.id != project => Some(project),
        _ => None,
    };
    let _guard = pipeline_create::lock_policy(&repo).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    if source_project.is_some() {
        groups::lock_shared(&mut tx).await?;
    }
    // Take the project lock before its allowlist rows, the same order used by allowlist edits.
    let builds_enabled: bool = sqlx::query_scalar(
        "SELECT builds_access_level IS DISTINCT FROM 'disabled'
         FROM forge_projects WHERE id=$1 AND ready FOR SHARE",
    )
    .bind(repo.id)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    if let Some(source_project) = source_project {
        ci_job_token_scope::require_link(&mut tx, repo.id, source_project).await?;
    }
    if repo.permission < Permission::Write || !builds_enabled {
        return Err(bad_request(
            "Insufficient permissions to create a new pipeline",
        ));
    }
    let project = repo.id;
    let role =
        crate::push_access::lock_level(&mut tx, project, &repo.actor, repo.permission).await?;
    let (source, trigger_id, job_id) = match credential {
        TriggerCredential::Project(_) => (
            PipelineSource::Trigger,
            Some(available(&mut tx, project, digest.as_slice()).await?),
            None,
        ),
        TriggerCredential::Job { id, project } => {
            let source_role = crate::push_access::lock_membership(
                &mut tx,
                project,
                &repo.actor,
                Permission::Manage,
            )
            .await
            .map_err(|error| match error.0 {
                StatusCode::FORBIDDEN => missing(),
                _ => error,
            })?;
            if source_role < Permission::Read {
                return Err(missing());
            }
            let job = available_job(&mut *tx, digest.as_slice(), true).await?;
            if job.id != id || job.project_id != project || job.actor != repo.actor {
                return Err(missing());
            }
            (PipelineSource::Pipeline, None, Some(id))
        }
    };
    let (name, sha, tag) = pipeline_create::resolve_ref(&repo, &reference).await?;
    if !pipeline_create::ref_allowed(&repo, name, tag, role).await? {
        return Err(bad_request(
            "Insufficient permissions to run a pipeline on this ref",
        ));
    }
    let variables = body.variables.or(query.variables).unwrap_or_default();
    let inputs = body.inputs.or(query.inputs);
    let mut rows: Vec<_> = variables
        .iter()
        .filter(|(key, _)| key.as_str() != "TRIGGER_PAYLOAD")
        .map(|(key, value)| {
            pipeline_variables::Input::downstream(key.clone(), Some(value.clone()), false)
        })
        .collect();
    pipeline_variables::validate(&mut tx, project, role, &mut rows).await?;
    rows.push(pipeline_variables::Input::trigger_payload(
        json!({
            "id":id, "ref":reference, "variables":variables, "inputs":inputs,
        })
        .to_string(),
    ));
    let overrides = pipeline_variables::for_rules(&rows);
    let pipeline = match ci::from_trigger(
        &app,
        &mut tx,
        &repo,
        ci::Trigger {
            name,
            sha: &sha,
            tag,
            source,
            overrides: &overrides,
            inputs: inputs.as_ref(),
        },
    )
    .await
    .map_err(internal)?
    {
        ci::TriggerResult::Started(id) => id,
        ci::TriggerResult::Rejected(reason) => return Err(bad_request(reason)),
        ci::TriggerResult::Invalid(reason) => {
            return Ok((
                StatusCode::BAD_REQUEST,
                NO_STORE,
                Json(json!({"message":{"base":[reason]}})),
            )
                .into_response());
        }
    };
    pipeline_variables::save(&app.ci_key, &mut tx, project, pipeline, rows).await?;
    if let Some(trigger_id) = trigger_id {
        sqlx::query(
            "UPDATE ci_pipelines SET trigger_id=$1
             WHERE project_id=$2 AND id=$3 AND trigger_id IS NULL RETURNING id",
        )
        .bind(trigger_id)
        .bind(project)
        .bind(pipeline)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    }
    if let Some(job_id) = job_id {
        available_job(&mut *tx, digest.as_slice(), false).await?;
        sqlx::query(
            "INSERT INTO ci_job_triggered_pipelines(pipeline_id,source_job_id) VALUES($1,$2)",
        )
        .bind(pipeline)
        .bind(job_id)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    }
    tx.commit().await.map_err(internal)?;
    Ok((
        StatusCode::CREATED,
        NO_STORE,
        pipelines::by_id(&app, project, pipeline).await?,
    )
        .into_response())
}
