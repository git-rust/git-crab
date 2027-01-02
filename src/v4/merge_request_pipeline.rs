pub(super) mod queue;
pub(crate) use queue::{enqueue_automatic, worker};

use super::{
    Project, bad_request, ci_visibility, merge_request_access, merge_requests, pipeline_create,
    pipeline_variables, pipelines, repository_for,
};
use crate::{
    App,
    access::{Permission, WebResult, authenticated_v4, internal, missing},
    ci::{self, MergeRequestPipeline, PipelineSource, TriggerResult},
    repository::Repo,
};
use axum::{
    Json,
    extract::{FromRequest, Path, Query, Request, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
};
use serde::Deserialize;
use serde_json::json;
use sqlx::PgConnection;
use std::collections::BTreeMap;
use uuid::Uuid;

const INSUFFICIENT_PERMISSION: &str = "Insufficient permissions to create a new pipeline";

#[derive(Deserialize)]
pub(super) struct CreateQuery {
    #[serde(rename = "async", default, deserialize_with = "super::boolean")]
    asynchronous: bool,
}

pub(super) enum Mode {
    Rest { asynchronous: bool },
    Graphql { asynchronous: bool },
}

impl Mode {
    fn asynchronous(&self) -> bool {
        match self {
            Self::Rest { asynchronous } | Self::Graphql { asynchronous } => *asynchronous,
        }
    }
}

pub(super) async fn create(
    State(app): State<App>,
    Path((id, iid)): Path<(String, i64)>,
    Query(options): Query<CreateQuery>,
    headers: HeaderMap,
    request: Request,
) -> WebResult<Response> {
    let body = if headers.contains_key(axum::http::header::CONTENT_TYPE)
        && !headers
            .get(axum::http::header::CONTENT_LENGTH)
            .is_some_and(|value| value == "0")
    {
        let body = super::input::Input::<CreateQuery>::from_request(request, &app)
            .await
            .map_err(|_| bad_request("Invalid merge request pipeline parameters"))?;
        Some(body.0)
    } else {
        None
    };
    let mode = Mode::Rest {
        asynchronous: body.map_or(options.asynchronous, |body| body.asynchronous),
    };
    let (project, result) = submit(
        &app,
        &headers,
        &id,
        iid,
        pipeline_create::Trigger::default(),
        mode,
    )
    .await?;
    Ok(match result {
        pipeline_create::Submission::Created(number) => (
            StatusCode::OK,
            pipelines::by_id(&app, project.id, number).await?,
        )
            .into_response(),
        pipeline_create::Submission::Invalid(message) => invalid(message),
        pipeline_create::Submission::Queued(_) => (StatusCode::ACCEPTED, Json(202)).into_response(),
    })
}

fn invalid(message: String) -> Response {
    (
        StatusCode::BAD_REQUEST,
        Json(json!({"message": {"base": [message]}})),
    )
        .into_response()
}

pub(super) async fn submit(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    iid: i64,
    trigger: pipeline_create::Trigger,
    mode: Mode,
) -> WebResult<(Project, pipeline_create::Submission)> {
    let (actor, digest) = authenticated_v4(&app.db, headers).await?;
    let (target, target_repo) = repository_for(app, actor.clone(), id).await?;
    let row = merge_requests::find_row(app, target.id, iid).await?;
    let source = row.source_api_id.filter(|source| *source != target.api_id);
    let target_id = target.id;
    let target_authorized = {
        let mut db = app.db.acquire().await.map_err(internal)?;
        if !merge_request_access::existing_access(&mut db, target_id, &actor).await? {
            return Err(missing());
        }
        can_create_in_target(
            &mut db,
            &target_repo,
            target_repo.permission,
            &row.source_branch,
            source.is_some(),
        )
        .await?
    };
    let (project, repo) = if target_authorized {
        (target, target_repo)
    } else if let Some(source) = source.filter(|_| matches!(mode, Mode::Rest { .. })) {
        match repository_for(app, actor, &source.to_string()).await {
            Ok((project, repo)) if repo.permission >= Permission::Write => (project, repo),
            Ok(_)
            | Err(crate::access::WebError(StatusCode::NOT_FOUND | StatusCode::FORBIDDEN, _)) => {
                return Ok((
                    target,
                    pipeline_create::Submission::Invalid(INSUFFICIENT_PERMISSION.into()),
                ));
            }
            Err(error) => return Err(error),
        }
    } else {
        return Ok((
            target,
            pipeline_create::Submission::Invalid(INSUFFICIENT_PERMISSION.into()),
        ));
    };
    let parent_fork_run = source.is_some() && repo.id == target_id;
    let reference = if parent_fork_run {
        crate::reviews::review_tip(&app.db, &repo, row.id, &row.source_branch, true).await?
    } else {
        format!("refs/heads/{}", row.source_branch)
    };
    let (_policy, mut tx, role) = pipeline_create::management_lease(app, &repo, &digest).await?;
    if !target_readable(&mut tx, target_id, &repo.actor).await? {
        return Err(missing());
    }
    let allowed = if parent_fork_run {
        can_create_in_target(&mut tx, &repo, role, &row.source_branch, true).await?
    } else {
        may_create(&mut tx, &repo, role, Some(&row.source_branch)).await?
    };
    if !allowed {
        return Ok((
            project,
            pipeline_create::Submission::Invalid(INSUFFICIENT_PERMISSION.into()),
        ));
    }
    let head = if parent_fork_run {
        crate::reviews::object(&repo, &reference).await?
    } else {
        pipeline_create::ref_tip(&repo, &reference).await?
    };
    let Some(head) = head else {
        return Err(crate::access::WebError(
            StatusCode::METHOD_NOT_ALLOWED,
            "Cannot create a pipeline for this merge request: no commits to build.",
        ));
    };
    let Some(merge_request) = load(app, &mut tx, &repo, target_id, row.id, &head, false).await?
    else {
        return Err(crate::access::WebError(
            StatusCode::METHOD_NOT_ALLOWED,
            "Cannot create a pipeline for this merge request: no commits to build.",
        ));
    };
    let mut variables = trigger.variables.unwrap_or_default();
    pipeline_variables::validate(&mut tx, project.id, role, &mut variables).await?;
    let revision = Revision {
        merge_request: &merge_request,
        branch: &row.source_branch,
        head: &head,
    };
    if mode.asynchronous() {
        let id = queue::enqueue(
            app,
            &mut tx,
            &repo,
            target_id,
            revision,
            matches!(mode, Mode::Rest { .. }),
            queue::Payload {
                variables,
                inputs: trigger.inputs,
            },
        )
        .await?;
        tx.commit().await.map_err(internal)?;
        return Ok((project, pipeline_create::Submission::Queued(id)));
    }
    let overrides = pipeline_variables::for_rules(&variables);
    let result = launch(
        app,
        &mut tx,
        &repo,
        revision,
        &overrides,
        trigger.inputs.as_ref(),
    )
    .await?;
    let result = match result {
        TriggerResult::Started(id) => {
            pipeline_variables::save(&app.ci_key, &mut tx, project.id, id, variables).await?;
            tx.commit().await.map_err(internal)?;
            pipeline_create::Submission::Created(id)
        }
        TriggerResult::Rejected(message) => pipeline_create::Submission::Invalid(message.into()),
        TriggerResult::Invalid(message) => pipeline_create::Submission::Invalid(message),
    };
    Ok((project, result))
}

pub(super) async fn may_create(
    db: &mut PgConnection,
    repo: &Repo,
    role: Permission,
    branch: Option<&str>,
) -> WebResult<bool> {
    if role < Permission::Write {
        return Ok(false);
    }
    let level: Option<ci_visibility::Level> =
        sqlx::query_scalar("SELECT builds_access_level FROM forge_projects WHERE id=$1")
            .bind(repo.id)
            .fetch_one(db)
            .await
            .map_err(internal)?;
    if level == Some(ci_visibility::Level::Disabled) {
        return Ok(false);
    }
    match branch {
        Some(branch) => pipeline_create::ref_allowed(repo, branch, false, role).await,
        None => Ok(true),
    }
}

pub(super) async fn can_create_in_target(
    db: &mut PgConnection,
    repo: &Repo,
    role: Permission,
    branch: &str,
    fork: bool,
) -> WebResult<bool> {
    if !may_create(db, repo, role, (!fork).then_some(branch)).await? {
        return Ok(false);
    }
    if fork {
        return sqlx::query_scalar(
            "SELECT ci_allow_fork_pipelines_to_run_in_parent_project
            FROM forge_projects WHERE id=$1 FOR SHARE",
        )
        .bind(repo.id)
        .fetch_one(db)
        .await
        .map_err(internal);
    }
    Ok(true)
}

async fn target_readable(db: &mut PgConnection, target: Uuid, actor: &str) -> WebResult<bool> {
    let access: bool =
        sqlx::query_scalar("SELECT EXISTS(SELECT FROM forge_readable_projects($2) WHERE id=$1)")
            .bind(target)
            .bind(actor)
            .fetch_one(&mut *db)
            .await
            .map_err(internal)?;
    Ok(access && merge_request_access::existing_access(db, target, actor).await?)
}

pub(crate) async fn on_open(
    app: &App,
    db: &mut PgConnection,
    repo: &Repo,
    review: Uuid,
    branch: &str,
    head: &str,
) -> WebResult<()> {
    on_source_revision(app, db, repo, repo.id, review, branch, head).await
}

async fn on_source_revision(
    app: &App,
    db: &mut PgConnection,
    repo: &Repo,
    target: Uuid,
    review: Uuid,
    branch: &str,
    head: &str,
) -> WebResult<()> {
    if !may_create(db, repo, repo.permission, Some(branch)).await? {
        return Ok(());
    }
    if let Some(merge_request) = load(app, db, repo, target, review, head, true).await? {
        let result = launch(
            app,
            db,
            repo,
            Revision {
                merge_request: &merge_request,
                branch,
                head,
            },
            &BTreeMap::new(),
            None,
        )
        .await?;
        // The pipeline ran synchronously. Store the finished attempt in the
        // same transaction so the creation worker never launches it again.
        let (pipeline, error) = match result {
            TriggerResult::Started(id) => (Some(id), None),
            TriggerResult::Rejected(message) => (None, Some(message.to_owned())),
            TriggerResult::Invalid(message) => (None, Some(message)),
        };
        sqlx::query(
            "INSERT INTO ci_merge_request_pipeline_requests
             (id,project_id,target_project_id,merge_request_id,actor,branch,sha,
              visible_in_merge_request,user_initiated,finished_at,pipeline_id,error)
             VALUES ($1,$2,$3,$4,$5,$6,$7,true,false,clock_timestamp(),$8,$9)",
        )
        .bind(Uuid::new_v4())
        .bind(repo.id)
        .bind(target)
        .bind(review)
        .bind(&repo.actor)
        .bind(branch)
        .bind(head)
        .bind(pipeline)
        .bind(error)
        .execute(db)
        .await
        .map_err(internal)?;
    }
    Ok(())
}

pub(crate) async fn on_push(
    app: &App,
    db: &mut PgConnection,
    source: &Repo,
    receipt: Uuid,
    actor: &str,
    branch: &str,
    head: &str,
) -> WebResult<()> {
    let reviews: Vec<(Uuid, Uuid)> = sqlx::query_as(
        "SELECT d.review_id,r.project_id FROM review_diff_versions d JOIN reviews r ON r.id=d.review_id
         LEFT JOIN review_sources f ON f.review_id=r.id
         WHERE d.event_id=$1 AND coalesce(f.source_project_id,r.project_id)=$2
           AND r.source_branch=$3 AND NOT coalesce(f.detached,false) ORDER BY r.project_id,r.iid",
    )
    .bind(receipt)
    .bind(source.id)
    .bind(branch)
    .fetch_all(&mut *db)
    .await
    .map_err(internal)?;
    if reviews.is_empty() {
        return Ok(());
    }
    let role =
        crate::push_access::lock_membership(db, source.id, actor, Permission::Manage).await?;
    if role < Permission::Write {
        return Ok(());
    }
    let repo = Repo::authorized(app, actor.to_owned(), source.id, role)?;
    for (review, target) in reviews {
        if target_readable(db, target, actor).await? {
            on_source_revision(app, db, &repo, target, review, branch, head).await?;
        }
    }
    Ok(())
}

struct Revision<'a> {
    merge_request: &'a MergeRequestPipeline,
    branch: &'a str,
    head: &'a str,
}

