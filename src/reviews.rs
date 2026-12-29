pub(crate) mod push_options;
pub(crate) mod source_deletion;
pub(crate) mod versions;
pub(crate) mod webhook;

use crate::v4::archived_reviews;
use crate::{
    App,
    access::{Permission, WebError, WebResult, internal, missing},
    projects::{git, locked_git},
    repository::Repo,
    review_sources::{self, Source},
};
use axum::{
    Json,
    extract::{Path, Query, State},
    http::{HeaderMap, StatusCode},
};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use sqlx::{PgConnection, PgPool};
use std::{process::Stdio, time::Duration};
use tokio::{io::AsyncWriteExt, time::timeout};
use uuid::Uuid;

pub(crate) const CONTENT_CONFLICT: &str =
    "Merge conflict; resolve it on the source branch and push the resolution";
pub(crate) const CLOSED_AT_PREFIX: &str = "forge-closed-at:";

#[derive(Serialize, sqlx::FromRow)]
pub struct Review {
    #[serde(skip)]
    #[sqlx(default)]
    foreign_source: bool,
    #[serde(skip)]
    #[sqlx(default)]
    detached: bool,
    #[serde(skip)]
    imported_state: Option<String>,
    remove_source_branch: bool,
    squash: bool,
    draft: bool,
    pub id: Uuid,
    pub iid: i64,
    pub(crate) description: String,
    pub(crate) title: String,
    pub(crate) author: String,
    pub(crate) source_branch: String,
    pub(crate) target_branch: String,
}
#[derive(Serialize, sqlx::FromRow)]
pub struct Comment {
    #[serde(skip_serializing_if = "Option::is_none")]
    position: Option<serde_json::Value>,
    #[serde(skip)]
    id: i64,
    author: String,
    body: String,
}
#[derive(Deserialize)]
pub struct NewReview {
    squash: Option<bool>,
    target_project_id: Option<i64>,
    #[serde(default, deserialize_with = "provided")]
    remove_source_branch: Option<bool>,
    draft: Option<bool>,
    #[serde(flatten)]
    metadata: crate::v4::metadata::ReviewMetadata,
    milestone_id: Option<i64>,
    title: String,
    #[serde(default, deserialize_with = "provided")]
    description: Option<String>,
    source_branch: String,
    target_branch: String,
}
fn provided<'de, D: serde::Deserializer<'de>, T: Deserialize<'de>>(
    d: D,
) -> Result<Option<T>, D::Error> {
    T::deserialize(d).map(Some)
}

// Only v4 JSON accepts an explicit null during creation. Keep the existing
// NewReview decoder for the native JSON route and for URL-encoded forms.
#[derive(Deserialize)]
pub(crate) struct V4ReviewJson {
    description: Option<String>,
    #[serde(flatten)]
    input: NewReview,
}
impl V4ReviewJson {
    pub(crate) fn into_review(self) -> NewReview {
        NewReview {
            description: self.description,
            ..self.input
        }
    }
}

#[derive(Deserialize)]
pub struct NewComment {
    body: String,
}
#[derive(Clone, Deserialize, Serialize, PartialEq)]
pub struct Revisions {
    pub base: String,
    pub head: String,
}
#[derive(Default, Deserialize, Serialize, Clone, Copy, PartialEq)]
#[serde(rename_all = "snake_case")]
pub enum Strategy {
    #[default]
    FastForward,
    MergeCommit,
    Squash,
}
#[derive(Deserialize, PartialEq)]
pub struct MergeRequest {
    #[serde(flatten)]
    pub reviewed: Revisions,
    #[serde(skip)]
    pub(crate) observed_target: Option<String>,
    #[serde(default)]
    pub strategy: Option<Strategy>,
    pub squash: Option<bool>,
    pub squash_commit_message: Option<String>,
    pub merge_commit_message: Option<String>,
    #[serde(default)]
    pub should_remove_source_branch: Option<bool>,
}
struct Receipt {
    source_removed: Option<bool>,
    reviewed: Revisions,
    strategy: Strategy,
    squash_sha: Option<String>,
    merge_commit: Option<String>,
    result: String,
}
impl Receipt {
    async fn matches(&self, repo: &Repo, id: Uuid, request: &MergeRequest) -> WebResult<bool> {
        // An omitted strategy denotes the default at publication, even after an
        // administrator changes the project. Old receipts used fast-forward.
        let strategy = match (request.strategy, request.squash) {
            (Some(chosen), flag) if flag.is_none_or(|v| v == (chosen == Strategy::Squash)) => {
                chosen
            }
            (Some(_), _) => return Ok(false),
            (None, Some(true)) => Strategy::Squash,
            (None, flag) => {
                let prefix = format!("refs/forge/merged/{id}");
                if flag.is_none()
                    && object(repo, &format!("{prefix}/default-squash"))
                        .await?
                        .is_some()
                {
                    Strategy::Squash
                } else if object(repo, &format!("{prefix}/method-commit"))
                    .await?
                    .is_some()
                {
                    Strategy::MergeCommit
                } else {
                    Strategy::FastForward
                }
            }
        };
        let same = self.reviewed == request.reviewed
            && strategy == self.strategy
            && request
                .should_remove_source_branch
                .is_none_or(|wanted| wanted == self.source_removed.is_some());
        if !same {
            return Ok(false);
        }
        for (expected, commit) in [
            (&request.squash_commit_message, self.squash_sha.as_deref()),
            (&request.merge_commit_message, self.merge_commit.as_deref()),
        ] {
            if let Some(expected) = expected {
                let Some(commit) = commit else {
                    return Ok(false);
                };
                let actual = repo
                    .read(&["show", "-s", "--format=format:%B", commit], 8192)
                    .await?;
                let saved = std::str::from_utf8(&actual).map_err(internal)?;
                if saved.trim_end_matches('\n') != expected.trim_end_matches('\n') {
                    return Ok(false);
                }
            }
        }
        Ok(true)
    }
}
#[derive(Serialize)]
pub struct Detail {
    imported_history: bool,
    review: Review,
    state: &'static str,
    merge_sha: Option<String>,
    strategy: Option<Strategy>,
    can_merge: bool,
    source_removed: Option<bool>,
    can_change_state: bool,
    revisions: Option<Revisions>,
    patch: Option<String>,
    comments: Vec<Comment>,
    comments_before: Option<i64>,
}

fn conflict() -> WebError {
    WebError(
        StatusCode::CONFLICT,
        "Branches changed or cannot be fast-forwarded; reload the review",
    )
}

fn check_text(value: &str, max: usize) -> WebResult<()> {
    if value.trim().is_empty() || value.len() > max || value.contains('\0') {
        return Err(WebError(
            StatusCode::BAD_REQUEST,
            "Text is empty or too long",
        ));
    }
    Ok(())
}

pub(crate) async fn title_for(
    conn: &mut PgConnection,
    title: &str,
    draft: Option<bool>,
) -> WebResult<String> {
    check_text(title, 256)?;
    let title = title.trim();
    let Some(draft) = draft else {
        return Ok(title.to_owned());
    };
    let ready: String = sqlx::query_scalar("SELECT forge_ready_title($1)")
        .bind(title)
        .fetch_one(conn)
        .await
        .map_err(internal)?;
    let title = if !draft {
        ready
    } else if title == ready {
        format!("Draft: {title}")
    } else {
        title.to_owned()
    };
    check_text(&title, 256)?;
    Ok(title)
}

const SELECT_REVIEW: &str = "SELECT EXISTS(SELECT FROM review_sources s WHERE s.review_id=reviews.id) AS foreign_source,
        EXISTS(SELECT FROM review_sources s WHERE s.review_id=reviews.id AND s.detached) AS detached,
        id,imported_state,iid,description,title,author,source_branch,target_branch,remove_source_branch,squash,forge_ready_title(title)<>title AS draft
    FROM reviews WHERE project_id=$1 AND id=$2";

// The public web routes use a project-local IID. Older native clients address the
// same review by its UUID. Resolve numeric references only after repository access.
async fn review_id(db: &PgPool, project: Uuid, reference: &str) -> WebResult<Uuid> {
    if let Ok(id) = Uuid::parse_str(reference) {
        return Ok(id);
    }
    let iid = reference
        .parse::<i64>()
        .ok()
        .filter(|v| *v > 0)
        .ok_or_else(missing)?;
    sqlx::query_scalar("SELECT id FROM reviews WHERE project_id=$1 AND iid=$2")
        .bind(project)
        .bind(iid)
        .fetch_optional(db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)
}

async fn lookup(db: &PgPool, project: Uuid, id: Uuid) -> WebResult<Review> {
    sqlx::query_as(SELECT_REVIEW)
        .bind(project)
        .bind(id)
        .fetch_optional(db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)
}

pub(crate) async fn lock_review(
    conn: &mut PgConnection,
    project: Uuid,
    id: Uuid,
) -> WebResult<Review> {
    let row: Review = sqlx::query_as(&format!("{SELECT_REVIEW} FOR NO KEY UPDATE"))
        .bind(project)
        .bind(id)
        .fetch_optional(conn)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    if row.imported_state.is_some() {
        return Err(archived_reviews::immutable());
    }
    Ok(row)
}

pub(crate) async fn object(repo: &Repo, reference: &str) -> WebResult<Option<String>> {
    let hash = repo
        .output(&["show-ref", "--verify", "--hash", "--", reference], 128)
        .await?;
    Ok(hash.map(|s| String::from_utf8_lossy(&s).trim().to_owned()))
}

