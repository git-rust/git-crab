pub(crate) mod attachments;
pub(crate) mod import;
pub(super) mod notes;
pub(crate) mod receive;
mod search;
pub(crate) mod storage;
pub(crate) mod web;

use super::{Project, READABLE_PROJECTS, bad_request, find, find_from, input::Input, viewer};
use crate::{
    App,
    access::{Permission, WebError, WebResult, authenticated_v4, internal, missing},
    repository::Repo,
};
use axum::{
    Json, Router,
    extract::{Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::get,
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use uuid::Uuid;

#[derive(Clone, Copy, Debug, Default, Deserialize, Serialize, PartialEq, Eq, sqlx::Type)]
#[serde(rename_all = "lowercase")]
#[sqlx(type_name = "text", rename_all = "lowercase")]
pub(crate) enum Level {
    Disabled,
    Private,
    #[default]
    Enabled,
}
impl Level {
    pub(crate) fn setting(level: Option<Self>, enabled: Option<bool>) -> Option<Self> {
        level.or_else(|| enabled.map(|v| if v { Self::Enabled } else { Self::Disabled }))
    }
}
pub(super) fn routes() -> Router<App> {
    Router::new()
        .merge(notes::routes())
        .route("/projects/{id}/search", get(search::find))
        .route("/projects/{id}/-/search", get(search::find))
        .route("/projects/{id}/wikis", get(list).post(create))
        .route(
            "/projects/{id}/wikis/attachments",
            get(attachment_page)
                .put(update_attachment_page)
                .delete(delete_attachment_page)
                .post(attachments::upload)
                .layer(axum::extract::DefaultBodyLimit::max(
                    attachments::LIMIT + 65536,
                )),
        )
        .route(
            "/projects/{id}/wikis/{slug}",
            get(detail).put(update).delete(remove),
        )
}

// The static upload endpoint shares its path with an ordinary page named "attachments".
async fn attachment_page(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    q: Query<View>,
) -> WebResult<Json<Value>> {
    detail(State(app), headers, Path((id, "attachments".into())), q).await
}
async fn update_attachment_page(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Input(q): Input<Edit>,
) -> WebResult<Response> {
    update(
        State(app),
        headers,
        Path((id, "attachments".into())),
        Input(q),
    )
    .await
}
async fn delete_attachment_page(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
) -> WebResult<Response> {
    remove(State(app), headers, Path((id, "attachments".into()))).await
}
pub(super) async fn access(db: &mut sqlx::PgConnection, id: Uuid, actor: &str) -> WebResult<()> {
    let allowed:bool=sqlx::query_scalar("SELECT wiki_access_level='enabled' OR (wiki_access_level='private' AND
       EXISTS(SELECT FROM project_access WHERE id=$1 AND actor=$2)) FROM forge_projects WHERE id=$1 FOR SHARE")
        .bind(id).bind(actor).fetch_optional(db).await.map_err(internal)?.ok_or_else(missing)?;
    if !allowed {
        return Err(WebError(StatusCode::FORBIDDEN, "Wiki is unavailable"));
    }
    Ok(())
}

fn wiki_repo(app: &App, actor: String, project: &Project) -> WebResult<Repo> {
    let mut repo = Repo::authorized(
        app,
        actor,
        project.id,
        Permission::from_role(&project.role)?,
    )?;
    repo.path = storage::path(&app.repos, repo.id);
    Ok(repo)
}

async fn readable_repository(
    app: &App,
    headers: &HeaderMap,
    id: &str,
) -> WebResult<(Project, Repo)> {
    let actor = viewer(app, headers).await?;
    let project = find_from(app, &actor, id, READABLE_PROJECTS).await?;
    let repo = wiki_repo(app, actor, &project)?;
    Ok((project, repo))
}

async fn writable(app: &App, headers: &HeaderMap, id: &str) -> WebResult<(Repo, [u8; 32])> {
    let (actor, digest) = authenticated_v4(&app.db, headers).await?;
    let project = find(app, &actor, id).await?;
    let repo = wiki_repo(app, actor, &project)?;
    if repo.permission < Permission::Write {
        return Err(WebError(StatusCode::FORBIDDEN, "Write access required"));
    }
    Ok((repo, digest))
}

pub(crate) async fn git_read(app: &App, id: Uuid, actor: &str) -> WebResult<()> {
    access(&mut *app.db.acquire().await.map_err(internal)?, id, actor).await?;
    let _guard = storage::locked(&app.repos, id).await?;
    let repo = Repo::for_import(id, storage::path(&app.repos, id), actor.into());
    storage::initialize(&repo).await?;
    storage::publish(&repo, storage::head(&app.db, id).await?.as_deref()).await
}

#[derive(Default, Deserialize)]
struct View {
    version: Option<String>,
    #[serde(default, deserialize_with = "super::boolean")]
    with_content: bool,
    #[serde(default, deserialize_with = "super::boolean")]
    render_html: bool,
}
#[derive(sqlx::FromRow)]
struct Page {
    file_path: String,
    page_id: i64,
    slug: String,
    title: String,
    format: String,
    content: String,
    front_matter: Value,
    removed: bool,
}
impl Page {
    fn data(&self, with_content: bool) -> Value {
        let mut row = json!({"format":self.format,"slug":self.slug,"title":self.title,"wiki_page_meta_id":self.page_id});
        if with_content {
            row["content"] = json!(self.content);
            row["encoding"] = json!("UTF-8");
            row["front_matter"] = self.front_matter.clone();
        }
        row
    }
}
const FIELDS: &str = "file_path,page_id,slug,title,format,content,front_matter,removed";
async fn page(
    db: &mut sqlx::PgConnection,
    id: Uuid,
    slug: &str,
    version: Option<i64>,
) -> WebResult<Option<Page>> {
    let sql = format!(
        "SELECT {FIELDS} FROM wiki_edits WHERE project_id=$1 AND slug=$2 AND ($3::bigint IS NULL OR seq<=$3) ORDER BY seq DESC LIMIT 1"
    );
    Ok(sqlx::query_as::<_, Page>(&sql)
        .bind(id)
        .bind(slug)
        .bind(version)
        .fetch_optional(db)
        .await
        .map_err(internal)?
        .filter(|r| !r.removed))
}
async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Query(q): Query<View>,
) -> WebResult<Json<Vec<Value>>> {
    let (_, repo) = readable_repository(&app, &headers, &id).await?;
    let mut db = app.db.acquire().await.map_err(internal)?;
    access(&mut db, repo.id, &repo.actor).await?;
    let rows = pages(&mut db, repo.id, q.with_content).await?;
    Ok(Json(rows.iter().map(|p| p.data(q.with_content)).collect()))
}

async fn pages(
    db: &mut sqlx::PgConnection,
    project: Uuid,
    with_content: bool,
) -> WebResult<Vec<Page>> {
    let sql=format!("SELECT {FIELDS} FROM (SELECT DISTINCT ON (slug) file_path,page_id,slug,title,format,
        CASE WHEN $2 THEN content ELSE '' END AS content,CASE WHEN $2 THEN front_matter ELSE jsonb_build_object('title',front_matter->'title') END AS front_matter,removed
        FROM wiki_edits WHERE project_id=$1 ORDER BY slug,seq DESC) AS current WHERE NOT removed ORDER BY slug COLLATE \"C\"");
    sqlx::query_as::<_, Page>(&sql)
        .bind(project)
        .bind(with_content)
        .fetch_all(db)
        .await
        .map_err(internal)
}
async fn detail(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, slug)): Path<(String, String)>,
    Query(q): Query<View>,
) -> WebResult<Json<Value>> {
    let (project, repo) = readable_repository(&app, &headers, &id).await?;
    let mut db = app.db.acquire().await.map_err(internal)?;
    access(&mut db, repo.id, &repo.actor).await?;
    let version = if let Some(sha) = q.version {
        Some(
            sqlx::query_scalar::<_, i64>(
                "SELECT seq FROM wiki_commits WHERE project_id=$1 AND sha=$2",
            )
            .bind(repo.id)
            .bind(sha)
            .fetch_optional(&mut *db)
            .await
            .map_err(internal)?
            .ok_or_else(missing)?,
        )
    } else {
        None
    };
    let row = if version.is_some() || !slug.contains(' ') {
        page(&mut db, repo.id, &slug, version).await?
    } else {
        // The first API edit of a literal Git filename normalizes spaces in
        // its basename. This alias follows the same page, never a later move.
        let (directory, name) = slug.split_at(slug.rfind('/').map_or(0, |i| i + 1));
        let normalized = format!(
            "{directory}{}",
            name.split_whitespace().collect::<Vec<_>>().join("-")
        );
        sqlx::query_as::<_, Page>(&format!(
            "SELECT {FIELDS} FROM wiki_edits WHERE project_id=$1 AND page_id=(
                SELECT page_id FROM wiki_edits WHERE project_id=$1 AND slug=$2
                ORDER BY seq DESC LIMIT 1)
             ORDER BY seq DESC,removed ASC LIMIT 1"
        ))
        .bind(repo.id)
        .bind(&slug)
        .fetch_optional(&mut *db)
        .await
        .map_err(internal)?
        .filter(|row| !row.removed && (row.slug == slug || row.slug == normalized))
    }
    .ok_or_else(missing)?;
    let mut result = row.data(true);
    if q.render_html {
        let base = web::path(&app, &project.owner, &project.name, None)?;
        drop(db);
        result["content"] =
            json!(web::rendered_article(&app, &project, &repo.actor, &row, &base).await?);
    }
    Ok(Json(result))
}

