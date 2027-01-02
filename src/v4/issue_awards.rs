use super::{Pagination, input::Input, issues::Context, profiles};
use crate::{
    App,
    access::{WebError, WebResult, authenticated_v4, internal, lock_token, missing},
};
use axum::{
    Extension, Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::get,
};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use uuid::Uuid;

#[derive(Copy, Clone)]
enum Kind {
    Issue,
    IssueNote,
    MergeRequest,
    ReviewNote,
    Snippet,
    SnippetNote,
}

#[derive(Deserialize)]
struct Target {
    project: String,
    iid: i64,
    note: Option<i64>,
    award: Option<i64>,
}

impl Kind {
    fn table(self) -> &'static str {
        match self {
            Self::Issue => "issue_awards",
            Self::IssueNote => "issue_note_awards",
            Self::MergeRequest => "review_awards",
            Self::ReviewNote => "review_note_awards",
            Self::Snippet => "snippet_awards",
            Self::SnippetNote => "snippet_note_awards",
        }
    }
    fn key(self) -> &'static str {
        match self {
            Self::Issue => "issue_id",
            Self::MergeRequest => "review_id",
            Self::Snippet => "snippet_id",
            Self::IssueNote | Self::ReviewNote | Self::SnippetNote => "note_id",
        }
    }
    fn name(self) -> &'static str {
        match self {
            Self::Issue => "Issue",
            Self::MergeRequest => "MergeRequest",
            Self::Snippet => "Snippet",
            Self::IssueNote | Self::ReviewNote | Self::SnippetNote => "Note",
        }
    }
    async fn context(self, app: &App, actor: String, project: &str) -> WebResult<Context> {
        match self {
            Self::IssueNote => Context::issue_reader_for(app, actor, project).await,
            Self::Snippet | Self::SnippetNote => {
                let project =
                    super::find_from(app, &actor, project, super::VISIBLE_PROJECTS).await?;
                Context::with_project(actor, project)
            }
            _ => Context::reader_for(app, actor, project).await,
        }
    }

    fn select(self) -> String {
        format!(
            "SELECT w.id,w.{key} AS target,w.name,w.username,w.created_at,u.api_id AS user_id
            FROM {table} w JOIN accounts u ON u.username=w.username",
            key = self.key(),
            table = self.table()
        )
    }
    async fn visible(
        self,
        conn: &mut sqlx::PgConnection,
        ctx: &Context,
        path: &Target,
    ) -> WebResult<i64> {
        let query = match self {
            Self::Snippet | Self::SnippetNote => {
                return super::snippets::award_target(
                    conn, &ctx.actor, ctx.project.api_id, path.iid, path.note,
                ).await;
            }
            Self::Issue => "SELECT id FROM forge_readable_issues($1,$2) WHERE iid=$3",
            Self::IssueNote => "SELECT n.id FROM forge_readable_issues($1,$2) i
                JOIN issue_notes n ON n.issue_id=i.id WHERE i.iid=$3 AND n.id=$4
                AND (NOT n.internal OR forge_can_read_internal_issue_notes($1,$2))",
            Self::MergeRequest => "SELECT r.api_id FROM reviews r JOIN forge_readable_projects($1) p ON p.id=r.project_id
                WHERE r.project_id=$2 AND r.iid=$3",
            Self::ReviewNote => "SELECT c.id FROM review_comments c JOIN reviews r ON r.id=c.review_id
                JOIN forge_readable_projects($1) p ON p.id=r.project_id
                WHERE r.project_id=$2 AND r.iid=$3 AND c.id=$4
                  AND forge_merge_requests_available(p.id,$1)",
        };
        let mut read = sqlx::query_scalar(query)
            .bind(&ctx.actor)
            .bind(ctx.project.id)
            .bind(path.iid);
        if matches!(self, Self::IssueNote | Self::ReviewNote) {
            read = read.bind(path.note);
        }
        read.fetch_optional(conn)
            .await
            .map_err(internal)?
            .ok_or_else(missing)
    }
    async fn award(self, conn: &mut sqlx::PgConnection, target: i64, id: i64) -> WebResult<Award> {
        sqlx::query_as(&format!(
            "{} WHERE w.{}=$1 AND w.id=$2",
            self.select(),
            self.key()
        ))
        .bind(target)
        .bind(id)
        .fetch_optional(conn)
        .await
        .map_err(internal)?
        .ok_or_else(missing)
    }
}