async fn receipt(repo: &Repo, id: Uuid) -> WebResult<Option<Receipt>> {
    let prefix = format!("refs/forge/merged/{id}");
    let Some(head) = object(repo, &format!("{prefix}/head")).await? else {
        return Ok(None);
    };
    let base = object(repo, &format!("{prefix}/base"))
        .await?
        .ok_or_else(|| internal("incomplete merge receipt"))?;
    let merge_commit = object(repo, &format!("{prefix}/commit")).await?;
    let squash_sha = object(repo, &format!("{prefix}/squash")).await?;
    let strategy = if squash_sha.is_some() {
        Strategy::Squash
    } else if merge_commit.is_some() {
        Strategy::MergeCommit
    } else {
        Strategy::FastForward
    };
    let result = merge_commit
        .as_ref()
        .or(squash_sha.as_ref())
        .unwrap_or(&head)
        .clone();
    let source_removed = if object(repo, &format!("{prefix}/source-removed"))
        .await?
        .is_some()
    {
        Some(true)
    } else if object(repo, &format!("{prefix}/source-kept"))
        .await?
        .is_some()
    {
        Some(false)
    } else {
        None
    };
    Ok(Some(Receipt {
        squash_sha,
        merge_commit,
        source_removed,
        reviewed: Revisions { base, head },
        strategy,
        result,
    }))
}

impl Review {
    fn source_ref(&self) -> String {
        if self.foreign_source {
            review_sources::reference(self.id)
        } else {
            format!("refs/heads/{}", self.source_branch)
        }
    }
}

async fn diff_snapshot(
    repo: &Repo,
    tips: Option<&Revisions>,
) -> WebResult<Option<serde_json::Value>> {
    if let Some(tips) = tips
        && let Some(base) = crate::v4::review_changes::common_ancestor(repo, tips).await?
    {
        return Ok(Some(
            serde_json::json!({"base_sha": base, "start_sha": tips.base, "head_sha": tips.head}),
        ));
    }
    Ok(None)
}

async fn live(repo: &Repo, source_ref: &str, target: &str) -> WebResult<Option<Revisions>> {
    let Some(head) = object(repo, source_ref).await? else {
        return Ok(None);
    };
    let Some(base) = object(repo, &format!("refs/heads/{target}")).await? else {
        return Ok(None);
    };
    Ok(Some(Revisions { base, head }))
}

pub(crate) async fn review_tip(
    db: &PgPool,
    repo: &Repo,
    id: Uuid,
    branch: &str,
    refresh: bool,
) -> WebResult<String> {
    if let Some(source) = review_sources::lookup(db, id).await? {
        if refresh {
            source.refresh(db, repo, id).await?;
        }
        Ok(review_sources::reference(id))
    } else {
        Ok(format!("refs/heads/{branch}"))
    }
}

pub async fn create(
    State(app): State<App>,
    Path((owner, project)): Path<(String, String)>,
    headers: HeaderMap,
    Json(q): Json<NewReview>,
) -> WebResult<(StatusCode, Json<Review>)> {
    let repo = Repo::access(&app, &headers, &owner, &project, Permission::Write).await?;
    let (_, digest) = crate::access::authenticated_token(&app.db, &headers).await?;
    let (_, review) = submit(&app, &repo, q, &digest).await?;
    Ok((StatusCode::CREATED, review))
}

pub(crate) async fn submit(
    app: &App,
    repo: &Repo,
    q: NewReview,
    digest: &[u8; 32],
) -> WebResult<(i64, Json<Review>)> {
    if repo.permission < Permission::Write {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "Write access required in the source project",
        ));
    }
    let number: i64 = sqlx::query_scalar("SELECT api_id FROM projects WHERE id=$1")
        .bind(repo.id)
        .fetch_one(&app.db)
        .await
        .map_err(internal)?;
    let destination = q.target_project_id.unwrap_or(number);
    if destination == number {
        return Ok((number, create_for(app, repo, q, None, digest).await?));
    }
    let target = crate::v4::contribution_repository(app, &repo.actor, destination).await?;
    let source = Source {
        id: None,
        detached: false,
        initial_sha: None,
        project: repo.id,
        author: repo.actor.clone(),
        branch: q.source_branch.clone(),
    };
    let allowed = {
        let mut conn = app.db.acquire().await.map_err(internal)?;
        source.permitted(&mut conn, target.id).await?
    };
    if !allowed {
        return Err(WebError(
            StatusCode::BAD_REQUEST,
            "Choose a target in the same fork network",
        ));
    }
    if q.remove_source_branch == Some(true) {
        return Err(WebError(
            StatusCode::BAD_REQUEST,
            "Automatic deletion of a fork branch is unavailable",
        ));
    }

    Ok((
        destination,
        create_for(app, &target, q, Some(source), digest).await?,
    ))
}

async fn create_for(
    app: &App,
    repo: &Repo,
    mut q: NewReview,
    source: Option<Source>,
    digest: &[u8; 32],
) -> WebResult<Json<Review>> {
    if q.description
        .as_deref()
        .is_some_and(|s| s.len() > 65536 || s.contains('\0'))
    {
        return Err(WebError(StatusCode::BAD_REQUEST, "Invalid description"));
    }
    check_text(&q.title, 256)?;
    if source.is_none() && q.source_branch == q.target_branch {
        return Err(WebError(
            StatusCode::BAD_REQUEST,
            "Choose two different branches",
        ));
    }
    for name in [&q.source_branch, &q.target_branch] {
        check_text(name, 1024)?;
        if repo
            .output(&["check-ref-format", &format!("refs/heads/{name}")], 64)
            .await?
            .is_none()
        {
            return Err(WebError(StatusCode::BAD_REQUEST, "Invalid branch name"));
        }
    }
    let id = Uuid::new_v4();
    object(repo, &format!("refs/heads/{}", q.target_branch))
        .await?
        .ok_or_else(missing)?;
    let prepared = if let Some(source) = &source {
        Some(source.prepare(repo).await?)
    } else {
        object(repo, &format!("refs/heads/{}", q.source_branch))
            .await?
            .ok_or_else(missing)?;
        None
    };
    let _policy = if source.is_none() {
        Some(crate::v4::pipeline_create::lock_policy(repo).await?)
    } else {
        None
    };
    let mut tx = app.db.begin().await.map_err(internal)?;
    if let Some(source) = &source {
        let permission = source.gate(&mut tx, repo.id).await?;
        crate::access::lock_token(&mut tx, &repo.actor, digest).await?;
        source.check_new(&mut tx, repo, &q.target_branch).await?;
        if repo.permission.min(permission) < Permission::Write {
            q.metadata = Default::default();
            q.milestone_id = None;
        }
    }
    if source.is_none() {
        let role =
            crate::push_access::lock_membership(&mut tx, repo.id, &repo.actor, repo.permission)
                .await?;
        if role < Permission::Write {
            return Err(WebError(StatusCode::FORBIDDEN, "Write access required"));
        }
        crate::access::lock_token(&mut tx, &repo.actor, digest).await?;
    }
    if !crate::v4::merge_request_access::existing_access(&mut tx, repo.id, &repo.actor).await? {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "Merge requests are unavailable",
        ));
    }
    let source_project = source.as_ref().map_or(repo.id, |source| source.project);
    let review = insert_record(app, &mut tx, repo, q, id, source_project).await?;
    let external = source.is_some();
    if let (Some(source), Some(snapshot)) = (source, prepared) {
        sqlx::query(
            "INSERT INTO review_sources(review_id,source_project_id,initial_sha) VALUES($1,$2,$3)",
        )
        .bind(id)
        .bind(source.project)
        .bind(&snapshot.head)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
        let _guard = source.guard(repo, &snapshot.head).await?;
        snapshot.park(repo, id)?;
    }
    tx.commit().await.map_err(internal)?;
    if external {
        review_sources::finish_initial_event(app, repo, id).await?;
    }
    Ok(Json(review))
}

// These links describe the text of an unmerged, same-project review. They
// must never be treated as authorisation or input to a merge closure job.
async fn record_closing_candidates(
    conn: &mut PgConnection,
    repo: &Repo,
    review: &Review,
    text: (&str, &str),
    new: bool,
) -> WebResult<()> {
    if review.foreign_source || review.detached || review.imported_state.is_some() {
        return Ok(());
    }
    let numbers = crate::issue_closures::candidates(repo, text.0, text.1, None).await?;
    if numbers.is_empty() && new {
        return Ok(());
    }

    // The caller holds the review lock. Resolve project-local IIDs as the
    // current editor and protect just the matching issues from deletion.
    sqlx::query(
        "WITH visible AS MATERIALIZED (
            SELECT i.id FROM reviews r
            JOIN projects p ON p.id=r.project_id AND p.default_branch=r.target_branch
            JOIN review_activity a ON a.review_id=r.id AND a.action='opened'
            JOIN issues i ON i.project_id=p.id
            WHERE r.id=$1 AND r.project_id=$2 AND i.iid=ANY($4)
              AND i.id IN (SELECT id FROM forge_readable_issues($3,$2) WHERE iid=ANY($4))
            ORDER BY i.id LIMIT 500 FOR KEY SHARE OF i
         ), removed AS (
            DELETE FROM review_closing_candidates
            WHERE review_id=$1 AND issue_id NOT IN (SELECT id FROM visible)
         )
         INSERT INTO review_closing_candidates(review_id,issue_id)
         SELECT $1,id FROM visible ON CONFLICT DO NOTHING",
    )
    .bind(review.id)
    .bind(repo.id)
    .bind(&repo.actor)
    .bind(numbers)
    .execute(&mut *conn)
    .await
    .map_err(internal)?;
    Ok(())
}