#[derive(Default, Deserialize)]
struct Edit {
    title: Option<String>,
    format: Option<String>,
    content: Option<String>,
    message: Option<String>,
    front_matter: Option<std::collections::BTreeMap<String, String>>,
}

fn extension(format: &str) -> WebResult<&'static str> {
    match format {
        "markdown" => Ok("md"),
        "asciidoc" => Ok("asciidoc"),
        "rdoc" => Ok("rdoc"),
        "org" => Ok("org"),
        _ => Err(bad_request("Unsupported wiki format")),
    }
}
fn title_path(input: &str, old: Option<&Page>) -> WebResult<(String, String)> {
    let absolute = input.starts_with('/');
    let trimmed = input.trim().trim_start_matches('/');
    let segments: Vec<String> = trimmed
        .split('/')
        .map(|s| s.split_whitespace().collect::<Vec<_>>().join(" "))
        .collect();
    if segments.iter().any(|s| {
        s.is_empty()
            || s.starts_with('.')
            || s.len() > 240
            || s.contains(['\\', '\0'])
            || s.chars().any(char::is_control)
    }) || trimmed.len() > 1024
    {
        return Err(bad_request("Invalid wiki title"));
    }
    let title = segments
        .last()
        .ok_or_else(|| bad_request("Missing wiki title"))?
        .replace('-', " ");
    let mut slug = segments.join("/").replace(' ', "-");
    if segments.len() == 1
        && !absolute
        && let Some((directory, _)) = old.and_then(|p| p.slug.rsplit_once('/'))
    {
        slug = format!("{directory}/{slug}");
    }
    Ok((slug, title))
}

