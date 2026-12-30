pub(super) mod threads;
use super::{
    Pagination, bad_request, input::Input, issues, lifecycle, profiles, readable_repository,
    review_changes, tree,
};
use crate::{
    App,
    access::{WebError, WebResult, internal, missing},
    repository::Repo,
};
use axum::{
    Json,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{Value, json};

#[derive(sqlx::FromRow)]
struct Comment {
    id: i64,
    body: String,
    path: Option<String>,
    line: Option<i32>,
    line_type: Option<String>,
    author: String,
    author_id: i64,
    created_at: DateTime<Utc>,
    updated_at: Option<DateTime<Utc>>,
    thread_id: Option<String>,
    discussion_id: String,
}

impl Comment {
    fn json(self, app: &App) -> Value {
        json!({
            "note":self.body, "path":self.path, "line":self.line, "line_type":self.line_type,
            "author":profiles::basic(app,self.author_id,&self.author), "created_at":self.created_at,
        })
    }
}

struct CommentPosition<'a> {
    path: &'a str,
    line: i32,
    line_type: &'a str,
    diff: super::notes::webhook::LegacyDiff,
}

async fn resolve(repo: &Repo, reference: &str) -> WebResult<String> {
    match tree::resolve(repo, Some(reference)).await {
        Err(err) if err.0 == StatusCode::NOT_FOUND && (7..40).contains(&reference.len()) => {
            super::web_repository::resolve_sha(repo, reference).await
        }
        resolved => resolved,
    }
}

pub(super) async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((project, reference)): Path<(String, String)>,
    Query(paging): Query<Pagination>,
) -> WebResult<Response> {
    let page = paging.validate()?;
    let (_, repo) = super::readable_commit_repository(&app, &headers, &project).await?;
    let sha = resolve(&repo, &reference)
        .await
        .map_err(|error| super::not_found_as(error, "404 Commit Not Found"))?;
    let mut tx = issues::snapshot(&app.db).await?;
    let total: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM commit_comments WHERE project_id=$1 AND commit_sha=$2",
    )
    .bind(repo.id)
    .bind(&sha)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    let items: Vec<Comment> = sqlx::query_as(
        "SELECT n.*,a.api_id AS author_id
         FROM commit_comment_details n JOIN accounts a ON a.username=n.author
         WHERE n.project_id=$1 AND n.commit_sha=$2 ORDER BY n.created_at,n.id LIMIT $3 OFFSET $4",
    )
    .bind(repo.id)
    .bind(&sha)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    let uri = super::repository_page_uri(&uri, &project, Some(&reference), &[])?;
    page.response(
        &app.origin,
        &uri,
        items.into_iter().map(|n| n.json(&app)).collect(),
        total as u64,
    )
}

#[derive(Deserialize)]
pub(super) struct Create {
    note: Option<String>,
    path: Option<String>,
    line: Option<Value>,
    line_type: Option<String>,
}

impl Create {
    async fn position<'a>(
        &'a self,
        repo: &Repo,
        sha: &str,
    ) -> WebResult<Option<CommentPosition<'a>>> {
        let Some(path) = self.path.as_deref() else {
            return Ok(None);
        };
        let number = self
            .line
            .as_ref()
            .ok_or_else(|| bad_request("line is missing"))?;
        let line = number
            .as_i64()
            .or_else(|| number.as_str()?.parse::<i64>().ok())
            .ok_or_else(|| bad_request("line is invalid"))?;
        let kind = self
            .line_type
            .as_deref()
            .filter(|kind| matches!(*kind, "old" | "new"))
            .ok_or_else(|| bad_request("line_type must be old or new"))?;
        let Some(line) = i32::try_from(line).ok().filter(|line| *line > 0) else {
            return Ok(None);
        };
        let parent = review_changes::first_parent(repo, sha).await?;
        let bytes = review_changes::file_patch(repo, parent.as_deref(), sha, true).await?;
        Ok(
            review_changes::commit_line(&bytes, path, line, kind == "new")?.map(
                |(old, new, file)| CommentPosition {
                    path,
                    line,
                    line_type: kind,
                    diff: super::notes::webhook::LegacyDiff::new(path, old, new, file),
                },
            ),
        )
    }
}

pub(super) async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Path((project, reference)): Path<(String, String)>,
    input: Result<Input<Create>, Response>,
) -> WebResult<(StatusCode, Json<Value>)> {
    let (_, repo) = readable_repository(&app, &headers, &project).await?;
    if repo.actor.is_empty() {
        return Err(WebError(StatusCode::UNAUTHORIZED, "Credentials required"));
    }
    let Input(input) = input.map_err(|_| bad_request("Invalid comment parameters"))?;
    let sha = resolve(&repo, &reference).await?;
    let comment = save(&app, &repo, &sha, input, Thread::Flat).await?;
    Ok((StatusCode::CREATED, Json(comment.json(&app))))
}

enum Thread<'a> {
    Flat,
    New,
    Reply(&'a str),
}