async fn insert_record(
    app: &App,
    conn: &mut PgConnection,
    repo: &Repo,
    q: NewReview,
    id: Uuid,
    source_project: Uuid,
) -> WebResult<Review> {
    crate::v4::lifecycle::writable(conn, repo.id).await?;
    let squash = crate::squash::Policy::load(conn, repo.id)
        .await?
        .initial(q.squash);
    let remove_source = match q.remove_source_branch {
        Some(choice) => choice,
        None if source_project != repo.id => false,
        None => {
            sqlx::query_scalar("SELECT remove_source_branch_after_merge FROM projects WHERE id=$1")
                .bind(source_project)
                .fetch_one(&mut *conn)
                .await
                .map_err(internal)?
        }
    };
    let title = title_for(conn, &q.title, q.draft).await?;
    q.metadata.lock_labels(conn, repo.id).await?;
    if source_project == repo.id {
        review_sources::check_open_pair(
            conn,
            repo,
            source_project,
            &q.source_branch,
            &q.target_branch,
            None,
        )
        .await?;
    }
    let milestone =
        crate::v4::milestones::resolve(conn, repo.id, q.milestone_id.unwrap_or(0)).await?;
    let iid:i64=sqlx::query_scalar("INSERT INTO review_counters(project_id,last_iid) VALUES($1,1)
       ON CONFLICT(project_id) DO UPDATE SET last_iid=review_counters.last_iid+1 RETURNING last_iid")
       .bind(repo.id).fetch_one(&mut *conn).await.map_err(internal)?;
    let review: Review=sqlx::query_as("INSERT INTO reviews(id,project_id,title,author,source_branch,target_branch,iid,description,milestone_id,remove_source_branch,squash,description_is_null) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12) RETURNING id,imported_state,iid,description,title,author,source_branch,target_branch,remove_source_branch,squash,forge_ready_title(title)<>title AS draft")
        .bind(id).bind(repo.id).bind(title).bind(&repo.actor).bind(q.source_branch).bind(q.target_branch)
        .bind(iid).bind(q.description.as_deref().unwrap_or_default()).bind(milestone).bind(remove_source).bind(squash).bind(q.description.is_none()).fetch_one(&mut *conn).await.map_err(internal)?;
    sqlx::query("INSERT INTO review_activity(review_id,action,actor) VALUES($1,'opened',$2)")
        .bind(id)
        .bind(&repo.actor)
        .execute(&mut *conn)
        .await
        .map_err(internal)?;
    if source_project == repo.id {
        record_closing_candidates(
            conn,
            repo,
            &review,
            (&review.title, &review.description),
            true,
        )
        .await?;
    }
    q.metadata.apply(conn, repo.id, iid, &repo.actor).await?;
    if q.metadata.requested() || milestone.is_some() {
        crate::v4::resource_events::Assignments::default()
            .record(
                conn,
                crate::v4::metadata::Kind::Review,
                repo.id,
                iid,
                &repo.actor,
            )
            .await?;
    }
    crate::issue_closures::record_mentions(
        conn,
        &repo.actor,
        review.id,
        ("", ""),
        (&review.title, &review.description),
    )
    .await?;
    crate::v4::notifications::created(
        conn,
        repo.id,
        crate::v4::metadata::Kind::Review,
        iid,
        &repo.actor,
        &review.title,
        &review.description,
    )
    .await?;
    if source_project == repo.id
        && let Some(tips) = live(
            repo,
            &format!("refs/heads/{}", review.source_branch),
            &review.target_branch,
        )
        .await?
    {
        versions::publish(conn, repo, review.id, &tips).await?;
        crate::v4::merge_request_pipeline::on_open(
            app,
            conn,
            repo,
            review.id,
            &review.source_branch,
            &tips.head,
        )
        .await?;
    }
    if source_project == repo.id {
        webhook::enqueue(app, conn, repo, id, &repo.actor, webhook::Change::Open).await?;
    }
    Ok(review)
}

#[derive(Serialize)]
pub struct ListedReview {
    #[serde(flatten)]
    review: Review,
    state: &'static str,
}
#[derive(Serialize)]
pub struct ReviewList {
    items: Vec<ListedReview>,
    can_create: bool,
    next_before: Option<Uuid>,
}
#[derive(Deserialize)]
pub struct Page<T> {
    before: Option<T>,
    limit: Option<i64>,
}

fn page_size(limit: Option<i64>, maximum: i64) -> WebResult<i64> {
    let size = limit.unwrap_or(maximum);
    if !(1..=maximum).contains(&size) {
        return Err(WebError(
            StatusCode::BAD_REQUEST,
            "Page size is outside the supported range",
        ));
    }
    Ok(size)
}

pub async fn list(
    State(app): State<App>,
    Path((owner, project)): Path<(String, String)>,
    headers: HeaderMap,
    Query(page): Query<Page<Uuid>>,
) -> WebResult<Json<ReviewList>> {
    let repo = Repo::access(&app, &headers, &owner, &project, Permission::Read).await?;
    let limit = page_size(page.limit, 100)?;
    let mut reviews:Vec<Review>=sqlx::query_as(
        "SELECT EXISTS(SELECT FROM review_sources s WHERE s.review_id=reviews.id) AS foreign_source,
        EXISTS(SELECT FROM review_sources s WHERE s.review_id=reviews.id AND s.detached) AS detached,
        id,imported_state,iid,description,title,author,source_branch,target_branch,remove_source_branch,squash,forge_ready_title(title)<>title AS draft FROM reviews
         WHERE project_id=$1 AND ($2::uuid IS NULL OR (created_at,id) < (SELECT created_at,id FROM reviews WHERE project_id=$1 AND id=$2))
         ORDER BY created_at DESC,id DESC LIMIT $3")
        .bind(repo.id).bind(page.before).bind(limit+1).fetch_all(&app.db).await.map_err(internal)?;
    let more = reviews.len() > limit as usize;
    reviews.truncate(limit as usize);
    let next_before = reviews.last().filter(|_| more).map(|r| r.id);
    let mut args = vec![
        String::from("for-each-ref"),
        String::from("--format=%(refname)"),
    ];
    for review in &reviews {
        args.push(format!("refs/forge/closed/{}", review.id));
        args.push(format!("refs/forge/merged/{}/head", review.id));
    }
    let markers = if reviews.is_empty() {
        Vec::new()
    } else {
        let args: Vec<_> = args.iter().map(String::as_str).collect();
        repo.read(&args, 32 * 1024).await?
    };
    let markers: std::collections::HashSet<_> = std::str::from_utf8(&markers)
        .map_err(internal)?
        .lines()
        .collect();
    let items = reviews
        .into_iter()
        .map(|review| {
            let state = if review.imported_state.as_deref() == Some("closed") {
                "closed"
            } else if review.imported_state.as_deref() == Some("merged")
                || markers.contains(format!("refs/forge/merged/{}/head", review.id).as_str())
            {
                "merged"
            } else if review.detached
                || markers.contains(format!("refs/forge/closed/{}", review.id).as_str())
            {
                "closed"
            } else {
                "open"
            };
            ListedReview { review, state }
        })
        .collect();
    Ok(Json(ReviewList {
        items,
        can_create: repo.permission >= Permission::Write,
        next_before,
    }))
}

#[derive(Serialize)]
pub struct CommentPage {
    items: Vec<Comment>,
    next_before: Option<i64>,
}
async fn comment_page(db: &PgPool, id: Uuid, page: Page<i64>) -> WebResult<CommentPage> {
    let limit = page_size(page.limit, 200)?;
    let mut items:Vec<Comment>=sqlx::query_as(
        "SELECT id,author,body,position FROM review_comments WHERE review_id=$1 AND ($2::bigint IS NULL OR id<$2) ORDER BY id DESC LIMIT $3")
        .bind(id).bind(page.before).bind(limit+1).fetch_all(db).await.map_err(internal)?;
    let more = items.len() > limit as usize;
    items.truncate(limit as usize);
    let next_before = items.last().filter(|_| more).map(|c| c.id);
    items.reverse();
    Ok(CommentPage { items, next_before })
}

pub async fn comments(
    State(app): State<App>,
    Path((owner, project, reference)): Path<(String, String, String)>,
    headers: HeaderMap,
    Query(page): Query<Page<i64>>,
) -> WebResult<Json<CommentPage>> {
    let repo = Repo::access(&app, &headers, &owner, &project, Permission::Read).await?;
    let id = review_id(&app.db, repo.id, &reference).await?;
    lookup(&app.db, repo.id, id).await?;
    comment_page(&app.db, id, page).await.map(Json)
}

pub struct Status {
    pub squash_sha: Option<String>,
    pub archive: Option<archived_reviews::Historical>,
    pub source_removed: Option<bool>,
    pub state: &'static str,
    pub revisions: Option<Revisions>,
    pub merge_sha: Option<String>,
    pub strategy: Option<Strategy>,
    closed_marker: Option<String>,
}

impl Status {
    pub(crate) async fn closed_at(&self, repo: &Repo) -> WebResult<Option<DateTime<Utc>>> {
        let Some(marker) = self.closed_marker.as_deref() else {
            return Ok(None);
        };
        // Older closures point to an empty tree, which has no recorded time.
        let bytes = repo.output(&["cat-file", "blob", marker], 128).await?;
        Ok(bytes
            .as_deref()
            .and_then(|bytes| std::str::from_utf8(bytes).ok())
            .and_then(|text| text.lines().next())
            .and_then(|text| text.strip_prefix(CLOSED_AT_PREFIX))
            .and_then(|date| date.parse().ok()))
    }
}

pub async fn status(
    db: &PgPool,
    repo: &Repo,
    id: Uuid,
    source: &str,
    target: &str,
) -> WebResult<Status> {
    if let Some(h) = archived_reviews::get(db, id).await? {
        return Ok(Status {
            squash_sha: h.squash_sha.clone(),
            state: h.state(),
            revisions: h.revisions(),
            merge_sha: h.merge_sha.clone(),
            strategy: None,
            source_removed: None,
            archive: Some(h),
            closed_marker: None,
        });
    }
    let mut closed_marker = None;
    let (state, revisions, merge_sha, strategy, source_removed, squash_sha) =
        match receipt(repo, id).await? {
            Some(done) => (
                "merged",
                Some(done.reviewed),
                Some(done.result),
                Some(done.strategy),
                done.source_removed,
                done.squash_sha,
            ),
            None => {
                closed_marker = object(repo, &format!("refs/forge/closed/{id}")).await?;
                let closed = closed_marker.is_some()
                    || review_sources::lookup(db, id)
                        .await?
                        .is_some_and(|s| s.detached);
                (
                    if closed { "closed" } else { "open" },
                    live(
                        repo,
                        &review_tip(db, repo, id, source, !closed).await?,
                        target,
                    )
                    .await?,
                    None,
                    None,
                    None,
                    None,
                )
            }
        };
    Ok(Status {
        squash_sha,
        archive: None,
        source_removed,
        state,
        revisions,
        merge_sha,
        strategy,
        closed_marker,
    })
}

pub async fn detail(
    State(app): State<App>,
    Path((owner, project, reference)): Path<(String, String, String)>,
    headers: HeaderMap,
) -> WebResult<Json<Detail>> {
    let repo = Repo::access(&app, &headers, &owner, &project, Permission::Read).await?;
    let id = review_id(&app.db, repo.id, &reference).await?;
    let review = lookup(&app.db, repo.id, id).await?;
    let Status {
        squash_sha: _,
        archive,
        source_removed,
        state,
        revisions,
        merge_sha,
        strategy,
        ..
    } = status(
        &app.db,
        &repo,
        id,
        &review.source_branch,
        &review.target_branch,
    )
    .await?;
    let patch = if archive.is_some() {
        match archived_reviews::bytes(&app.db, id).await? {
            Some(b) if b.len() <= 2 * 1024 * 1024 => {
                Some(String::from_utf8_lossy(archived_reviews::patch_only(&b)?).into_owned())
            }
            _ => None,
        }
    } else if let Some(r) = &revisions {
        let result = repo
            .output(
                &[
                    "diff",
                    "--no-ext-diff",
                    "--no-textconv",
                    "--no-color",
                    &format!("{}...{}", r.base, r.head),
                    "--",
                ],
                2 * 1024 * 1024,
            )
            .await;
        match result {
            Ok(data) => data.map(|data| String::from_utf8_lossy(&data).into_owned()),
            Err(WebError(StatusCode::PAYLOAD_TOO_LARGE, _)) => None,
            Err(error) => return Err(error),
        }
    } else {
        None
    };
    let comments = comment_page(
        &app.db,
        id,
        Page {
            before: None,
            limit: None,
        },
    )
    .await?;
    let current_source = if state == "open" && review.foreign_source {
        let source = review_sources::lookup(&app.db, id)
            .await?
            .ok_or_else(missing)?;
        source.current(&app.db, &repo, id).await?
    } else {
        true
    };
    Ok(Json(Detail {
        imported_history: archive.is_some(),
        source_removed,
        merge_sha,
        strategy,
        can_change_state: archive.is_none()
            && state != "merged"
            && !review.detached
            && may_edit(&repo, &review),
        can_merge: current_source
            && state == "open"
            && !review.draft
            && can_merge(&repo, &review.target_branch, repo.permission)?
            && !crate::discussion_policy::blocked(&app.db, id).await?,
        review,
        state,
        revisions,
        patch,
        comments: comments.items,
        comments_before: comments.next_before,
    }))
}

pub async fn comment(
    State(app): State<App>,
    Path((owner, project, reference)): Path<(String, String, String)>,
    headers: HeaderMap,
    Json(q): Json<NewComment>,
) -> WebResult<StatusCode> {
    let repo = Repo::access(&app, &headers, &owner, &project, Permission::Read).await?;
    let id = review_id(&app.db, repo.id, &reference).await?;
    check_text(&q.body, 4096)?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    let note = sqlx::query_scalar(
        "INSERT INTO review_comments(review_id,author,body)
         SELECT id,$3,$4 FROM reviews WHERE project_id=$1 AND id=$2 RETURNING id",
    )
    .bind(repo.id)
    .bind(id)
    .bind(&repo.actor)
    .bind(q.body.trim())
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    crate::v4::enqueue_review_note(&app, &mut tx, &repo, id, note).await?;
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::CREATED)
}

pub async fn merge(
    State(app): State<App>,
    Path((owner, project, reference)): Path<(String, String, String)>,
    headers: HeaderMap,
    Json(expected): Json<MergeRequest>,
) -> WebResult<StatusCode> {
    let repo = Repo::access(&app, &headers, &owner, &project, Permission::Write).await?;
    let id = review_id(&app.db, repo.id, &reference).await?;
    let (_, digest) = crate::access::authenticated_token(&app.db, &headers).await?;
    merge_for(&app, &repo, id, expected, &digest).await
}

pub(crate) fn can_merge(repo: &Repo, branch: &str, level: Permission) -> WebResult<bool> {
    Ok(crate::protection::branches::Policy::load(&repo.path)
        .map_err(internal)?
        .can_merge(branch.as_bytes(), level))
}
fn require_merge(repo: &Repo, branch: &str, level: Permission) -> WebResult<()> {
    if can_merge(repo, branch, level)? {
        Ok(())
    } else {
        Err(WebError(
            StatusCode::FORBIDDEN,
            "Merge access required for the target branch",
        ))
    }
}

pub async fn merge_for(
    app: &App,
    repo: &Repo,
    id: Uuid,
    expected: MergeRequest,
    digest: &[u8; 32],
) -> WebResult<StatusCode> {
    let db = &app.db;
    if repo.permission < Permission::Write {
        return Err(WebError(StatusCode::FORBIDDEN, "Insufficient permissions"));
    }
    for message in [
        &expected.squash_commit_message,
        &expected.merge_commit_message,
    ]
    .into_iter()
    .flatten()
    {
        if message.trim().is_empty() || message.len() > 4096 || message.contains('\0') {
            return Err(WebError(
                StatusCode::BAD_REQUEST,
                "Provide a commit message of 1 to 4096 bytes",
            ));
        }
    }
    // Read the review and its Git generation under the same row lock used by text edits.
    // Release the SQL connection before computing trees or waiting for the Git transaction.
    let mut snapshot = db.begin().await.map_err(internal)?;
    let review = lock_review(&mut snapshot, repo.id, id).await?;
    if expected
        .observed_target
        .as_ref()
        .is_some_and(|target| target != &review.target_branch)
    {
        return Err(conflict());
    }
    let settings = crate::merge_method::Settings::load(&mut snapshot, repo.id).await?;
    require_merge(repo, &review.target_branch, repo.permission)?;
    let epoch = format!("refs/forge/merge-generations/{id}");
    let guard = match object(repo, &epoch).await? {
        Some(current) => format!("delete {epoch} {current}\n"),
        None => format!("verify {epoch}\n"),
    };
    snapshot.commit().await.map_err(internal)?;
    if let Some(existing) = receipt(repo, id).await? {
        crate::issue_closures::settle(app, repo, id).await?;
        return if existing.matches(repo, id, &expected).await? {
            Ok(StatusCode::NO_CONTENT)
        } else {
            Err(conflict())
        };
    }
    let strategy = settings.strategy(expected.strategy, expected.squash, review.squash)?;
    let merge_after_squash = strategy == Strategy::Squash && settings.plain_merge_commit();
    if expected.squash_commit_message.is_some() && strategy != Strategy::Squash {
        return Err(WebError(
            StatusCode::BAD_REQUEST,
            "A squash message requires a squash merge",
        ));
    }
    if expected.merge_commit_message.is_some()
        && strategy != Strategy::MergeCommit
        && !merge_after_squash
    {
        return Err(WebError(
            StatusCode::BAD_REQUEST,
            "A merge commit message requires a merge commit",
        ));
    }
    if object(repo, &format!("refs/forge/closed/{id}"))
        .await?
        .is_some()
    {
        return Err(WebError(
            StatusCode::CONFLICT,
            "Reopen the review before merging",
        ));
    }
    if review.draft {
        return Err(WebError(
            StatusCode::METHOD_NOT_ALLOWED,
            "Mark the draft as ready before merging",
        ));
    }
    let foreign = review_sources::lookup(db, id).await?;
    let source_ref = if let Some(source) = &foreign {
        if expected
            .should_remove_source_branch
            .unwrap_or(review.remove_source_branch)
        {
            return Err(WebError(
                StatusCode::BAD_REQUEST,
                "Automatic deletion of a fork branch is unavailable",
            ));
        }
        source.refresh(db, repo, id).await?;
        review_sources::reference(id)
    } else {
        format!("refs/heads/{}", review.source_branch)
    };
    let live_tips = live(repo, &source_ref, &review.target_branch).await?;
    if live_tips.as_ref() != Some(&expected.reviewed) {
        // A simultaneous retry may have completed between the receipt and branch reads.
        if let Some(done) = receipt(repo, id).await? {
            crate::issue_closures::settle(app, repo, id).await?;
            if done.matches(repo, id, &expected).await? {
                return Ok(StatusCode::NO_CONTENT);
            }
        }
        return Err(conflict());
    }
    let revisions = &expected.reviewed;
    let Revisions { base, head } = revisions;
    if base == head {
        return Err(WebError(
            StatusCode::CONFLICT,
            "Source and target already point to the same commit",
        ));
    }
    if strategy != Strategy::FastForward
        && settings
            .merge_method
            .is_some_and(crate::merge_method::Method::requires_linear)
        && history(repo, revisions).await? != History::FastForward
    {
        return Err(WebError(
            StatusCode::CONFLICT,
            "Update the source branch to include the target before merging",
        ));
    }
    let (result, commit_ref) = match strategy {
        Strategy::FastForward => {
            if repo
                .output(&["merge-base", "--is-ancestor", base, head], 64)
                .await?
                .is_none()
            {
                return Err(conflict());
            }
            (head.clone(), String::new())
        }
        Strategy::MergeCommit | Strategy::Squash => {
            let tree = clean_merge_tree(repo, revisions).await?;
            let mut record = String::new();
            let mut second_parent = head.clone();
            if strategy == Strategy::Squash {
                let (parent, content) = if merge_after_squash {
                    // The inner commit contains the source changes alone. Target-only
                    // changes belong to the tree of the outer merge commit.
                    let hash = |bytes: Vec<u8>| {
                        String::from_utf8(bytes)
                            .map(|s| s.trim().to_owned())
                            .map_err(internal)
                    };
                    (
                        hash(repo.read(&["merge-base", base, head], 128).await?)?,
                        hash(
                            repo.read(&["rev-parse", &format!("{head}^{{tree}}")], 128)
                                .await?,
                        )?,
                    )
                } else {
                    (base.clone(), tree.clone())
                };
                let message = expected
                    .squash_commit_message
                    .as_deref()
                    .unwrap_or(&review.title);
                second_parent =
                    write_commit(repo, &content, &[&parent], Some(&review.author), message).await?;
                record.push_str(&format!(
                    "create refs/forge/merged/{id}/squash {second_parent}\n"
                ));
            }
            if strategy == Strategy::MergeCommit || merge_after_squash {
                let message = expected
                    .merge_commit_message
                    .as_deref()
                    .unwrap_or(&review.title);
                let commit =
                    write_commit(repo, &tree, &[base, &second_parent], None, message).await?;
                record.push_str(&format!("create refs/forge/merged/{id}/commit {commit}\n"));
                (commit, record)
            } else {
                (second_parent, record)
            }
        }
    };
    let policy = crate::lfs::locks::guard_merge(repo, base, &result).await?;
    require_merge(repo, &review.target_branch, repo.permission)?;
    let (source_op, source_receipt) = if expected
        .should_remove_source_branch
        .unwrap_or(review.remove_source_branch)
    {
        let removable = crate::protection::may_remove_source(&repo.path, &review.source_branch)
            .map_err(internal)?;
        let marker = if removable {
            "source-removed"
        } else {
            "source-kept"
        };
        let operation = if removable { "delete" } else { "verify" };
        (
            operation,
            format!("create refs/forge/merged/{id}/{marker} {head}\n"),
        )
    } else {
        ("verify", String::new())
    };
    let discussions = crate::discussion_policy::guard(&repo.path, true).await?;
    if crate::discussion_policy::blocked(db, id).await? && receipt(repo, id).await?.is_none() {
        return Err(WebError(
            StatusCode::METHOD_NOT_ALLOWED,
            "Resolve open discussions before merging",
        ));
    }
    let job = crate::issue_closures::prepare(db, repo, &review, revisions).await?;
    let issue_ref = format!("create refs/forge/merged/{id}/issues-{job} {result}\n");
    let mut default_receipt = if settings.squash_option.effective(review.squash) {
        format!("create refs/forge/merged/{id}/default-squash {result}\n")
    } else {
        String::new()
    };
    if settings.plain_merge_commit() {
        default_receipt.push_str(&format!(
            "create refs/forge/merged/{id}/method-commit {result}\n"
        ));
    }
    // Both branch tips, review state, target update and receipt participate in one Git transaction.
    let transaction = format!(
        "start\nverify refs/forge/closed/{id}\n{guard}{source_op} {source_ref} {head}\nupdate refs/heads/{} {result} {base}\ncreate refs/forge/merged/{id}/base {base}\ncreate refs/forge/merged/{id}/head {head}\n{default_receipt}{commit_ref}{issue_ref}{source_receipt}prepare\ncommit\n",
        review.target_branch
    );
    let access = async {
        let mut lease = db.begin().await.map_err(internal)?;
        if let Some(source) = &foreign {
            source.gate(&mut lease, repo.id).await?;
        }
        let current =
            crate::push_access::lock_level(&mut lease, repo.id, &repo.actor, repo.permission)
                .await?;
        crate::access::lock_token(&mut lease, &repo.actor, digest).await?;
        require_merge(repo, &review.target_branch, current)?;
        let current_settings = crate::merge_method::Settings::load(&mut lease, repo.id).await?;
        let approved =
            current_settings.strategy(expected.strategy, expected.squash, review.squash)?;
        if current_settings.merge_method != settings.merge_method
            || approved != strategy
            || current_settings.squash_option.effective(review.squash)
                != settings.squash_option.effective(review.squash)
        {
            return Err(WebError(
                StatusCode::METHOD_NOT_ALLOWED,
                "Project merge settings changed during merge",
            ));
        }
        let mut command = git_with_locks([policy, discussions]);
        if let Some(source) = &foreign {
            review_sources::inherit_guard(&mut command, source.guard(repo, head).await?);
        }
        Ok((lease, command))
    }
    .await;
    let (lease, command) = match access {
        Ok(value) => value,
        Err(error) => {
            crate::issue_closures::discard(db, job).await?;
            return Err(error);
        }
    };
    let publication = run_ref_transaction(repo, &transaction, command).await;
    drop(lease);
    if !publication? {
        crate::issue_closures::discard(db, job).await?;
        let matched = match receipt(repo, id).await? {
            Some(done) => done.matches(repo, id, &expected).await?,
            None => false,
        };
        if !matched {
            return Err(conflict());
        }
    }
    crate::issue_closures::settle(app, repo, id).await?;
    Ok(StatusCode::NO_CONTENT)
}

#[derive(PartialEq, Eq)]
enum History {
    FastForward,
    Integrated,
    Diverged,
    Unrelated,
}

async fn history(repo: &Repo, tips: &Revisions) -> WebResult<History> {
    let (status, output) = repo
        .run(git(), &["merge-base", &tips.base, &tips.head], 128)
        .await?;
    if status.code() == Some(1) {
        return Ok(History::Unrelated);
    }
    if !status.success() {
        return Err(internal("git merge-base failed"));
    }
    let ancestor = std::str::from_utf8(&output).map_err(internal)?.trim();
    Ok(if ancestor == tips.head {
        History::Integrated
    } else if ancestor == tips.base {
        History::FastForward
    } else {
        History::Diverged
    })
}

enum MergeTree {
    Clean(String),
    Conflicts(Vec<String>),
}

async fn merge_tree(repo: &Repo, tips: &Revisions) -> WebResult<MergeTree> {
    let (status, out) = repo
        .run(
            locked_git(&repo.path),
            &[
                "merge-tree",
                "--write-tree",
                "--no-messages",
                "--name-only",
                "-z",
                &tips.base,
                &tips.head,
            ],
            2 * 1024 * 1024,
        )
        .await?;
    let mut parts = out.split(|b| *b == 0);
    let tree = parts.next().unwrap_or_default();
    if status.code() == Some(1) {
        let files = parts
            .take_while(|path| !path.is_empty())
            .map(|path| String::from_utf8_lossy(path).into_owned())
            .collect();
        return Ok(MergeTree::Conflicts(files));
    }
    if !status.success() {
        return Err(internal("git merge-tree failed"));
    }
    Ok(MergeTree::Clean(
        std::str::from_utf8(tree)
            .map_err(internal)?
            .trim()
            .to_owned(),
    ))
}

#[derive(Serialize)]
pub struct Mergeability {
    status: &'static str,
    revisions: Option<Revisions>,
    conflicts: Vec<String>,
}

pub async fn mergeability(
    State(app): State<App>,
    Path((owner, project, reference)): Path<(String, String, String)>,
    headers: HeaderMap,
) -> WebResult<Json<Mergeability>> {
    let repo = Repo::access(&app, &headers, &owner, &project, Permission::Read).await?;
    let id = review_id(&app.db, repo.id, &reference).await?;
    mergeability_for(&app, &repo, id).await
}

impl Mergeability {
    pub(crate) fn detailed_status(&self) -> &'static str {
        Self::detail(self.status)
    }

    // CE's public merge_status describes the Git check. Drafts, discussion
    // policy and linear history can block a merge before we run that check.
    pub(crate) async fn public_merge_status(
        &self,
        repo: &Repo,
        closed_refs: Option<&serde_json::Value>,
    ) -> WebResult<&'static str> {
        let snapshot;
        let tips = match self.status {
            "draft" | "discussions_not_resolved" | "rebase_required" => self.revisions.as_ref(),
            "closed" => {
                // A later push must not change the result of a closed review.
                let Some(refs) = closed_refs else {
                    return Ok("unchecked");
                };
                let (Some(base), Some(head)) =
                    (refs["start_sha"].as_str(), refs["head_sha"].as_str())
                else {
                    return Ok("unchecked");
                };
                snapshot = Revisions {
                    base: base.to_owned(),
                    head: head.to_owned(),
                };
                if self.revisions.as_ref() != Some(&snapshot) {
                    for sha in [base, head] {
                        match repo.commit(Some(sha)).await {
                            Ok(Some(id)) if id == sha => {}
                            Err(error) if error.0 != StatusCode::NOT_FOUND => return Err(error),
                            _ => return Ok("unchecked"),
                        }
                    }
                }
                Some(&snapshot)
            }
            _ => None,
        };
        let checked = if let Some(tips) = tips {
            match compare_revisions(repo, tips, None).await {
                Ok((status, _)) => status,
                Err(error) if error.0 == StatusCode::PAYLOAD_TOO_LARGE => "unchecked",
                Err(error) => return Err(error),
            }
        } else {
            self.status
        };
        Ok(match checked {
            "conflicts" | "unrelated" | "missing_branch" => "cannot_be_merged",
            "fast_forward" | "merge_commit" | "merge_commit_required" => "can_be_merged",
            _ => "unchecked",
        })
    }

    fn detail(status: &str) -> &'static str {
        match status {
            "merged" | "closed" => "not_open",
            "source_unavailable" | "missing_branch" | "already_integrated" => "commits_status",
            "draft" => "draft_status",
            "discussions_not_resolved" => "discussions_not_resolved",
            "conflicts" | "unrelated" => "conflict",
            "rebase_required" => "need_rebase",
            "fast_forward" | "merge_commit" | "merge_commit_required" => "mergeable",
            _ => "unchecked",
        }
    }
}

