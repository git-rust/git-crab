use super::{Comment, Create, Thread, resolve, save};
use crate::{
    App,
    access::{WebError, WebResult, authenticated_v4, internal, lock_token, missing},
    repository::{LIST_LIMIT, Repo},
    v4::{
        Pagination, discussions::Discussion, groups, input::Input, issues, lifecycle,
        readable_repository,
    },
};
use axum::{
    Json,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::Response,
};
use futures_util::TryStreamExt;
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{PgConnection, Postgres, Transaction};

impl Comment {
    fn note(&self, app: &App, project: i64, sha: &str) -> Value {
        json!({
            "id":self.id, "type":self.thread_id.as_ref().map(|_| "DiscussionNote"),
            "body":self.body, "author":crate::v4::profiles::basic(app,self.author_id,&self.author),
            "created_at":self.created_at, "updated_at":self.updated_at.unwrap_or(self.created_at),
            "noteable_type":"Commit", "noteable_id":null, "noteable_iid":null,
            "project_id":project, "commit_id":sha, "system":false, "resolvable":false,
            "internal":false, "confidential":false, "imported":false,
        })
    }
}

async fn groups(
    db: &mut PgConnection,
    app: &App,
    repo: &Repo,
    project: i64,
    sha: &str,
    ids: &[String],
) -> WebResult<Vec<Discussion>> {
    let mut rows = sqlx::query_as::<_, Comment>(
        "SELECT n.*,a.api_id AS author_id FROM commit_comment_details n
         JOIN accounts a ON a.username=n.author
         WHERE n.project_id=$1 AND n.commit_sha=$2 AND n.discussion_id=ANY($3)
         ORDER BY array_position($3,n.discussion_id),n.id",
    )
    .bind(repo.id)
    .bind(sha)
    .bind(ids)
    .fetch(db);
    let mut out: Vec<Discussion> = Vec::new();
    let mut used = 0;
    while let Some(row) = rows.try_next().await.map_err(internal)? {
        let note = row.note(app, project, sha);
        used += serde_json::to_vec(&note).map_err(internal)?.len();
        if used > LIST_LIMIT as usize {
            return Err(crate::v4::json::limit());
        }
        if out.last().is_none_or(|group| group.id != row.discussion_id) {
            out.push(Discussion {
                id: row.discussion_id,
                individual_note: row.thread_id.is_none(),
                resolvable: false,
                resolved: None,
                notes: Vec::new(),
            });
        }
        out.last_mut().unwrap().notes.push(note);
    }
    Ok(out)
}

pub(in crate::v4) async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((id, reference)): Path<(String, String)>,
    Query(paging): Query<Pagination>,
) -> WebResult<Response> {
    let page = paging.validate()?;
    let (project, repo) = readable_repository(&app, &headers, &id).await?;
    let sha = resolve(&repo, &reference).await?;
    let mut tx = issues::snapshot(&app.db).await?;
    // A commit holds at most 5,000 comments. Page IDs before loading note bodies.
    let ids: Vec<String> = sqlx::query_scalar(
        "SELECT discussion_id FROM commit_comment_details WHERE project_id=$1 AND commit_sha=$2
         GROUP BY discussion_id ORDER BY min(id)",
    )
    .bind(repo.id)
    .bind(&sha)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    let total = ids.len() as u64;
    let items = groups(&mut tx, &app, &repo, project.api_id, &sha, &page.slice(ids)).await?;
    tx.commit().await.map_err(internal)?;
    page.response(&app.origin, &uri, items, total)
}

pub(in crate::v4) async fn get(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, reference, thread)): Path<(String, String, String)>,
) -> WebResult<Json<Discussion>> {
    let (project, repo) = readable_repository(&app, &headers, &id).await?;
    let sha = resolve(&repo, &reference).await?;
    let mut conn = app.db.acquire().await.map_err(internal)?;
    groups(&mut conn, &app, &repo, project.api_id, &sha, &[thread])
        .await?
        .pop()
        .map(Json)
        .ok_or_else(missing)
}

#[derive(Deserialize)]
pub(in crate::v4) struct Body {
    body: String,
}

async fn context(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    reference: &str,
) -> WebResult<(i64, Repo, String)> {
    let (project, repo) = readable_repository(app, headers, id).await?;
    if repo.actor.is_empty() {
        return Err(WebError(StatusCode::UNAUTHORIZED, "Credentials required"));
    }
    let sha = resolve(&repo, reference).await?;
    Ok((project.api_id, repo, sha))
}

impl Body {
    fn comment(self) -> Create {
        Create {
            note: Some(self.body),
            path: None,
            line: None,
            line_type: None,
        }
    }
}

