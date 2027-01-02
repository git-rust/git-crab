use super::super::{
    issues,
    metadata::Kind,
    notifications, review_changes,
    webhooks::{self, payload},
};
use crate::{
    App,
    access::{Permission, WebError, WebResult, internal, missing},
    diff_position::Position,
    repository::Repo,
    reviews,
};
use axum::http::StatusCode;
use chrono::{DateTime, SecondsFormat, Utc};
use pulldown_cmark::{Event, Parser, Tag};
use serde_json::{Value, json};
use sqlx::{FromRow, PgConnection};
use url::Url;
use uuid::Uuid;

#[derive(FromRow)]
struct Note {
    id: i64,
    author: String,
    author_id: i64,
    body: String,
    created_at: Option<DateTime<Utc>>,
    updated_at: Option<DateTime<Utc>>,
    discussion_id: String,
    internal: bool,
    thread_id: Option<String>,
    #[sqlx(default)]
    line_code: Option<String>,
    #[sqlx(default)]
    st_diff: Option<Value>,
    position: Option<Value>,
    original_position: Option<Value>,
    resolved_at: Option<DateTime<Utc>>,
    resolved_by_id: Option<i64>,
}

pub(in crate::v4) async fn issue(
    app: &App,
    db: &mut PgConnection,
    project: Uuid,
    id: i64,
    editor: Option<&str>,
) -> WebResult<()> {
    notifications::note(db, project, Kind::Issue, id, editor).await?;
    // Classify from the saved note and parent within the note mutation transaction.
    let (iid, confidential): (i64, bool) = sqlx::query_as(
        "SELECT i.iid,n.internal OR i.confidential FROM issue_notes n
         JOIN forge_issues i ON i.id=n.issue_id WHERE n.id=$1 AND i.project_id=$2",
    )
    .bind(id)
    .bind(project)
    .fetch_one(&mut *db)
    .await
    .map_err(internal)?;
    let event = if confidential {
        "confidential_note"
    } else {
        "note"
    };
    if !webhooks::subscribed(db, project, event)
        .await
        .map_err(internal)?
    {
        return Ok(());
    }
    let project_data = payload::Project::load(db, project).await?;
    let parent = issues::webhook::note_parent(app, db, &project_data, iid).await?;
    let note: Note = sqlx::query_as(
        "SELECT n.id,n.author,a.api_id AS author_id,n.body,n.created_at,n.updated_at,
                n.discussion_id,n.internal,n.thread_id,NULL::jsonb AS position,
                NULL::jsonb AS original_position,NULL::timestamptz AS resolved_at,
                NULL::bigint AS resolved_by_id
         FROM issue_discussion_notes n JOIN accounts a ON a.username=n.author WHERE n.id=$1",
    )
    .bind(id)
    .fetch_one(&mut *db)
    .await
    .map_err(internal)?;
    emit(
        app,
        db,
        project,
        project_data.attributes(app)?,
        NoteProjection {
            event,
            target: "issue",
            parent,
        },
        note,
        editor,
    )
    .await
}

pub(crate) async fn review_created(
    app: &App,
    db: &mut PgConnection,
    repo: &Repo,
    review: Uuid,
    id: i64,
) -> WebResult<()> {
    notifications::note(db, repo.id, Kind::Review, id, None).await?;
    if !webhooks::subscribed(db, repo.id, "note")
        .await
        .map_err(internal)?
    {
        return Ok(());
    }
    review_event(app, db, repo, review, id, None).await
}

pub(in crate::v4) async fn review(
    app: &App,
    db: &mut PgConnection,
    project: Uuid,
    iid: i64,
    id: i64,
    editor: Option<&str>,
) -> WebResult<()> {
    notifications::note(db, project, Kind::Review, id, editor).await?;
    if !webhooks::subscribed(db, project, "note")
        .await
        .map_err(internal)?
    {
        return Ok(());
    }
    let review: Uuid = sqlx::query_scalar("SELECT id FROM reviews WHERE project_id=$1 AND iid=$2")
        .bind(project)
        .bind(iid)
        .fetch_one(&mut *db)
        .await
        .map_err(internal)?;
    let repo = Repo::authorized(app, String::new(), project, Permission::Read)?;
    review_event(app, db, &repo, review, id, editor).await
}