async fn compare_revisions(
    repo: &Repo,
    tips: &Revisions,
    method: Option<crate::merge_method::Method>,
) -> WebResult<(&'static str, Vec<String>)> {
    let status = match history(repo, tips).await? {
        History::FastForward if method.is_some_and(crate::merge_method::Method::merge_commit) => {
            "merge_commit_required"
        }
        History::FastForward => "fast_forward",
        History::Integrated => "already_integrated",
        History::Unrelated => "unrelated",
        History::Diverged if method.is_some_and(crate::merge_method::Method::requires_linear) => {
            "rebase_required"
        }
        History::Diverged => match merge_tree(repo, tips).await? {
            MergeTree::Clean(_) => "merge_commit",
            MergeTree::Conflicts(files) => return Ok(("conflicts", files)),
        },
    };
    Ok((status, Vec::new()))
}

pub(crate) async fn mergeability_for(
    app: &App,
    repo: &Repo,
    id: Uuid,
) -> WebResult<Json<Mergeability>> {
    let review = lookup(&app.db, repo.id, id).await?;
    let mut conflicts = Vec::new();
    let (status, revisions) = if let Some(h) = archived_reviews::get(&app.db, id).await? {
        (h.state(), h.revisions())
    } else if let Some(done) = receipt(repo, id).await? {
        ("merged", Some(done.reviewed))
    } else {
        let source_ref = review_tip(&app.db, repo, id, &review.source_branch, true).await?;
        let tips = live(repo, &source_ref, &review.target_branch).await?;
        let status = if review.detached
            || object(repo, &format!("refs/forge/closed/{id}"))
                .await?
                .is_some()
        {
            "closed"
        } else if let Some(source) = review_sources::lookup(&app.db, id).await?
            && !source.current(&app.db, repo, id).await?
        {
            "source_unavailable"
        } else if review.draft {
            "draft"
        } else if crate::discussion_policy::blocked(&app.db, id).await? {
            "discussions_not_resolved"
        } else if let Some(tips) = &tips {
            let method: Option<crate::merge_method::Method> =
                sqlx::query_scalar("SELECT merge_method FROM projects WHERE id=$1")
                    .bind(repo.id)
                    .fetch_one(&app.db)
                    .await
                    .map_err(internal)?;
            let (status, files) = compare_revisions(repo, tips, method).await?;
            conflicts = files;
            status
        } else {
            "missing_branch"
        };
        (status, tips)
    };
    Ok(Json(Mergeability {
        status,
        revisions,
        conflicts,
    }))
}