pub(super) fn routes() -> Router<App> {
    let mut router = Router::new();
    for (segment, kind) in [
        ("issues/{iid}", Kind::Issue),
        ("issues/{iid}/notes/{note}", Kind::IssueNote),
        ("merge_requests/{iid}", Kind::MergeRequest),
        ("merge_requests/{iid}/notes/{note}", Kind::ReviewNote),
        ("snippets/{iid}", Kind::Snippet),
        ("snippets/{iid}/notes/{note}", Kind::SnippetNote),
    ] {
        let root = format!("/projects/{{project}}/{segment}/award_emoji");
        router = router
            .route(&root, get(list).post(create).layer(Extension(kind)))
            .route(
                &format!("{root}/{{award}}"),
                get(detail).delete(remove).layer(Extension(kind)),
            );
    }
    router
}

#[derive(sqlx::FromRow)]
struct Award {
    id: i64,
    target: i64,
    name: String,
    username: String,
    user_id: i64,
    created_at: DateTime<Utc>,
}

impl Award {
    fn json(&self, app: &App, kind: Kind) -> Value {
        json!({"id":self.id,"name":self.name,"user":profiles::basic(app,self.user_id,&self.username),
            "created_at":self.created_at,"updated_at":self.created_at,"awardable_id":self.target,
            "awardable_type":kind.name(),"url":Value::Null})
    }
}

async fn list(
    State(app): State<App>,
    Extension(kind): Extension<Kind>,
    headers: HeaderMap,
    Path(path): Path<Target>,
    OriginalUri(uri): OriginalUri,
    Query(paging): Query<Pagination>,
) -> WebResult<Response> {
    let actor = super::viewer(&app, &headers).await?;
    let ctx = kind.context(&app, actor, &path.project).await?;
    let page = paging.validate()?;
    let mut tx = super::issues::snapshot(&app.db).await?;
    let target = kind.visible(&mut tx, &ctx, &path).await?;
    let total: i64 = sqlx::query_scalar(&format!(
        "SELECT count(*) FROM {} WHERE {}=$1",
        kind.table(),
        kind.key()
    ))
    .bind(target)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    let rows: Vec<Award> = sqlx::query_as(&format!(
        "{} WHERE w.{}=$1 ORDER BY w.id LIMIT $2 OFFSET $3",
        kind.select(),
        kind.key()
    ))
    .bind(target)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    page.response(
        &app.origin,
        &uri,
        rows.iter().map(|w| w.json(&app, kind)).collect(),
        total as u64,
    )
}

async fn detail(
    State(app): State<App>,
    Extension(kind): Extension<Kind>,
    headers: HeaderMap,
    Path(path): Path<Target>,
) -> WebResult<Json<Value>> {
    let actor = super::viewer(&app, &headers).await?;
    let ctx = kind.context(&app, actor, &path.project).await?;
    let mut tx = super::issues::snapshot(&app.db).await?;
    let target = kind.visible(&mut tx, &ctx, &path).await?;
    let id = path.award.ok_or_else(missing)?;
    let row = kind.award(&mut tx, target, id).await?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(row.json(&app, kind)))
}

#[derive(Deserialize)]
struct NewAward {
    name: String,
}