async fn review_event(
    app: &App,
    db: &mut PgConnection,
    repo: &Repo,
    review: Uuid,
    id: i64,
    editor: Option<&str>,
) -> WebResult<()> {
    let project = payload::project(app, db, repo.id).await?;
    let parent = reviews::webhook::attributes(app, db, repo, review).await?;
    let mut note: Note = sqlx::query_as(
        "SELECT n.id,n.author,a.api_id AS author_id,n.body,n.created_at,n.updated_at,
                d.discussion_id,false AS internal,n.thread_id,n.position,n.original_position,
                t.resolved_at,u.api_id AS resolved_by_id
         FROM review_comments n JOIN accounts a ON a.username=n.author
         JOIN review_comment_details d ON d.id=n.id
         LEFT JOIN review_threads t ON t.review_id=n.review_id AND t.id=n.thread_id
         LEFT JOIN accounts u ON u.username=t.resolved_by
         WHERE n.id=$1 AND n.review_id=$2",
    )
    .bind(id)
    .bind(review)
    .fetch_one(&mut *db)
    .await
    .map_err(internal)?;
    if let Some(position) = &note.position {
        note.line_code = review_line_code(repo, position).await?;
        for field in [&mut note.position, &mut note.original_position] {
            if let Some(fields) = field
                .as_mut()
                .filter(|pos| pos["position_type"] == "text")
                .and_then(Value::as_object_mut)
            {
                for key in ["old_line", "new_line", "line_range"] {
                    fields.entry(key).or_insert(Value::Null);
                }
            }
        }
    }
    emit(
        app,
        db,
        repo.id,
        project,
        NoteProjection {
            event: "note",
            target: "merge_request",
            parent,
        },
        note,
        editor,
    )
    .await
}

async fn review_line_code(repo: &Repo, value: &Value) -> WebResult<Option<String>> {
    let Ok(position) = serde_json::from_value::<Position>(value.clone()) else {
        return Ok(None);
    };
    if position.validate().is_err() {
        return Ok(None);
    }
    let (old, new) = match (position.old_line, position.new_line) {
        (Some(old), Some(new)) => (i64::from(old), i64::from(new)),
        (old, new) => {
            let Some(line) = old.or(new) else {
                return Ok(None);
            };
            let patch = match review_changes::file_patch(
                repo,
                Some(&position.base_sha),
                &position.head_sha,
                true,
            )
            .await
            {
                Ok(patch) => patch,
                Err(WebError(StatusCode::PAYLOAD_TOO_LARGE, _)) => {
                    eprintln!(
                        "Omitted webhook note line code for an oversized diff in project {}",
                        repo.id
                    );
                    return Ok(None);
                }
                Err(WebError(StatusCode::NOT_FOUND, _)) => return Ok(None),
                Err(error) => return Err(error),
            };
            let Some((old, new, _)) =
                review_changes::commit_line(&patch, &position.new_path, line, new.is_some())?
            else {
                return Ok(None);
            };
            (old, new)
        }
    };
    Ok(Some(line_code(&position.new_path, old, new)))
}

pub(in crate::v4) async fn commit(
    app: &App,
    db: &mut PgConnection,
    repo: &Repo,
    sha: &str,
    id: i64,
    diff: Option<LegacyDiff>,
    editor: Option<&str>,
) -> WebResult<()> {
    if !webhooks::subscribed(db, repo.id, "note")
        .await
        .map_err(internal)?
    {
        return Ok(());
    }
    let project = payload::project(app, db, repo.id).await?;
    let parent = payload::commit(repo, &project, sha).await?;
    let mut note: Note = sqlx::query_as(
        "SELECT n.id,n.author,a.api_id AS author_id,n.body,n.created_at,coalesce(n.updated_at,n.created_at) AS updated_at,
                n.discussion_id,false AS internal,n.thread_id,NULL::jsonb AS position,
                NULL::jsonb AS original_position,NULL::timestamptz AS resolved_at,
                NULL::bigint AS resolved_by_id
         FROM commit_comment_details n JOIN accounts a ON a.username=n.author
         WHERE n.id=$1 AND n.project_id=$2",
    )
    .bind(id)
    .bind(repo.id)
    .fetch_one(&mut *db)
    .await
    .map_err(internal)?;
    if let Some(diff) = diff {
        note.line_code = Some(diff.code);
        note.st_diff = Some(diff.file);
    }
    emit(
        app,
        db,
        repo.id,
        project,
        NoteProjection {
            event: "note",
            target: "commit",
            parent,
        },
        note,
        editor,
    )
    .await
}

pub(in crate::v4) struct LegacyDiff {
    code: String,
    file: Value,
}

impl LegacyDiff {
    pub(in crate::v4) fn new(
        path: &str,
        old: i64,
        new: i64,
        file: review_changes::Diff<'_>,
    ) -> Self {
        let code = line_code(path, old, new);
        let diff = json!({
            "diff":file.diff,"new_path":file.new_path,"old_path":file.old_path,
            "a_mode":file.a_mode,"b_mode":file.b_mode,"new_file":file.new_file,
            "renamed_file":file.renamed_file,"deleted_file":file.deleted_file,
            "too_large":false,"generated":null,"encoded_file_path":false,
        });
        Self { code, file: diff }
    }
}