async fn save(
    app: &App,
    repo: &Repo,
    sha: &str,
    input: Create,
    thread: Thread<'_>,
) -> WebResult<Comment> {
    let note = input
        .note
        .as_deref()
        .ok_or_else(|| bad_request("note is missing"))?;
    issues::validate_text(note, 1024 * 1024, true)?;
    let position = input.position(repo, sha).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    lifecycle::writable(&mut tx, repo.id).await?;
    // Serialize the size check for this commit across independent HTTP workers.
    sqlx::query("SELECT pg_advisory_xact_lock(hashtextextended(jsonb_build_array($1::uuid,$2::text)::text,923))")
        .bind(repo.id).bind(sha).execute(&mut *tx).await.map_err(internal)?;
    let full: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM commit_comments WHERE project_id=$1 AND commit_sha=$2 OFFSET 4999)"
    ).bind(repo.id).bind(sha).fetch_one(&mut *tx).await.map_err(internal)?;
    if full {
        return Err(bad_request("Maximum number of comments exceeded"));
    }
    let reply = match thread {
        Thread::Reply(id) => Some(id),
        _ => None,
    };
    let id: Option<i64> = sqlx::query_scalar(
        "INSERT INTO commit_comments(project_id,commit_sha,author,body,path,line,line_type,thread_id)
         SELECT p.id,$2,$3,$4,$5,$6,$7,CASE WHEN $8 THEN coalesce($9,forge_discussion_id()) END
         FROM forge_readable_projects($3) p WHERE p.id=$1 AND ($9::text IS NULL OR EXISTS(
             SELECT FROM commit_comments WHERE project_id=$1 AND commit_sha=$2 AND thread_id=$9))
         RETURNING id",
    )
    .bind(repo.id)
    .bind(sha)
    .bind(&repo.actor)
    .bind(note)
    .bind(position.as_ref().map(|position| position.path))
    .bind(position.as_ref().map(|position| position.line))
    .bind(position.as_ref().map(|position| position.line_type))
    .bind(!matches!(thread,Thread::Flat))
    .bind(reply)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?;
    let comment: Comment = sqlx::query_as(
        "SELECT n.*,a.api_id AS author_id FROM commit_comment_details n
         JOIN accounts a ON a.username=n.author WHERE n.id=$1",
    )
    .bind(id.ok_or_else(missing)?)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    super::notes::webhook::commit(
        app,
        &mut tx,
        repo,
        sha,
        comment.id,
        position.map(|position| position.diff),
        None,
    )
    .await?;
    tx.commit().await.map_err(internal)?;
    Ok(comment)
}

impl Comment {
    fn discussion(self, app: &App, repo: &Repo, sha: &str, base: &str) -> Value {
        let discussion = self
            .thread_id
            .clone()
            .unwrap_or_else(|| self.id.to_string());
        let position = self.line.map(|line| {
            json!({
                "position_type":"text","base_sha":base,"head_sha":sha,"start_sha":base,
                "old_path":self.path,"new_path":self.path,
                "old_line":(self.line_type.as_deref()==Some("old")).then_some(line),
                "new_line":(self.line_type.as_deref()==Some("new")).then_some(line),
            })
        });
        let url = repo
            .project_url
            .as_ref()
            .map(|root| format!("{root}/-/commit/{sha}#note_{}", self.id));
        let note = json!({
            "id":self.id,"discussion_id":discussion,"author":profiles::basic(app,self.author_id,&self.author),
            "created_at":self.created_at,"updated_at":self.updated_at.unwrap_or(self.created_at),"note":self.body,
            "note_html":super::web_repository::markdown::render(&self.body),"noteable_note_url":url,
            "noteable_id":sha,"noteable_type":"Commit","position":position,"current_user":{"can_edit":false,"can_award_emoji":false,"can_delete":false},
            "system":false,"award_emoji":[],"resolvable":false
        });
        json!({"id":discussion,"reply_id":discussion,"individual_note":self.thread_id.is_none(),"expanded":true,
            "diff_discussion":position.is_some(),"position":position,"notes":[note],"resolvable":false})
    }
}

pub(super) async fn discussions(app: &App, repo: &Repo, sha: &str) -> WebResult<Response> {
    let rows: Vec<Comment> = sqlx::query_as(
        "SELECT n.*,a.api_id AS author_id
        FROM commit_comment_details n JOIN accounts a ON a.username=n.author
        WHERE n.project_id=$1 AND n.commit_sha=$2
        ORDER BY min(n.id) OVER (PARTITION BY n.discussion_id),n.id LIMIT 5000",
    )
    .bind(repo.id)
    .bind(sha)
    .fetch_all(&app.db)
    .await
    .map_err(internal)?;
    let base = review_changes::first_parent(repo, sha)
        .await?
        .unwrap_or_else(|| "0".repeat(40));
    let mut discussions: Vec<Value> = Vec::new();
    for row in rows {
        let mut discussion = row.discussion(app, repo, sha, &base);
        if let Some(last) = discussions.last_mut()
            && last["id"] == discussion["id"]
        {
            last["notes"]
                .as_array_mut()
                .unwrap()
                .push(discussion["notes"][0].take());
        } else {
            discussions.push(discussion);
        }
    }
    Ok(Json(json!({"discussions":discussions})).into_response())
}

pub(crate) async fn post(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, name, _, tail)): Path<(String, String, String, String)>,
    Json(body): Json<Value>,
) -> WebResult<Json<Value>> {
    let id = tail.strip_suffix("/discussions").ok_or_else(missing)?;
    let (_, repo) = readable_repository(&app, &headers, &format!("{owner}/{name}")).await?;
    if repo.actor.is_empty() {
        return Err(WebError(StatusCode::UNAUTHORIZED, "Credentials required"));
    }
    let sha = super::web_repository::resolve_sha(&repo, id).await?;
    let position = &body["note"]["position"];
    let side = if position["new_line"].is_null() {
        "old"
    } else {
        "new"
    };
    let input = Create {
        note: body["note"]["note"].as_str().map(str::to_string),
        path: position[format!("{side}_path")]
            .as_str()
            .map(str::to_string),
        line: Some(position[format!("{side}_line")].clone()),
        line_type: Some(side.into()),
    };
    let comment = save(&app, &repo, &sha, input, Thread::Flat).await?;
    let base = review_changes::first_parent(&repo, &sha)
        .await?
        .unwrap_or_else(|| "0".repeat(40));
    Ok(Json(
        json!({"discussion":comment.discussion(&app,&repo,&sha,&base)}),
    ))
}