fn content(
    text: &str,
    extra: Option<&std::collections::BTreeMap<String, String>>,
) -> WebResult<(String, Value)> {
    if text.len() > 2 * 1024 * 1024 || text.contains('\0') {
        return Err(bad_request("Invalid wiki content"));
    }
    let parsed = text
        .strip_prefix("---\n")
        .and_then(|s| s.split_once("\n---\n"));
    if let Some(extra) = extra {
        if extra.keys().any(|k| k != "title") {
            return Err(bad_request("Unsupported front matter field"));
        }
        let body = parsed.map_or(text, |(_, body)| body);
        if extra.is_empty() {
            return Ok((body.into(), json!({})));
        }
        let yaml = yaml_serde::to_string(extra).map_err(internal)?;
        return Ok((format!("---\n{yaml}---\n{body}"), json!(extra)));
    }
    let data = parsed
        .and_then(|(yaml, _)| yaml_serde::from_str::<Value>(yaml).ok())
        .filter(Value::is_object)
        .unwrap_or_else(|| json!({}));
    Ok((text.into(), data))
}
async fn record_change(
    db: &mut sqlx::PgConnection,
    project: Uuid,
    seq: i64,
    old: Option<&Page>,
    new: Option<&Page>,
    actor: Option<&str>,
) -> WebResult<()> {
    if let Some(before) = old
        && new.is_none_or(|after| after.slug != before.slug)
    {
        record(db, project, seq, before, true).await?;
    }
    if let Some(after) = new {
        record(db, project, seq, after, false).await?;
    }
    if let Some(actor) = actor {
        let (page, action) = match (old, new) {
            (None, Some(page)) => (page, "created"),
            (Some(_), Some(page)) => (page, "updated"),
            (Some(page), None) => (page, "deleted"),
            (None, None) => return Ok(()),
        };
        sqlx::query("INSERT INTO wiki_activity(seq,slug,actor,action) VALUES($1,$2,$3,$4)")
            .bind(seq)
            .bind(&page.slug)
            .bind(actor)
            .bind(action)
            .execute(db)
            .await
            .map_err(internal)?;
    }
    Ok(())
}