async fn clean_merge_tree(repo: &Repo, tips: &Revisions) -> WebResult<String> {
    match history(repo, tips).await? {
        History::Unrelated => {
            return Err(WebError(
                StatusCode::CONFLICT,
                "Branches have no common ancestor",
            ));
        }
        History::Integrated => {
            return Err(WebError(
                StatusCode::CONFLICT,
                "Source changes are already in the target branch",
            ));
        }
        History::FastForward | History::Diverged => {}
    }
    let MergeTree::Clean(tree) = merge_tree(repo, tips).await? else {
        return Err(WebError(StatusCode::CONFLICT, CONTENT_CONFLICT));
    };
    Ok(tree)
}
// Keep previews in the server-owned namespace. A read must never move a
// branch, publish a merge receipt, or trigger the push hooks.
pub(crate) async fn preview(repo: &Repo, review: &Review, tips: &Revisions) -> WebResult<String> {
    let id = review.id;
    let reference = format!("refs/forge/merge-previews/{id}");
    let target = format!("refs/heads/{}", review.target_branch);
    let source = review.source_ref();
    let Revisions { base, head } = tips;
    let cached = if let Some(sha) = object(repo, &reference).await? {
        let parents = repo
            .read(&["show", "-s", "--format=%P", &sha, "--"], 256)
            .await?;
        (parents == format!("{base} {head}\n").as_bytes()).then_some(sha)
    } else {
        None
    };
    let (sha, action) = if let Some(sha) = cached {
        (sha, "verify")
    } else {
        let tree = clean_merge_tree(repo, tips)
            .await
            .map_err(|error| match error {
                WebError(StatusCode::CONFLICT, message) => {
                    WebError(StatusCode::BAD_REQUEST, message)
                }
                other => other,
            })?;
        (
            write_commit(repo, &tree, &[base, head], None, &review.title).await?,
            "update",
        )
    };
    let transaction = format!(
        "start\nverify refs/forge/closed/{id}\nverify refs/forge/merged/{id}/head\nverify {target} {base}\nverify {source} {head}\n{action} {reference} {sha}\nprepare\ncommit\n"
    );
    if !ref_transaction(repo, &transaction).await? {
        return Err(conflict());
    }
    Ok(sha)
}

