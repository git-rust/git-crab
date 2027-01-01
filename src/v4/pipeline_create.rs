use super::{Project, bad_request, input, pipeline_variables, pipelines, refs::write};
use crate::{
    App,
    access::{Permission, WebError, WebResult, internal},
    ci::{OverrideRole, PipelineSource},
    protection::{branches, tags},
    repository::Repo,
};
use axum::{
    Json,
    extract::{FromRequest, Path, Query, RawForm, Request, State},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Response},
};
use serde::{Deserialize, Serialize};
use serde_json::json;
use std::fs::File;

#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Trigger {
    #[serde(rename = "ref")]
    pub(super) reference: Option<String>,
    #[serde(default, deserialize_with = "variables")]
    pub(super) variables: Option<Vec<pipeline_variables::Input>>,
    pub(super) inputs: Option<yaml_serde::Mapping>,
}

pub(super) enum Submission {
    Created(i64),
    Invalid(String),
    Queued(uuid::Uuid),
}

pub(super) struct ExpectedBinding<'a> {
    pub username: &'a str,
    pub user_id: i64,
    pub project_id: i64,
    pub project_path: &'a str,
    pub ref_sha: &'a str,
}

fn variables<'de, D: serde::Deserializer<'de>>(
    input: D,
) -> Result<Option<Vec<pipeline_variables::Input>>, D::Error> {
    #[derive(Deserialize)]
    #[serde(untagged)]
    enum Entries {
        List(Vec<pipeline_variables::Input>),
        Empty(String),
    }
    match Option::<Entries>::deserialize(input)? {
        Some(Entries::List(rows)) => Ok(Some(rows)),
        None => Ok(None),
        Some(Entries::Empty(s)) if s.is_empty() => Ok(Some(Vec::new())),
        Some(Entries::Empty(_)) => Err(serde::de::Error::custom("expected an array of variables")),
    }
}

pub(super) async fn ref_tip(repo: &Repo, full: &str) -> WebResult<Option<String>> {
    match repo.commit(Some(full)).await {
        Err(WebError(StatusCode::NOT_FOUND, _)) => Ok(None),
        result => result,
    }
}

pub(crate) async fn resolve_ref<'a>(
    repo: &Repo,
    reference: &'a str,
) -> WebResult<(&'a str, String, bool)> {
    let (prefix, name) = if let Some(name) = reference.strip_prefix("refs/tags/") {
        (Some("tag"), name)
    } else if let Some(name) = reference.strip_prefix("refs/heads/") {
        (Some("branch"), name)
    } else {
        (None, reference)
    };
    let branch = write::new_name(repo, "refs/heads/", name).await?;
    let tag = format!("refs/tags/{name}");
    let branch_sha = if prefix == Some("tag") {
        None
    } else {
        ref_tip(repo, &branch).await?
    };
    let tag_sha = if prefix == Some("branch") {
        None
    } else {
        ref_tip(repo, &tag).await?
    };
    match (branch_sha, tag_sha) {
        (Some(sha), None) => Ok((name, sha, false)),
        (None, Some(sha)) => Ok((name, sha, true)),
        (Some(_), Some(_)) => Err(bad_request("Ref is ambiguous")),
        _ => Err(bad_request("Reference not found")),
    }
}

pub(super) async fn create(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    request: Request,
) -> WebResult<impl IntoResponse> {
    create_with_source(app, id, headers, request, PipelineSource::Api).await
}

pub(crate) async fn create_web(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    request: Request,
) -> WebResult<impl IntoResponse> {
    create_with_source(app, id, headers, request, PipelineSource::Web).await
}