fn line_code(path: &str, old: i64, new: i64) -> String {
    let digest = ring::digest::digest(&ring::digest::SHA1_FOR_LEGACY_USE_ONLY, path.as_bytes());
    let hash: String = digest
        .as_ref()
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect();
    format!("{hash}_{old}_{new}")
}

pub(in crate::v4) fn absolute_image_urls(text: &str, origin: &Url, project: i64) -> String {
    let mut result = String::new();
    let mut copied = 0;
    for (event, range) in Parser::new(text).into_offset_iter() {
        let Event::Start(Tag::Image { dest_url, .. }) = event else {
            continue;
        };
        if range.start < copied {
            continue;
        }
        if ["https://", "http://", "//"]
            .iter()
            .any(|prefix| dest_url.starts_with(*prefix))
        {
            continue;
        }
        let source = &text[range.clone()];
        if source.contains('\n') {
            continue;
        }
        let Some((title, url)) = source.strip_suffix(')').and_then(|s| s.rsplit_once("](")) else {
            continue;
        };
        result.push_str(&text[copied..range.start]);
        result.push_str(title);
        result.push_str("](");
        result.push_str(origin.as_str().trim_end_matches('/'));
        if url.trim_start_matches('/').starts_with("uploads") {
            result.push_str(&format!("/-/project/{project}"));
        }
        result.push('/');
        result.push_str(url.trim_start_matches('/'));
        result.push(')');
        copied = range.end;
    }
    result.push_str(&text[copied..]);
    result
}

struct NoteProjection {
    event: &'static str,
    target: &'static str,
    parent: Value,
}

// Only fields from GitLab's hook-data whitelist are included.
async fn emit(
    app: &App,
    db: &mut PgConnection,
    project_id: Uuid,
    project: Value,
    projection: NoteProjection,
    note: Note,
    editor: Option<&str>,
) -> WebResult<()> {
    let NoteProjection {
        event,
        target,
        parent,
    } = projection;
    let kind = match target {
        "issue" => "Issue",
        "merge_request" => "MergeRequest",
        _ => "Commit",
    };
    let updated_by = if let Some(editor) = editor {
        Some(payload::user(app, db, editor).await?["id"].clone())
    } else {
        None
    };
    let user = payload::user(app, db, &note.author).await?;
    let url = parent["url"].as_str().ok_or_else(missing)?;
    let timestamp = |value: Option<DateTime<Utc>>| {
        value.map(|time| time.to_rfc3339_opts(SecondsFormat::Millis, true))
    };
    let note_type = if note.position.is_some() {
        Some("DiffNote")
    } else if note.line_code.is_some() {
        Some("LegacyDiffNote")
    } else {
        note.thread_id.as_ref().map(|_| "DiscussionNote")
    };
    let change_position = note.position.as_ref().map(|_| {
        json!({
            "base_sha":null,"start_sha":null,"head_sha":null,"old_path":null,"new_path":null,
            "position_type":"text","old_line":null,"new_line":null,"line_range":null,
        })
    });
    let mut body = json!({
        "object_kind":"note","event_type":event,"user":user,"project_id":project["id"],
        "repository":payload::repository(&project),"project":project,
        "object_attributes":{
            "author_id":note.author_id,"change_position":change_position,
            "commit_id":if target == "commit" { &parent["id"] } else { &Value::Null },
            "created_at":timestamp(note.created_at),"discussion_id":note.discussion_id,
            "id":note.id,"internal":note.internal,"line_code":note.line_code,"note":note.body,
            "noteable_id":if target == "commit" { &Value::Null } else { &parent["id"] },
            "noteable_type":kind,"original_position":note.original_position,"position":note.position,
            "project_id":project["id"],"resolved_at":timestamp(note.resolved_at),
            "resolved_by_id":note.resolved_by_id,"resolved_by_push":null,"st_diff":note.st_diff,
            "system":false,"type":note_type,
            "updated_at":timestamp(note.updated_at),"updated_by_id":updated_by,
            "description":absolute_image_urls(&note.body, &app.origin, project["id"].as_i64().ok_or_else(missing)?),
            "url":format!("{url}#note_{}",note.id),"action":if editor.is_some() { "update" } else { "create" },
        }
    });
    body[target] = parent;
    webhooks::enqueue(db, project_id, event, &body)
        .await
        .map_err(internal)
}