pub(in crate::v4) async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, reference)): Path<(String, String)>,
    Input(input): Input<Body>,
) -> WebResult<(StatusCode, Json<Discussion>)> {
    let (project, repo, sha) = context(&app, &headers, &id, &reference).await?;
    let row = save(&app, &repo, &sha, input.comment(), Thread::New).await?;
    let note = row.note(&app, project, &sha);
    Ok((
        StatusCode::CREATED,
        Json(Discussion {
            id: row.discussion_id,
            individual_note: false,
            resolvable: false,
            resolved: None,
            notes: vec![note],
        }),
    ))
}

pub(in crate::v4) async fn reply(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, reference, thread)): Path<(String, String, String)>,
    Input(input): Input<Body>,
) -> WebResult<(StatusCode, Json<Value>)> {
    let (project, repo, sha) = context(&app, &headers, &id, &reference).await?;
    let row = save(&app, &repo, &sha, input.comment(), Thread::Reply(&thread)).await?;
    Ok((StatusCode::CREATED, Json(row.note(&app, project, &sha))))
}

pub(in crate::v4) async fn notes(
    app: State<App>,
    headers: HeaderMap,
    path: Path<(String, String, String)>,
) -> WebResult<Json<Vec<Value>>> {
    let Json(thread) = get(app, headers, path).await?;
    Ok(Json(thread.notes))
}

pub(in crate::v4) async fn note(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, reference, thread, note)): Path<(String, String, String, i64)>,
) -> WebResult<Json<Value>> {
    let (project, repo) = readable_repository(&app, &headers, &id).await?;
    let sha = resolve(&repo, &reference).await?;
    let row: Comment = sqlx::query_as(
        "SELECT n.*,a.api_id AS author_id FROM commit_comment_details n
         JOIN accounts a ON a.username=n.author
         WHERE n.project_id=$1 AND n.commit_sha=$2 AND n.discussion_id=$3 AND n.id=$4",
    )
    .bind(repo.id)
    .bind(&sha)
    .bind(thread)
    .bind(note)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    Ok(Json(row.note(&app, project.api_id, &sha)))
}

async fn editable(
    app: &App,
    headers: &HeaderMap,
    repo: &Repo,
    sha: &str,
    thread: &str,
    note: i64,
) -> WebResult<(Transaction<'static, Postgres>, Comment)> {
    let (actor, token) = authenticated_v4(&app.db, headers).await?;
    if actor != repo.actor {
        return Err(missing());
    }
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock_shared(&mut tx).await?;
    lifecycle::writable(&mut tx, repo.id).await?;
    sqlx::query("SELECT FROM forge_projects WHERE id=$1 AND ready FOR SHARE")
        .bind(repo.id)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    let row: Comment = sqlx::query_as(
        "SELECT n.*,a.api_id AS author_id FROM commit_comment_details n
         JOIN accounts a ON a.username=n.author JOIN forge_readable_projects($5) p ON p.id=n.project_id
         WHERE n.project_id=$1 AND n.commit_sha=$2 AND n.discussion_id=$3 AND n.id=$4
           AND forge_repository_code_readable(p.id,$5) FOR UPDATE OF n",
    )
    .bind(repo.id)
    .bind(sha)
    .bind(thread)
    .bind(note)
    .bind(&actor)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    if row.author != actor {
        return Err(issues::forbidden());
    }
    lock_token(&mut tx, &actor, &token).await?;
    Ok((tx, row))
}

pub(in crate::v4) async fn remove(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, reference, thread, note)): Path<(String, String, String, i64)>,
) -> WebResult<StatusCode> {
    let (_, repo, sha) = context(&app, &headers, &id, &reference).await?;
    let (mut tx, row) = editable(&app, &headers, &repo, &sha, &thread, note).await?;
    sqlx::query("DELETE FROM commit_comments WHERE id=$1")
        .bind(row.id)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

pub(in crate::v4) async fn edit(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, reference, thread, note)): Path<(String, String, String, i64)>,
    Input(input): Input<Body>,
) -> WebResult<Json<Value>> {
    let (project, repo, sha) = context(&app, &headers, &id, &reference).await?;
    issues::validate_text(&input.body, 1024 * 1024, true)?;
    let (mut tx, mut row) = editable(&app, &headers, &repo, &sha, &thread, note).await?;
    if row.body != input.body {
        row.updated_at = Some(sqlx::query_scalar(
            "UPDATE commit_comments SET body=$2,updated_at=now() WHERE id=$1 RETURNING updated_at",
        ).bind(note).bind(&input.body).fetch_one(&mut *tx).await.map_err(internal)?);
        row.body = input.body;
        crate::v4::notes::webhook::commit(
            &app,
            &mut tx,
            &repo,
            &sha,
            note,
            None,
            Some(&repo.actor),
        )
        .await?;
    }
    tx.commit().await.map_err(internal)?;
    Ok(Json(row.note(&app, project, &sha)))
}