async fn record(
    db: &mut sqlx::PgConnection,
    project: Uuid,
    seq: i64,
    page: &Page,
    removed: bool,
) -> WebResult<()> {
    sqlx::query("INSERT INTO wiki_edits(seq,project_id,page_id,slug,title,format,content,front_matter,removed,file_path) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)")
        .bind(seq).bind(project).bind(page.page_id).bind(&page.slug).bind(&page.title).bind(&page.format)
        .bind(if removed{""}else{&page.content}).bind(&page.front_matter).bind(removed).bind(&page.file_path).execute(db).await.map_err(internal)?;
    Ok(())
}

async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Input(q): Input<Edit>,
) -> WebResult<Response> {
    mutate(&app, &headers, &id, None, Some(q)).await
}
async fn update(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, slug)): Path<(String, String)>,
    Input(q): Input<Edit>,
) -> WebResult<Response> {
    if q.title.is_none() && q.content.is_none() && q.format.is_none() {
        return Err(bad_request("Supply title, content or format"));
    }
    mutate(&app, &headers, &id, Some(&slug), Some(q)).await
}
async fn remove(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, slug)): Path<(String, String)>,
) -> WebResult<Response> {
    mutate(&app, &headers, &id, Some(&slug), None).await
}
async fn mutate(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    slug: Option<&str>,
    edit: Option<Edit>,
) -> WebResult<Response> {
    let new = change(app, headers, id, slug, edit, None).await?;
    Ok(match new {
        Some(p) => (
            if slug.is_some() {
                StatusCode::OK
            } else {
                StatusCode::CREATED
            },
            Json(p.data(true)),
        )
            .into_response(),
        None => StatusCode::NO_CONTENT.into_response(),
    })
}

async fn last_version(
    db: &mut sqlx::PgConnection,
    project: Uuid,
    slug: &str,
) -> WebResult<Option<String>> {
    sqlx::query_scalar(
        "SELECT c.sha FROM wiki_edits e JOIN wiki_commits c ON e.seq=c.seq
         WHERE e.project_id=$1 AND e.slug=$2 ORDER BY e.seq DESC LIMIT 1",
    )
    .bind(project)
    .bind(slug)
    .fetch_optional(db)
    .await
    .map_err(internal)
}

async fn change(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    slug: Option<&str>,
    edit: Option<Edit>,
    expected: Option<&str>,
) -> WebResult<Option<Page>> {
    let (repo, token) = writable(app, headers, id).await?;
    let _guard = storage::locked(&app.repos, repo.id).await?;
    let (mut tx, level) =
        crate::push_access::lease(&app.db, repo.id, &repo.actor, repo.permission).await?;
    access(&mut tx, repo.id, &repo.actor).await?;
    crate::access::lock_token(&mut tx, &repo.actor, &token).await?;
    if edit.is_none() && level < Permission::Maintain {
        return Err(super::issues::forbidden());
    }
    storage::initialize(&repo).await?;
    let parent: Option<String> = sqlx::query_scalar(
        "SELECT sha FROM wiki_commits WHERE project_id=$1 ORDER BY seq DESC LIMIT 1",
    )
    .bind(repo.id)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?;
    storage::publish(&repo, parent.as_deref()).await?;
    let old = if let Some(slug) = slug {
        if let Some(expected) = expected
            && last_version(&mut tx, repo.id, slug).await?.as_deref() != Some(expected)
        {
            return Err(WebError(
                StatusCode::CONFLICT,
                "The wiki page changed since you opened it.",
            ));
        }
        Some(
            page(&mut tx, repo.id, slug, None)
                .await?
                .ok_or_else(missing)?,
        )
    } else {
        None
    };
    let default_msg;
    let new = if let Some(input) = edit {
        let (slug, title) = if let Some(input) = input.title {
            title_path(&input, old.as_ref())?
        } else {
            let prev = old
                .as_ref()
                .ok_or_else(|| bad_request("Missing wiki title"))?;
            if prev.slug.contains(' ') {
                // CE canonicalizes a literal Git file name on the first API edit.
                title_path(&prev.title, Some(prev))?
            } else {
                (prev.slug.clone(), prev.title.clone())
            }
        };
        if old.as_ref().is_none_or(|p| p.slug != slug)
            && page(&mut tx, repo.id, &slug, None).await?.is_some()
        {
            return Err(bad_request("Wiki page already exists"));
        }
        let format = input
            .format
            .or_else(|| old.as_ref().map(|p| p.format.clone()))
            .unwrap_or_else(|| "markdown".into());
        extension(&format)?;
        let (text, front) = content(
            input
                .content
                .as_deref()
                .or_else(|| old.as_ref().map(|p| p.content.as_str()))
                .ok_or_else(|| bad_request("Missing wiki content"))?,
            input.front_matter.as_ref(),
        )?;
        let page_id = match &old {
            Some(p) => p.page_id,
            None => sqlx::query_scalar("SELECT nextval('wiki_page_ids')")
                .fetch_one(&mut *tx)
                .await
                .map_err(internal)?,
        };
        default_msg = input.message.unwrap_or_else(|| {
            format!(
                "{} {} page: {title}",
                repo.actor,
                if old.is_some() { "updated" } else { "created" }
            )
        });
        let file_path = if let Some(old) = &old
            && old.slug == slug
            && old.format == format
        {
            old.file_path.clone()
        } else {
            format!("{slug}.{}", extension(&format)?)
        };
        Some(Page {
            file_path,
            page_id,
            slug,
            title,
            format,
            content: text,
            front_matter: front,
            removed: false,
        })
    } else {
        default_msg = format!("{} deleted page: {}", repo.actor, slug.unwrap_or_default());
        None
    };
    if default_msg.trim().is_empty() || default_msg.len() > 65536 || default_msg.contains('\0') {
        return Err(bad_request("Invalid wiki commit message"));
    }
    let old_file = old.as_ref().map(|p| p.file_path.clone());
    let new_file = new.as_ref().map(|p| p.file_path.clone());
    let remove = old_file
        .as_deref()
        .filter(|p| Some(*p) != new_file.as_deref());
    let replacement = new_file
        .as_deref()
        .zip(new.as_ref().map(|p| p.content.as_bytes()));
    let rename = old
        .as_ref()
        .zip(new.as_ref())
        .filter(|(a, b)| a.slug != b.slug)
        .map(|(a, b)| (a.slug.as_str(), b.slug.as_str()));
    let sha = storage::prepare(
        &repo,
        parent.as_deref(),
        remove,
        replacement,
        &default_msg,
        rename,
    )
    .await?;
    let seq =
        sqlx::query_scalar("INSERT INTO wiki_commits(project_id,sha) VALUES($1,$2) RETURNING seq")
            .bind(repo.id)
            .bind(&sha)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
    record_change(
        &mut tx,
        repo.id,
        seq,
        old.as_ref(),
        new.as_ref(),
        Some(&repo.actor),
    )
    .await?;
    tx.commit().await.map_err(internal)?;
    storage::publish(&repo, Some(&sha)).await?;
    Ok(new)
}