async fn create_with_source(
    app: App,
    id: String,
    headers: HeaderMap,
    request: Request,
    source: PipelineSource,
) -> WebResult<Response> {
    let (project, repo, token) = write::writable(&app, &headers, &id).await?;
    let parse_form = |bytes: &[u8]| {
        serde_qs::Config::new()
            .use_form_encoding(true)
            .max_depth(5)
            .deserialize_str::<Trigger>(&input::indexed_form(bytes, Some("variables")))
            .map_err(|_| bad_request("Invalid pipeline form parameters"))
    };
    let query = parse_form(request.uri().query().unwrap_or("").as_bytes())?;
    let body = if headers.contains_key(header::CONTENT_TYPE)
        && !headers
            .get(header::CONTENT_LENGTH)
            .is_some_and(|s| s == "0")
    {
        if input::is_form(&request) {
            let raw = RawForm::from_request(request, &app)
                .await
                .map_err(|_| bad_request("Invalid pipeline form"))?;
            parse_form(&raw.0)?
        } else {
            axum::Json::<Trigger>::from_request(request, &app)
                .await
                .map_err(|_| bad_request("Invalid pipeline request parameters"))?
                .0
        }
    } else {
        Trigger::default()
    };
    let trigger = Trigger {
        reference: body.reference.or(query.reference),
        variables: body.variables.or(query.variables),
        inputs: body.inputs.or(query.inputs),
    };
    match submit(&app, &project, &repo, &token, trigger, source, None).await? {
        Submission::Created(id) => Ok((
            StatusCode::CREATED,
            pipelines::by_id(&app, project.id, id).await?,
        )
            .into_response()),
        Submission::Invalid(reason) => Ok((
            StatusCode::BAD_REQUEST,
            [(header::CACHE_CONTROL, "no-store")],
            Json(json!({ "message": { "base": [reason] } })),
        )
            .into_response()),
        Submission::Queued(_) => Ok(StatusCode::ACCEPTED.into_response()),
    }
}

pub(super) async fn submit(
    app: &App,
    project: &Project,
    repo: &Repo,
    token: &[u8; 32],
    trigger: Trigger,
    source: PipelineSource,
    expected: Option<ExpectedBinding<'_>>,
) -> WebResult<Submission> {
    let mut variables = trigger.variables.unwrap_or_default();
    let reference = trigger
        .reference
        .ok_or_else(|| bad_request("Missing ref"))?;
    let (_policy, mut tx, permission) = management_lease(app, repo, token).await?;
    if let Some(expected) = &expected {
        // The credential, account and project access are held by the same transaction.
        let matches = repo.actor == expected.username
            && sqlx::query_scalar::<_, bool>(
                "SELECT EXISTS(SELECT 1 FROM accounts a, forge_projects p
                 WHERE a.username=$1 AND a.api_id=$2 AND p.id=$3 AND p.api_id=$4
                   AND p.owner || '/' || p.name=$5)",
            )
            .bind(&repo.actor)
            .bind(expected.user_id)
            .bind(project.id)
            .bind(expected.project_id)
            .bind(expected.project_path)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
        if !matches {
            return Err(super::issues::forbidden());
        }
    }
    let (name, sha, is_tag) = resolve_ref(repo, &reference).await?;
    if expected.is_some_and(|binding| is_tag || binding.ref_sha != sha) {
        return Err(super::issues::forbidden());
    }
    let granted = ref_allowed(repo, name, is_tag, permission).await?;
    if !granted {
        return Err(bad_request(
            "Insufficient permissions to run a pipeline on this ref",
        ));
    }
    pipeline_variables::validate(&mut tx, project.id, permission, &mut variables).await?;
    if source == PipelineSource::Web {
        creation_policy(&mut *tx, project.id, permission).await?;
    }
    let overrides = pipeline_variables::for_rules(&variables);
    let pipeline = match crate::ci::from_trigger(
        app,
        &mut tx,
        repo,
        crate::ci::Trigger {
            name,
            sha: &sha,
            tag: is_tag,
            source,
            overrides: &overrides,
            inputs: trigger.inputs.as_ref(),
        },
    )
    .await
    .map_err(internal)?
    {
        crate::ci::TriggerResult::Started(id) => id,
        crate::ci::TriggerResult::Rejected(reason) => return Err(bad_request(reason)),
        crate::ci::TriggerResult::Invalid(reason) => return Ok(Submission::Invalid(reason)),
    };
    pipeline_variables::save(&app.ci_key, &mut tx, project.id, pipeline, variables).await?;
    tx.commit().await.map_err(internal)?;
    Ok(Submission::Created(pipeline))
}