async fn write_commit(
    repo: &Repo,
    tree: &str,
    parents: &[&str],
    author: Option<&str>,
    message: &str,
) -> WebResult<String> {
    let mut git = locked_git(&repo.path);
    let committer = format!("user.name={}", repo.actor);
    let email = format!("user.email={}@forge.invalid", repo.actor);
    let mut args = vec!["-c", &committer, "-c", &email, "commit-tree", tree];
    for parent in parents {
        args.extend(["-p", parent]);
    }
    if let Some(name) = author {
        git.env("GIT_AUTHOR_NAME", name)
            .env("GIT_AUTHOR_EMAIL", format!("{name}@forge.invalid"));
    }
    args.extend(["-m", message]);
    let (status, output) = repo.run(git, &args, 128).await?;
    if !status.success() {
        return Err(internal("git commit-tree failed"));
    }
    Ok(String::from_utf8(output)
        .map_err(internal)?
        .trim()
        .to_owned())
}

pub(crate) async fn release_refs(repo: &Repo, id: Uuid) -> WebResult<()> {
    let refs = repo
        .read(
            &[
                "for-each-ref",
                "--format=%(refname) %(objectname)",
                &format!("refs/forge/merge-previews/{id}"),
                &format!("refs/forge/closed/{id}"),
                &format!("refs/forge/merge-generations/{id}"),
                &format!("refs/forge/merged/{id}/"),
                &format!("refs/forge/review-diffs/{id}/"),
                &review_sources::reference(id),
            ],
            crate::repository::LIST_LIMIT,
        )
        .await?;
    if refs.is_empty() {
        return Ok(());
    }
    let mut transaction = String::from("start\n");
    for line in std::str::from_utf8(&refs).map_err(internal)?.lines() {
        transaction.push_str(&format!("delete {line}\n"));
    }
    transaction.push_str("prepare\ncommit\n");
    if !ref_transaction(repo, &transaction).await? {
        return Err(conflict());
    }
    Ok(())
}

pub(crate) async fn ref_transaction(repo: &Repo, transaction: &str) -> WebResult<bool> {
    run_ref_transaction(repo, transaction, locked_git(&repo.path)).await
}

// Keep the same open file description and its shared flock in Git. If the server
// exits after spawning Git, policy writers still wait until that child exits.
pub(crate) fn git_with_locks<const N: usize>(locks: [std::fs::File; N]) -> tokio::process::Command {
    let mut command = git();
    // SAFETY: fcntl(F_SETFD) is async-signal-safe. The command owns all descriptors.
    unsafe {
        command.pre_exec(move || {
            for lock in &locks {
                rustix::io::fcntl_setfd(lock, rustix::io::FdFlags::empty())?;
            }
            Ok(())
        });
    }
    command
}

pub(crate) async fn run_ref_transaction(
    repo: &Repo,
    transaction: &str,
    mut command: tokio::process::Command,
) -> WebResult<bool> {
    if transaction.lines().any(|line| {
        line.split_once(' ').is_some_and(|(verb, rest)| {
            matches!(verb, "create" | "update" | "delete")
                && (rest.starts_with("refs/heads/") || rest.starts_with("refs/tags/"))
        })
    }) {
        let gate = crate::push_events::publication::gate(&repo.path).map_err(internal)?;
        let gate = timeout(
            Duration::from_secs(12),
            crate::push_events::publication::lock(repo.path.clone(), gate),
        )
        .await
        .map_err(|_| WebError(StatusCode::GATEWAY_TIMEOUT, "Git ref publication timed out"))?
        .map_err(internal)?;
        if crate::default_branch::awaiting_repair(&repo.path).map_err(internal)? {
            return Err(WebError(
                StatusCode::SERVICE_UNAVAILABLE,
                "Default branch update awaits recovery",
            ));
        }
        review_sources::inherit_guard(&mut command, gate.into());
    }
    let mut child = command
        .arg("--git-dir")
        .arg(&repo.path)
        .args(["update-ref", "--no-deref", "--stdin"])
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map_err(internal)?;
    let mut stdin = child
        .stdin
        .take()
        .ok_or_else(|| internal("missing ref transaction stdin"))?;
    stdin
        .write_all(transaction.as_bytes())
        .await
        .map_err(internal)?;
    drop(stdin);
    let result = timeout(Duration::from_secs(15), child.wait())
        .await
        .map_err(|_| WebError(StatusCode::GATEWAY_TIMEOUT, "Merge timed out"))?
        .map_err(internal)?;
    Ok(result.success())
}

async fn write_marker(repo: &Repo, bytes: &[u8]) -> WebResult<String> {
    use std::io::Write;
    let mut file = tempfile::NamedTempFile::new().map_err(internal)?;
    file.write_all(bytes).map_err(internal)?;
    let path = file
        .path()
        .to_str()
        .ok_or_else(|| internal("invalid temporary directory"))?;
    let (status, hash) = repo
        .run(
            locked_git(&repo.path),
            &["hash-object", "-w", "--", path],
            128,
        )
        .await?;
    if !status.success() {
        return Err(internal("cannot write review marker"));
    }
    Ok(String::from_utf8(hash).map_err(internal)?.trim().to_owned())
}