/// Resolve a readable, current wiki page by slug (queries) or stable ID
/// (subscriptions). Never let a historic version grant access to a removed page.
pub(super) async fn metadata(
    app: &App,
    headers: &HeaderMap,
    project: i64,
    slug: &str,
) -> WebResult<Option<(i64, String, bool)>> {
    let (_, repo) = readable_repository(app, headers, &project.to_string()).await?;
    let mut db = app.db.acquire().await.map_err(internal)?;
    access(&mut db, repo.id, &repo.actor).await?;
    let Some(row) = page(&mut db, repo.id, slug, None).await? else {
        return Ok(None);
    };
    let subscribed=sqlx::query_scalar("SELECT EXISTS(SELECT FROM wiki_page_subscriptions WHERE project_id=$1 AND page_id=$2 AND username=$3)")
        .bind(repo.id).bind(row.page_id).bind(&repo.actor).fetch_one(&mut *db).await.map_err(internal)?;
    Ok(Some((row.page_id, row.title, subscribed)))
}

pub(super) async fn subscribe(
    app: &App,
    headers: &HeaderMap,
    id: i64,
    subscribed: bool,
) -> WebResult<String> {
    let (actor, token) = authenticated_v4(&app.db, headers).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    crate::access::lock_token(&mut tx, &actor, &token).await?;
    let (project,title):(Uuid,String)=sqlx::query_as("SELECT project_id,title FROM
        (SELECT project_id,title,removed FROM wiki_edits WHERE page_id=$1 ORDER BY seq DESC,removed ASC LIMIT 1) e
        WHERE NOT removed AND EXISTS(SELECT FROM forge_readable_projects($2) p WHERE p.id=e.project_id)")
        .bind(id).bind(&actor).fetch_optional(&mut *tx).await.map_err(internal)?.ok_or_else(missing)?;
    access(&mut tx, project, &actor).await?;
    let query = if subscribed {
        "INSERT INTO wiki_page_subscriptions(project_id,page_id,username) VALUES($1,$2,$3) ON CONFLICT DO NOTHING"
    } else {
        "DELETE FROM wiki_page_subscriptions WHERE project_id=$1 AND page_id=$2 AND username=$3"
    };
    sqlx::query(query)
        .bind(project)
        .bind(id)
        .bind(&actor)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(title)
}