#[derive(Serialize)]
pub(crate) struct WebOptions {
    can_set_variables: bool,
}

pub(crate) async fn web_options(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
) -> WebResult<impl IntoResponse> {
    let ctx = super::issues::Context::load(&app, &headers, &id).await?;
    let role = creation_policy(&app.db, ctx.project.id, ctx.permission).await?;
    Ok((
        [(header::CACHE_CONTROL, "no-store")],
        Json(WebOptions {
            can_set_variables: role.allows(ctx.permission),
        }),
    ))
}

#[derive(Deserialize)]
pub(crate) struct PrefillQuery {
    #[serde(rename = "ref")]
    reference: String,
}

pub(crate) async fn web_prefill(
    State(app): State<App>,
    Path(id): Path<String>,
    Query(query): Query<PrefillQuery>,
    headers: HeaderMap,
) -> WebResult<impl IntoResponse> {
    let (project, repo, _) = write::writable(&app, &headers, &id).await?;
    let role = creation_policy(&app.db, project.id, repo.permission).await?;
    if !role.allows(repo.permission) {
        return Err(super::issues::forbidden());
    }
    let (_, sha, _) = resolve_ref(&repo, &query.reference).await?;
    let variables = crate::ci::prefill(&app, &repo, &sha)
        .await
        .map_err(internal)?;
    Ok(([(header::CACHE_CONTROL, "no-store")], Json(variables)))
}

pub(super) async fn creation_policy<'a>(
    db: impl sqlx::Executor<'a, Database = sqlx::Postgres>,
    project: uuid::Uuid,
    permission: Permission,
) -> WebResult<OverrideRole> {
    if permission < Permission::Write {
        return Err(super::issues::forbidden());
    }
    sqlx::query_scalar(
        "SELECT pipeline_variable_role FROM forge_projects WHERE id=$1 AND NOT archived AND deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(namespace_id) FOR SHARE",
    )
    .bind(project)
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .ok_or_else(super::issues::forbidden)
}
pub(super) async fn management_lease(
    app: &App,
    repo: &Repo,
    token: &[u8; 32],
) -> WebResult<(
    File,
    sqlx::Transaction<'static, sqlx::Postgres>,
    crate::access::Permission,
)> {
    let policy = lock_policy(repo).await?;
    let (mut tx, permission) =
        crate::push_access::lease(&app.db, repo.id, &repo.actor, repo.permission).await?;
    crate::access::lock_token(&mut tx, &repo.actor, token).await?;
    Ok((policy, tx, permission))
}

pub(crate) async fn lock_policy(repo: &Repo) -> WebResult<File> {
    // Policy changes take the exclusive directory lock. Use the same order as receive-pack.
    let path = repo.path.clone();
    tokio::task::spawn_blocking(move || {
        let lock = File::open(&path)?;
        lock.lock_shared()?;
        Ok::<_, std::io::Error>(lock)
    })
    .await
    .map_err(internal)?
    .map_err(internal)
}

pub(crate) async fn ref_allowed(
    repo: &Repo,
    name: &str,
    is_tag: bool,
    permission: crate::access::Permission,
) -> WebResult<bool> {
    let path = repo.path.clone();
    let check_name = name.to_owned();
    tokio::task::spawn_blocking(move || -> anyhow::Result<bool> {
        if is_tag {
            Ok(tags::Policy::load(&path)?.can_create(check_name.as_bytes(), permission.level()))
        } else {
            let policy = branches::Policy::load(&path)?;
            Ok(policy.can_push(check_name.as_bytes(), permission.level())
                || policy.can_merge(check_name.as_bytes(), permission))
        }
    })
    .await
    .map_err(internal)?
    .map_err(internal)
}