// A fresh object prevents a delayed Git child from publishing a merge based on older text.
pub(crate) async fn rotate_generation(
    repo: &Repo,
    review: Uuid,
    require_open: bool,
) -> WebResult<bool> {
    let hash = write_marker(repo, Uuid::new_v4().as_bytes()).await?;
    let state = if require_open {
        format!("verify refs/forge/closed/{review}\n")
    } else {
        String::new()
    };
    let transaction = format!(
        "start\nverify refs/forge/merged/{review}/head\n{state}update refs/forge/merge-generations/{review} {hash}\nprepare\ncommit\n"
    );
    ref_transaction(repo, &transaction).await
}

fn may_edit(repo: &Repo, review: &Review) -> bool {
    may_edit_as(repo, &review.author, review.foreign_source)
}

pub(crate) fn may_edit_as(repo: &Repo, author: &str, foreign_source: bool) -> bool {
    repo.permission >= Permission::Maintain
        || ((repo.permission >= Permission::Write || foreign_source) && author == repo.actor)
}

pub(crate) enum RetargetError {
    InvalidTarget,
    SameBranch,
    Duplicate(i64),
    Other(WebError),
}

impl From<WebError> for RetargetError {
    fn from(error: WebError) -> Self {
        Self::Other(error)
    }
}

pub(crate) async fn retarget(
    conn: &mut PgConnection,
    repo: &Repo,
    review: &Review,
    target: &str,
) -> Result<bool, RetargetError> {
    if review.detached {
        return Err(WebError(StatusCode::CONFLICT, "Fork was detached; open a new review").into());
    }
    check_text(target, 1024).map_err(|_| RetargetError::InvalidTarget)?;
    if repo
        .output(&["check-ref-format", &format!("refs/heads/{target}")], 64)
        .await?
        .is_none()
    {
        return Err(RetargetError::InvalidTarget);
    }
    if !review.foreign_source && review.source_branch == target {
        return Err(RetargetError::SameBranch);
    }
    let closed = object(repo, &format!("refs/forge/closed/{}", review.id))
        .await?
        .is_some();
    if review.target_branch == target {
        return Ok(closed);
    }

    if !closed {
        let source_project =
            sqlx::query_scalar("SELECT source_project_id FROM review_sources WHERE review_id=$1")
                .bind(review.id)
                .fetch_optional(&mut *conn)
                .await
                .map_err(internal)?;
        if let Some(iid) = review_sources::lock_pair_open_review(
            conn,
            repo,
            source_project.unwrap_or(repo.id),
            &review.source_branch,
            target,
            Some(review.id),
        )
        .await?
        {
            return Err(RetargetError::Duplicate(iid));
        }
    }

    let source_ref = review.source_ref();
    let new_tips = if closed {
        None
    } else {
        live(repo, &source_ref, target).await?
    };
    let tips = if let Some(tips) = new_tips.as_ref() {
        versions::publish(conn, repo, review.id, tips).await?;
        new_tips
    } else {
        live(repo, &source_ref, &review.target_branch).await?
    };
    let snapshot = diff_snapshot(repo, tips.as_ref()).await?;
    // These are fallback REST display values. Merge decisions still require live refs.
    sqlx::query(
        "UPDATE reviews SET target_branch=$2, retarget_diff_refs=CASE WHEN $4
            THEN coalesce(retarget_diff_refs,$3) ELSE coalesce($3,retarget_diff_refs) END WHERE id=$1",
    )
    .bind(review.id)
    .bind(target)
    .bind(snapshot)
    .bind(closed)
    .execute(&mut *conn)
    .await
    .map_err(internal)?;
    Ok(closed)
}

pub(crate) async fn guard_edit(conn: &mut PgConnection, id: Uuid) -> WebResult<()> {
    let legacy: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM merge_issue_jobs WHERE review_id=$1 AND NOT guarded)",
    )
    .bind(id)
    .fetch_one(conn)
    .await
    .map_err(internal)?;
    if legacy {
        return Err(WebError(
            StatusCode::CONFLICT,
            "An earlier merge is awaiting reconciliation",
        ));
    }
    Ok(())
}

#[derive(Deserialize)]
pub(crate) struct ReviewEdit {
    #[serde(skip)]
    description_is_null: bool,
    #[serde(default, deserialize_with = "crate::v4::nullable_boolean")]
    squash: Option<bool>,
    #[serde(default, deserialize_with = "crate::v4::nullable_boolean")]
    remove_source_branch: Option<bool>,
    #[serde(default, deserialize_with = "crate::v4::nullable_boolean")]
    draft: Option<bool>,
    title: Option<String>,
    #[serde(skip)]
    description: Option<String>,
}
impl ReviewEdit {
    pub(crate) fn take_remove_source_branch(&mut self) -> Option<bool> {
        self.remove_source_branch.take()
    }

    // Both REST and push options may retarget in the same edit. Refresh only
    // after the transaction contains the final branch and approved text.
    pub(crate) async fn refresh_closing_candidates(
        &self,
        conn: &mut PgConnection,
        repo: &Repo,
        review: &Review,
        retargeted: bool,
    ) -> WebResult<()> {
        if retargeted || self.title.is_some() || self.description.is_some() {
            record_closing_candidates(
                conn,
                repo,
                review,
                (
                    self.title.as_deref().unwrap_or(&review.title),
                    self.description.as_deref().unwrap_or(&review.description),
                ),
                false,
            )
            .await?;
        }
        Ok(())
    }

    pub(crate) fn requested(&self) -> bool {
        self.title.is_some()
            || self.description.is_some()
            || self.draft.is_some()
            || self.remove_source_branch.is_some()
            || self.squash.is_some()
    }

    // Called only for a supplied key. All text consumers must see an empty
    // string when the API clears a description to null.
    pub(crate) fn set_description(&mut self, value: Option<String>) {
        self.description_is_null = value.is_none();
        self.description = Some(value.unwrap_or_default());
    }

    pub(crate) fn has_blank_title(&self) -> bool {
        self.title
            .as_deref()
            .is_some_and(|title| title.trim().is_empty())
    }

    pub(crate) fn title_only(&self) -> bool {
        self.title.is_some()
            && self.description.is_none()
            && self.draft.is_none()
            && self.remove_source_branch.is_none()
            && self.squash.is_none()
    }

    // Caller holds the review row lock until commit. Rotating the ref is the last
    // step before SQL commit; a rollback after rotation only makes old merges retry.
    pub(crate) async fn apply(
        &self,
        conn: &mut PgConnection,
        repo: &Repo,
        review: &Review,
        require_open: bool,
        project_title_edit: bool,
    ) -> WebResult<()> {
        let legacy_edit = may_edit(repo, review);
        let denied = || {
            WebError(
                StatusCode::FORBIDDEN,
                "Only the author or owner can edit the review",
            )
        };
        if !legacy_edit
            && (!(project_title_edit
                && require_open
                && !review.foreign_source
                && repo.permission >= Permission::Write
                && self.title_only())
                || object(repo, &format!("refs/forge/closed/{}", review.id))
                    .await?
                    .is_some()
                || object(repo, &format!("refs/forge/merged/{}/head", review.id))
                    .await?
                    .is_some())
        {
            return Err(denied());
        }
        let title = if self.title.is_some() || self.draft.is_some() {
            Some(
                title_for(
                    conn,
                    self.title.as_deref().unwrap_or(&review.title),
                    self.draft,
                )
                .await?,
            )
        } else {
            None
        };
        if !legacy_edit && let Some(title) = title.as_deref() {
            let draft: bool = sqlx::query_scalar("SELECT forge_ready_title($1)<>$1")
                .bind(title)
                .fetch_one(&mut *conn)
                .await
                .map_err(internal)?;
            if draft != review.draft {
                return Err(denied());
            }
        }
        if self
            .description
            .as_ref()
            .is_some_and(|s| s.len() > 65536 || s.contains('\0'))
        {
            return Err(WebError(StatusCode::BAD_REQUEST, "Invalid description"));
        }
        guard_edit(conn, review.id).await?;
        if self.remove_source_branch == Some(true)
            && sqlx::query_scalar::<_, bool>(
                "SELECT EXISTS(SELECT FROM review_sources WHERE review_id=$1)",
            )
            .bind(review.id)
            .fetch_one(&mut *conn)
            .await
            .map_err(internal)?
        {
            return Err(WebError(
                StatusCode::BAD_REQUEST,
                "Automatic deletion of a fork branch is unavailable",
            ));
        }
        sqlx::query(
            "WITH content AS (
                SELECT forge_ready_title(coalesce($2,title))<>forge_ready_title(title)
                    OR coalesce($3,description)<>description
                    OR ($3 IS NOT NULL AND description_is_null<>$7) AS edited
                FROM reviews WHERE id=$1
             )
             UPDATE reviews SET title=coalesce($2,title),description=coalesce($3,description),
                description_is_null=CASE WHEN $3 IS NULL THEN description_is_null ELSE $7 END,
                remove_source_branch=coalesce($4,remove_source_branch),squash=coalesce($5,squash),
                last_edited_by_id=CASE WHEN content.edited THEN (SELECT api_id FROM accounts WHERE username=$6) ELSE last_edited_by_id END,
                last_edited_at=CASE WHEN content.edited THEN clock_timestamp() ELSE last_edited_at END
             FROM content WHERE id=$1",
        )
            .bind(review.id).bind(&title).bind(&self.description).bind(self.remove_source_branch).bind(self.squash).bind(&repo.actor)
            .bind(self.description_is_null)
            .execute(&mut *conn).await.map_err(internal)?;
        let before = (review.title.as_str(), review.description.as_str());
        let after = (
            title.as_deref().unwrap_or(before.0),
            self.description.as_deref().unwrap_or(before.1),
        );
        crate::issue_closures::record_mentions(conn, &repo.actor, review.id, before, after).await?;
        crate::v4::notifications::edited(
            conn,
            repo.id,
            crate::v4::metadata::Kind::Review,
            review.iid,
            &repo.actor,
            before,
            after,
        )
        .await?;
        if !rotate_generation(repo, review.id, require_open).await? {
            return Err(WebError(
                StatusCode::CONFLICT,
                "Only an open review can be edited; refresh and retry",
            ));
        }
        Ok(())
    }
}