async fn launch(
    app: &App,
    db: &mut PgConnection,
    repo: &Repo,
    revision: Revision<'_>,
    overrides: &BTreeMap<String, String>,
    inputs: Option<&yaml_serde::Mapping>,
) -> WebResult<TriggerResult> {
    ci::from_merge_request(
        app,
        db,
        repo,
        ci::Trigger {
            name: revision.branch,
            sha: revision.head,
            tag: false,
            source: PipelineSource::MergeRequestEvent,
            overrides,
            inputs,
        },
        revision.merge_request,
    )
    .await
    .map_err(internal)
}

#[derive(sqlx::FromRow)]
struct Metadata {
    api_id: i64,
    iid: i64,
    title: String,
    description: String,
    assignee_name: Option<String>,
    milestone_title: Option<String>,
    labels: Vec<String>,
    draft: bool,
    squash: bool,
    source_branch: String,
    target_branch: String,
    project_id: i64,
    project_path: String,
    source_uuid: Uuid,
    source_project_id: i64,
    source_project_path: String,
    diff_id: i64,
    diff_base: String,
}

async fn load(
    app: &App,
    db: &mut PgConnection,
    repo: &Repo,
    target: Uuid,
    review: Uuid,
    head: &str,
    automatic: bool,
) -> WebResult<Option<MergeRequestPipeline>> {
    let metadata: Option<Metadata> = sqlx::query_as(concat!(
        "SELECT r.api_id,r.iid,r.title,r.description,r.assignee_name,r.milestone_title,r.labels,
            forge_ready_title(r.title)<>r.title draft,r.squash,r.source_branch,r.target_branch,
            p.api_id project_id,p.owner||'/'||p.name project_path,source.id source_uuid,
            source.api_id source_project_id,source.owner||'/'||source.name source_project_path,
            diff.id diff_id,diff.base_commit_sha diff_base
         FROM review_details r JOIN forge_projects p ON p.id=r.project_id
         LEFT JOIN review_sources f ON f.review_id=r.id
         JOIN forge_projects source ON source.id=coalesce(f.source_project_id,r.project_id)
         JOIN LATERAL (
            SELECT v.id,v.base_commit_sha FROM review_diff_versions v
            LEFT JOIN gitlab_review_external_diffs d ON d.version_id=v.id
            WHERE v.review_id=r.id AND v.head_commit_sha=$3 ",
        include_str!("../reviews/version_order.sql"),
        " LIMIT 1) diff ON true
         WHERE r.id=$1 AND r.project_id=$2 AND $4 IN (r.project_id,source.id)
            AND NOT coalesce(f.detached,false) AND source.ready"
    ))
    .bind(review)
    .bind(target)
    .bind(head)
    .bind(repo.id)
    .fetch_optional(db)
    .await
    .map_err(internal)?;
    let Some(row) = metadata else {
        return Ok(None);
    };
    let target_reference = format!("refs/merge-requests/{}/head", row.iid);
    let reference = if repo.id == target {
        target_reference.clone()
    } else {
        row.source_branch.clone()
    };
    let project_url = app
        .origin
        .join(&row.project_path)
        .map_err(internal)?
        .to_string();
    let source_url = app
        .origin
        .join(&row.source_project_path)
        .map_err(internal)?
        .to_string();
    let protected = |project, branch: &str| {
        crate::protection::branches::Policy::load(&app.repos.join(format!("{project}.git")))
            .map(|policy| policy.matches(branch.as_bytes()))
            .map_err(internal)
    };
    let target_protected = protected(target, &row.target_branch)?;
    let source_protected = protected(row.source_uuid, &row.source_branch)?;
    let truncated = row.description.chars().nth(2700).is_some();
    let description = if truncated {
        format!(
            "{}...",
            row.description.chars().take(2697).collect::<String>()
        )
    } else {
        row.description
    };
    let mut variables = BTreeMap::from([
        ("CI_MERGE_REQUEST_EVENT_TYPE", "detached".into()),
        ("CI_MERGE_REQUEST_ID", row.api_id.to_string()),
        ("CI_MERGE_REQUEST_IID", row.iid.to_string()),
        ("CI_MERGE_REQUEST_REF_PATH", target_reference),
        ("CI_MERGE_REQUEST_TITLE", row.title),
        ("CI_MERGE_REQUEST_DESCRIPTION", description),
        (
            "CI_MERGE_REQUEST_DESCRIPTION_IS_TRUNCATED",
            truncated.to_string(),
        ),
        ("CI_MERGE_REQUEST_DRAFT", row.draft.to_string()),
        ("CI_MERGE_REQUEST_SQUASH_ON_MERGE", row.squash.to_string()),
        ("CI_MERGE_REQUEST_SOURCE_BRANCH_NAME", row.source_branch),
        ("CI_MERGE_REQUEST_TARGET_BRANCH_NAME", row.target_branch),
        ("CI_MERGE_REQUEST_SOURCE_BRANCH_SHA", String::new()),
        (
            "CI_MERGE_REQUEST_SOURCE_BRANCH_PROTECTED",
            source_protected.to_string(),
        ),
        ("CI_MERGE_REQUEST_TARGET_BRANCH_SHA", String::new()),
        (
            "CI_MERGE_REQUEST_TARGET_BRANCH_PROTECTED",
            target_protected.to_string(),
        ),
        ("CI_MERGE_REQUEST_DIFF_ID", row.diff_id.to_string()),
        ("CI_MERGE_REQUEST_DIFF_BASE_SHA", row.diff_base),
        ("CI_MERGE_REQUEST_PROJECT_ID", row.project_id.to_string()),
        ("CI_MERGE_REQUEST_PROJECT_PATH", row.project_path.clone()),
        ("CI_MERGE_REQUEST_PROJECT_URL", project_url.clone()),
        (
            "CI_MERGE_REQUEST_SOURCE_PROJECT_ID",
            row.source_project_id.to_string(),
        ),
        (
            "CI_MERGE_REQUEST_SOURCE_PROJECT_PATH",
            row.source_project_path,
        ),
        ("CI_MERGE_REQUEST_SOURCE_PROJECT_URL", source_url),
        (
            "CI_OPEN_MERGE_REQUESTS",
            format!("{}!{}", row.project_path, row.iid),
        ),
    ]);
    if let Some(assignee) = row.assignee_name {
        variables.insert("CI_MERGE_REQUEST_ASSIGNEES", assignee);
    }
    if let Some(milestone) = row.milestone_title {
        variables.insert("CI_MERGE_REQUEST_MILESTONE", milestone);
    }
    if !row.labels.is_empty() {
        variables.insert("CI_MERGE_REQUEST_LABELS", row.labels.join(","));
    }
    Ok(Some(MergeRequestPipeline {
        id: review,
        automatic,
        reference,
        variables,
    }))
}