#[derive(Deserialize)]
struct EmojiCatalog {
    glyphs: std::collections::HashMap<String, String>,
    aliases: std::collections::HashMap<String, String>,
}
static EMOJI: std::sync::LazyLock<EmojiCatalog> = std::sync::LazyLock::new(|| {
    serde_json::from_str(include_str!("../../web/review-assets/emoji.json"))
        .expect("checked-in CE emoji catalog")
});

pub(super) fn canonical_name(input: &str) -> Option<&str> {
    let name = EMOJI.aliases.get(input).map_or(input, String::as_str);
    EMOJI.glyphs.contains_key(name).then_some(name)
}

pub(super) struct WorkItemAward {
    pub(super) name: String,
    pub(super) user_id: i64,
    pub(super) username: String,
    pub(super) display_name: String,
}

pub(super) async fn toggle_work_item(
    app: &App,
    headers: &HeaderMap,
    issue: i64,
    name: &str,
) -> WebResult<Option<WorkItemAward>> {
    let (actor, token) = authenticated_v4(&app.db, headers).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    super::groups::lock_shared(&mut tx).await?;
    let project: Uuid = sqlx::query_scalar(
        "SELECT i.project_id FROM forge_issues i WHERE i.id=$2 AND EXISTS(
             SELECT FROM forge_readable_issues($1,i.project_id) visible WHERE visible.id=i.id)",
    )
    .bind(&actor)
    .bind(issue)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    super::lifecycle::writable(&mut tx, project).await?;
    // Share the issue row lock with REST writers, including changes to confidential issues.
    sqlx::query("SELECT FROM forge_issues WHERE id=$1 AND project_id=$2 FOR UPDATE")
        .bind(issue)
        .bind(project)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    lock_token(&mut tx, &actor, &token).await?;
    let (user_id, display_name): (i64, String) = sqlx::query_as(
        "SELECT api_id,coalesce(display_name,username) FROM accounts WHERE username=$1
         AND EXISTS(SELECT FROM forge_readable_issues($1,$2) visible WHERE visible.id=$3)",
    )
    .bind(&actor)
    .bind(project)
    .bind(issue)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    let name = canonical_name(name).ok_or(WebError(
        StatusCode::UNPROCESSABLE_ENTITY,
        "Name is not a valid emoji",
    ))?;
    let removed =
        sqlx::query("DELETE FROM issue_awards WHERE issue_id=$1 AND username=$2 AND name=$3")
            .bind(issue)
            .bind(&actor)
            .bind(name)
            .execute(&mut *tx)
            .await
            .map_err(internal)?
            .rows_affected()
            != 0;
    let award = if removed {
        None
    } else {
        insert_award(&mut tx, Kind::Issue, issue, &actor, name)
            .await?
            .ok_or(WebError(
                StatusCode::UNPROCESSABLE_ENTITY,
                "This item has the maximum number of emoji reactions.",
            ))?;
        Some(WorkItemAward {
            name: name.to_owned(),
            user_id,
            username: actor,
            display_name,
        })
    };
    tx.commit().await.map_err(internal)?;
    Ok(award)
}