#[derive(Clone, Copy, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum StateEvent {
    Close,
    Reopen,
}
#[derive(Deserialize)]
pub struct Edit {
    pub(crate) state_event: StateEvent,
    #[serde(skip)]
    pub(crate) close_preference: Option<(bool, [u8; 32])>,
}

pub async fn edit(
    State(app): State<App>,
    Path((owner, project, reference)): Path<(String, String, String)>,
    headers: HeaderMap,
    Json(input): Json<Edit>,
) -> WebResult<StatusCode> {
    let repo = Repo::access(&app, &headers, &owner, &project, Permission::Read).await?;
    let id = review_id(&app.db, repo.id, &reference).await?;
    edit_for(&app, &repo, id, input).await
}

async fn save_diff_snapshot(
    conn: &mut PgConnection,
    repo: &Repo,
    id: Uuid,
    tips: Option<&Revisions>,
) -> WebResult<()> {
    if let Some(snapshot) = diff_snapshot(repo, tips).await? {
        sqlx::query("UPDATE reviews SET retarget_diff_refs=$2 WHERE id=$1")
            .bind(id)
            .bind(snapshot)
            .execute(conn)
            .await
            .map_err(internal)?;
    }
    Ok(())
}

pub(crate) const REOPEN_MISSING_BRANCH: &str = "Both branches must exist to reopen a review";

pub async fn edit_for(app: &App, repo: &Repo, id: Uuid, input: Edit) -> WebResult<StatusCode> {
    let db = &app.db;
    let review = lookup(db, repo.id, id).await?;
    if review.imported_state.is_some() {
        return Err(archived_reviews::immutable());
    }
    if !may_edit(repo, &review) {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "Only the author or owner can change the review state",
        ));
    }
    if input.close_preference.is_some() && review.foreign_source {
        return Err(WebError(
            StatusCode::BAD_REQUEST,
            "Cannot change a fork preference when closing",
        ));
    }
    if review.detached {
        return match input.state_event {
            StateEvent::Close => Ok(StatusCode::NO_CONTENT),
            StateEvent::Reopen => Err(WebError(
                StatusCode::CONFLICT,
                "Fork was detached; open a new review",
            )),
        };
    }
    let merged = format!("refs/forge/merged/{id}/head");
    let closed = format!("refs/forge/closed/{id}");
    if object(repo, &merged).await?.is_some() {
        return Err(WebError(StatusCode::CONFLICT, "Review already merged"));
    }
    let marker = object(repo, &closed).await?;
    let changed = || WebError(StatusCode::CONFLICT, "The review changed; reload and retry");
    let preference_only = matches!(input.state_event, StateEvent::Close) && marker.is_some();
    let mut reservation;
    let edit = match (input.state_event, marker) {
        (StateEvent::Close, marker) if marker.is_none() || input.close_preference.is_some() => {
            let mut tx = db.begin().await.map_err(internal)?;
            if let Some((_, digest)) = input.close_preference {
                let role = crate::push_access::lock_membership(
                    &mut tx,
                    repo.id,
                    &repo.actor,
                    repo.permission,
                )
                .await?;
                if role < repo.permission || role < Permission::Write {
                    return Err(WebError(StatusCode::FORBIDDEN, "Write access required"));
                }
                crate::access::lock_token(&mut tx, &repo.actor, &digest).await?;
            }
            let locked = lock_review(&mut tx, repo.id, id).await?;
            if input.close_preference.is_some() {
                if locked.foreign_source || !may_edit(repo, &locked) {
                    return Err(WebError(StatusCode::FORBIDDEN, "Cannot edit this review"));
                }
                guard_edit(&mut tx, id).await?;
            }
            let mut edit = if let Some(marker) = marker {
                // A repeated close may edit the preference without closing again.
                // Keep the original timestamp and guard against a concurrent reopen.
                if input
                    .close_preference
                    .is_some_and(|(remove, _)| remove == locked.remove_source_branch)
                {
                    // The marker was read before we acquired the review lock.
                    let check = format!(
                        "start\nverify {merged}\nverify {closed} {marker}\nprepare\ncommit\n"
                    );
                    if ref_transaction(repo, &check).await? {
                        return Ok(StatusCode::NO_CONTENT);
                    }
                    return Err(changed());
                }
                format!("verify {closed} {marker}\n")
            } else {
                let tips = live(repo, &locked.source_ref(), &locked.target_branch).await?;
                save_diff_snapshot(&mut tx, repo, id, tips.as_ref()).await?;
                let timestamp = format!("{CLOSED_AT_PREFIX}{}", Utc::now().to_rfc3339());
                let marker = write_marker(repo, timestamp.as_bytes()).await?;
                format!("create {closed} {marker}\n")
            };
            reservation = (tx, None);
            if input.close_preference.is_some() {
                // Invalidate a merge prepared with the previous preference even after reopening.
                let generation = write_marker(repo, Uuid::new_v4().as_bytes()).await?;
                edit.push_str(&format!(
                    "update refs/forge/merge-generations/{id} {generation}\n"
                ));
            }
            edit
        }
        (StateEvent::Reopen, Some(marker)) => {
            let source_ref = if let Some(source) = review_sources::lookup(db, id).await? {
                let prepared = source.prepare(repo).await?;
                let (tx, guard) = source
                    .lock_reopen(db, repo, &review.target_branch, &prepared.head)
                    .await?;
                prepared.publish(repo, id).await?;
                reservation = (tx, Some(guard));
                review_sources::reference(id)
            } else {
                let mut tx = db.begin().await.map_err(internal)?;
                let locked = lock_review(&mut tx, repo.id, id).await?;
                if locked.target_branch != review.target_branch {
                    return Err(conflict());
                }
                if review_sources::lock_pair_open_review(
                    &mut tx,
                    repo,
                    repo.id,
                    &review.source_branch,
                    &review.target_branch,
                    Some(id),
                )
                .await?
                .is_some()
                {
                    return Ok(StatusCode::NO_CONTENT);
                }
                record_closing_candidates(
                    &mut tx,
                    repo,
                    &locked,
                    (&locked.title, &locked.description),
                    false,
                )
                .await?;
                reservation = (tx, None);
                format!("refs/heads/{}", review.source_branch)
            };
            let tips = live(repo, &source_ref, &review.target_branch)
                .await?
                .ok_or(WebError(StatusCode::CONFLICT, REOPEN_MISSING_BRANCH))?;
            save_diff_snapshot(&mut reservation.0, repo, id, Some(&tips)).await?;
            versions::publish(&mut reservation.0, repo, id, &tips).await?;
            format!(
                "verify {} {}\nverify refs/heads/{} {}\ndelete {closed} {marker}\n",
                source_ref, tips.head, review.target_branch, tips.base
            )
        }
        _ => return Ok(StatusCode::NO_CONTENT),
    };
    let (mut tx, _source_guard) = reservation;
    let previous = if preference_only {
        None
    } else {
        webhook::before(app, &mut tx, repo, id).await?
    };
    sqlx::query(
        "UPDATE reviews SET updated_at=greatest(updated_at,clock_timestamp()),
            remove_source_branch=coalesce($2,remove_source_branch) WHERE id=$1",
    )
    .bind(id)
    .bind(input.close_preference.map(|(remove, _)| remove))
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    if !preference_only {
        let state = match input.state_event {
            StateEvent::Close => "closed",
            StateEvent::Reopen => "reopened",
        };
        crate::v4::resource_events::review_state(&mut tx, id, &repo.actor, state).await?;
        crate::v4::notifications::state_change(
            &mut tx,
            repo.id,
            crate::v4::metadata::Kind::Review,
            review.iid,
            &repo.actor,
            matches!(input.state_event, StateEvent::Close),
        )
        .await?;
    }
    if let Some(previous) = previous {
        let change = match input.state_event {
            StateEvent::Close => webhook::Change::Close(previous),
            StateEvent::Reopen => webhook::Change::Reopen(previous),
        };
        webhook::enqueue(app, &mut tx, repo, id, &repo.actor, change).await?;
    }
    if !ref_transaction(
        repo,
        &format!("start\nverify {merged}\n{edit}prepare\ncommit\n"),
    )
    .await?
    {
        return Err(changed());
    }
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

#[cfg(test)]
mod review_json_tests {
    use super::{NewReview, V4ReviewJson};
    use serde_json::{Value, json};

    #[test]
    fn only_v4_json_accepts_null_when_creating_a_review() {
        let mut input = json!({
            "title":"Review","source_branch":"topic","target_branch":"main",
            "squash":true,"target_project_id":7,"labels":"sample"
        });
        let decode = |row: &Value| {
            serde_json::from_value::<V4ReviewJson>(row.clone()).map(V4ReviewJson::into_review)
        };
        let native = |row: &Value| serde_json::from_value::<NewReview>(row.clone());
        assert_eq!(native(&input).unwrap().description, None);
        assert_eq!(decode(&input).unwrap().description, None);
        input["description"] = Value::Null;
        assert!(native(&input).is_err());
        let review = decode(&input).unwrap();
        assert_eq!(review.description, None);
        assert_eq!(review.squash, Some(true));
        assert_eq!(review.target_project_id, Some(7));
        assert!(review.metadata.requested());
        for text in ["", "Review text"] {
            input["description"] = json!(text);
            assert_eq!(native(&input).unwrap().description.as_deref(), Some(text));
            assert_eq!(decode(&input).unwrap().description.as_deref(), Some(text));
        }
        for invalid in [json!(false), json!(17), json!([]), json!({})] {
            input["description"] = invalid;
            assert!(native(&input).is_err());
            assert!(decode(&input).is_err());
        }
    }
}