async fn write_scope(
    app: &App,
    headers: &HeaderMap,
    path: &Target,
    kind: Kind,
) -> WebResult<(sqlx::Transaction<'static, sqlx::Postgres>, String, i64)> {
    let (actor, token) = authenticated_v4(&app.db, headers).await?;
    let ctx = kind.context(app, actor.clone(), &path.project).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    super::groups::lock_shared(&mut tx).await?;
    super::lifecycle::writable(&mut tx, ctx.project.id).await?;
    if matches!(kind, Kind::IssueNote | Kind::Snippet | Kind::SnippetNote) {
        // Keep project visibility and feature settings stable through the recheck.
        sqlx::query("SELECT FROM forge_projects WHERE id=$1 FOR SHARE")
            .bind(ctx.project.id)
            .fetch_optional(&mut *tx)
            .await
            .map_err(internal)?
            .ok_or_else(missing)?;
    }
    // Serialize the per-user and distinct-name limits with reactions on this target.
    match kind {
        Kind::Issue | Kind::IssueNote => {
            sqlx::query("SELECT FROM forge_issues WHERE project_id=$1 AND iid=$2 FOR UPDATE")
                .bind(ctx.project.id)
        }
        Kind::MergeRequest | Kind::ReviewNote => {
            sqlx::query("SELECT FROM reviews WHERE project_id=$1 AND iid=$2 FOR UPDATE")
                .bind(ctx.project.id)
        }
        Kind::Snippet | Kind::SnippetNote => {
            sqlx::query("SELECT FROM snippets WHERE project_id=$1 AND id=$2 FOR UPDATE")
                .bind(ctx.project.api_id)
        }
    }
    .bind(path.iid)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    lock_token(&mut tx, &actor, &token).await?;
    let target = kind.visible(&mut tx, &ctx, path).await?;
    let notes = match kind {
        Kind::IssueNote => Some("issue_notes"),
        Kind::ReviewNote => Some("review_comments"),
        Kind::SnippetNote => Some("snippet_notes"),
        _ => None,
    };
    if let Some(notes) = notes {
        sqlx::query(&format!("SELECT FROM {notes} WHERE id=$1 FOR SHARE"))
            .bind(target)
            .fetch_optional(&mut *tx)
            .await
            .map_err(internal)?
            .ok_or_else(missing)?;
    }
    Ok((tx, actor, target))
}

async fn create(
    State(app): State<App>,
    Extension(kind): Extension<Kind>,
    headers: HeaderMap,
    Path(path): Path<Target>,
    Input(input): Input<NewAward>,
) -> WebResult<Response> {
    let (mut tx, actor, target) = write_scope(&app, &headers, &path, kind).await?;
    let name = canonical_name(&input.name).ok_or_else(missing)?;
    let id = insert_award(&mut tx, kind, target, &actor, name)
        .await?
        .ok_or_else(missing)?;
    let row = kind.award(&mut tx, target, id).await?;
    tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, Json(row.json(&app, kind))).into_response())
}

async fn insert_award(
    db: &mut sqlx::PgConnection,
    kind: Kind,
    target: i64,
    actor: &str,
    name: &str,
) -> WebResult<Option<i64>> {
    let (user_count, name_count, existing): (i64, i64, bool) = sqlx::query_as(&format!(
        "SELECT count(*) FILTER (WHERE username=$2),count(DISTINCT name),coalesce(bool_or(name=$3),false)
        FROM {} WHERE {}=$1",kind.table(),kind.key()
    )).bind(target).bind(actor).bind(name).fetch_one(&mut *db).await.map_err(internal)?;
    if user_count >= 30 || (!existing && name_count >= 50) {
        return Ok(None);
    }
    sqlx::query_scalar(&format!(
        "INSERT INTO {}({},username,name) VALUES($1,$2,$3)
        ON CONFLICT DO NOTHING RETURNING id",
        kind.table(),
        kind.key()
    ))
    .bind(target)
    .bind(actor)
    .bind(name)
    .fetch_optional(db)
    .await
    .map_err(internal)
}

async fn remove(
    State(app): State<App>,
    Extension(kind): Extension<Kind>,
    headers: HeaderMap,
    Path(path): Path<Target>,
) -> WebResult<StatusCode> {
    let (mut tx, actor, target) = write_scope(&app, &headers, &path, kind).await?;
    let id = path.award.ok_or_else(missing)?;
    let row = kind.award(&mut tx, target, id).await?;
    if row.username != actor {
        return Err(WebError(
            StatusCode::UNAUTHORIZED,
            "Only the author can remove this reaction",
        ));
    }
    sqlx::query(&format!(
        "DELETE FROM {} WHERE {}=$1 AND id=$2",
        kind.table(),
        kind.key()
    ))
    .bind(target)
    .bind(id)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}
