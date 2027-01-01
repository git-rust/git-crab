use super::{
    App, HeaderMap, Json, OriginalUri, Path, Project, Query, Release, Router, State, StatusCode,
    Uuid, Value, WebError, WebResult, Writer, append_latest_query, bad_request, get, internal,
    issues, json, latest_tag, lookup, missing, readable_project, readable_release_repository,
};
use crate::v4::{Pagination, milestones, present};
use axum::{
    http::header,
    response::{IntoResponse, Response},
};
use futures_util::TryStreamExt;
use serde::{Deserialize, Serialize};
use sqlx::{PgConnection, Postgres, Transaction};
use std::collections::{HashMap, HashSet};
use url::Url;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route(
            "/projects/{id}/releases/{tag}/assets/links",
            get(list).post(create),
        )
        .route(
            "/projects/{id}/releases/{tag}/assets/links/{link}",
            get(one).put(edit).delete(delete),
        )
        .route(
            "/projects/{id}/releases/{tag}/downloads/{*file}",
            get(download),
        )
        .route(
            "/projects/{id}/releases/permalink/latest/downloads/{*file}",
            get(latest_download),
        )
}
#[derive(sqlx::FromRow)]
struct Link {
    id: i64,
    release_id: Uuid,
    name: String,
    url: String,
    link_type: String,
    filepath: Option<String>,
}
const COLUMNS: &str = "id,release_id,name,url,link_type,filepath";
/// The content of a link, read back to compare it with an imported release.
#[derive(Deserialize)]
pub(super) struct StoredLink {
    pub(super) name: String,
    url: String,
    link_type: String,
    filepath: Option<String>,
}
impl Link {
    // REST exposes the resolved URL. GraphQL also returns the stored path.
    fn published(
        self,
        app: &App,
        project: &Project,
        tag: &str,
    ) -> WebResult<(Value, Option<String>)> {
        Ok((self.json(app, project, tag)?, self.filepath))
    }

    fn json(&self, app: &App, project: &Project, tag: &str) -> WebResult<Value> {
        let direct = if let Some(path) = &self.filepath {
            super::web_assets::download_url(app, project, tag, path)?.to_string()
        } else {
            self.url.clone()
        };
        Ok(
            json!({"id":self.id,"name":self.name,"url":self.url,"link_type":self.link_type,
            "direct_asset_url":direct}),
        )
    }
}
fn api_download_url(app: &App, project: &Project, tag: &str, file: &str) -> WebResult<Url> {
    let mut url = app.origin.clone();
    url.path_segments_mut()
        .map_err(|_| internal("invalid public origin"))?
        .clear()
        .extend([
            "api",
            "v4",
            "projects",
            &project.api_id.to_string(),
            "releases",
            tag,
            "downloads",
        ])
        .extend(file.trim_start_matches('/').split('/'));
    Ok(url)
}
#[derive(Default, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(in crate::v4) struct Fields {
    name: Option<String>,
    url: Option<String>,
    link_type: Option<String>,
    #[serde(default, alias = "filepath", deserialize_with = "present")]
    direct_asset_path: Option<Option<String>>,
}
pub(super) fn valid_path(path: &str) -> bool {
    path.len() <= 128
        && path.starts_with('/')
        && path[1..].split('/').all(|s| {
            !s.is_empty()
                && s != "."
                && s != ".."
                && s.bytes()
                    .all(|c| c.is_ascii_alphanumeric() || b".-_".contains(&c))
        })
}
impl Fields {
    pub(in crate::v4) fn new_link(
        name: String,
        url: String,
        link_type: Option<String>,
        direct_asset_path: Option<String>,
    ) -> Self {
        Self {
            name: Some(name),
            url: Some(url),
            link_type,
            direct_asset_path: direct_asset_path.map(Some),
        }
    }

    pub(in crate::v4) fn changes(
        name: Option<String>,
        url: Option<String>,
        link_type: Option<String>,
        direct_asset_path: Option<Option<String>>,
    ) -> Self {
        Self {
            name,
            url,
            link_type,
            direct_asset_path,
        }
    }

    /// Whether `insert` would store exactly this link.
    pub(super) fn matches(&self, stored: &StoredLink) -> bool {
        self.name.as_ref() == Some(&stored.name)
            && self.url.as_ref() == Some(&stored.url)
            && self.link_type.as_deref().unwrap_or("other") == stored.link_type
            && self.direct_asset_path.as_ref().and_then(Option::as_ref) == stored.filepath.as_ref()
    }

    fn is_empty(&self) -> bool {
        self.name.is_none()
            && self.url.is_none()
            && self.link_type.is_none()
            && self.direct_asset_path.is_none()
    }

    fn validate(&self, create: bool) -> WebResult<()> {
        if create && (self.name.is_none() || self.url.is_none()) {
            return Err(bad_request("Asset name and URL are required"));
        }
        if !create && self.is_empty() {
            return Err(bad_request("Supply asset fields to edit"));
        }
        if let Some(name) = &self.name {
            issues::validate_text(name, 255, true)?;
        }
        if let Some(value) = &self.url {
            let url = Url::parse(value).map_err(|_| bad_request("Invalid asset URL"))?;
            if value.len() > 2048
                || value.chars().any(|v| v.is_control() || v.is_whitespace())
                || value.contains('\\')
                || !matches!(url.scheme(), "https" | "http" | "ftp")
                || url.host().is_none()
                || !url.username().is_empty()
                || url.password().is_some()
            {
                return Err(bad_request(
                    "Expected an HTTP, HTTPS or FTP URL without credentials",
                ));
            }
        }
        if self
            .link_type
            .as_deref()
            .is_some_and(|s| !matches!(s, "other" | "image" | "runbook" | "package"))
        {
            return Err(bad_request("Unknown release link type"));
        }
        if self
            .direct_asset_path
            .as_ref()
            .and_then(Option::as_ref)
            .is_some_and(|p| !valid_path(p))
        {
            return Err(bad_request("Invalid direct asset path"));
        }
        Ok(())
    }
}
#[derive(Default, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(in crate::v4) struct NewAssets {
    #[serde(default)]
    pub(in crate::v4) links: Vec<Fields>,
}
impl NewAssets {
    pub(super) fn named(&self) -> impl Iterator<Item = (&str, &Fields)> {
        self.links
            .iter()
            .filter_map(|link| Some((link.name.as_deref()?, link)))
    }

    pub(super) fn validate(&self) -> WebResult<()> {
        let (mut names, mut urls, mut paths) = (HashSet::new(), HashSet::new(), HashSet::new());
        for fields in &self.links {
            fields.validate(true)?;
            if !names.insert(&fields.name)
                || !urls.insert(&fields.url)
                || fields
                    .direct_asset_path
                    .as_ref()
                    .and_then(Option::as_ref)
                    .is_some_and(|p| !paths.insert(p))
            {
                return Err(bad_request(
                    "Release asset names, URLs and direct paths must be unique",
                ));
            }
        }
        Ok(())
    }
}
fn db_error(e: sqlx::Error) -> WebError {
    if e.as_database_error()
        .is_some_and(|e| e.is_unique_violation())
    {
        bad_request("Release asset name, URL or path already exists")
    } else {
        internal(e)
    }
}
pub(super) async fn insert(db: &mut PgConnection, id: Uuid, fields: &Fields) -> WebResult<i64> {
    sqlx::query_scalar("INSERT INTO release_links(release_id,name,url,link_type,filepath) VALUES($1,$2,$3,coalesce($4,'other'),$5) RETURNING id")
        .bind(id).bind(&fields.name).bind(&fields.url).bind(&fields.link_type).bind(fields.direct_asset_path.as_ref().and_then(Option::as_ref))
        .fetch_one(db).await.map_err(db_error)
}
async fn lookup_link(db: &mut PgConnection, release: Uuid, id: i64) -> WebResult<Link> {
    sqlx::query_as(&format!(
        "SELECT {COLUMNS} FROM release_links WHERE release_id=$1 AND id=$2"
    ))
    .bind(release)
    .bind(id)
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)
}
#[derive(Default)]
pub(super) struct Related {
    pub(super) links: Vec<Value>,
    pub(super) paths: HashMap<i64, String>,
    pub(super) milestones: Vec<Value>,
}
pub(super) async fn related(
    app: &App,
    project: &Project,
    db: &mut PgConnection,
    rows: &[Release],
) -> WebResult<HashMap<Uuid, Related>> {
    let ids: Vec<_> = rows.iter().map(|r| r.id).collect();
    let tags: HashMap<_, _> = rows.iter().map(|r| (r.id, &r.tag_name)).collect();
    let mut result: HashMap<Uuid, Related> = HashMap::new();
    let mut size = 0usize;
    let statement = format!(
        "SELECT {COLUMNS} FROM release_links WHERE release_id=ANY($1) ORDER BY release_id,id DESC"
    );
    let mut links = sqlx::query_as::<_, Link>(&statement)
        .bind(&ids)
        .fetch(&mut *db);
    while let Some(link) = links.try_next().await.map_err(internal)? {
        size += 128
            + link.name.len()
            + 2 * link.url.len()
            + link.filepath.as_ref().map_or(0, String::len);
        if size > crate::repository::LIST_LIMIT as usize {
            return Err(crate::v4::json::limit());
        }
        let related = result.entry(link.release_id).or_default();
        related
            .links
            .push(link.json(app, project, tags[&link.release_id])?);
        if let Some(path) = link.filepath {
            related.paths.insert(link.id, path);
        }
    }
    drop(links);
    let mut ms=sqlx::query_as::<_,(Uuid,Value)>("SELECT rm.release_id,m.data FROM release_milestones rm JOIN milestone_details m ON m.id=rm.milestone_id WHERE rm.release_id=ANY($1)
        AND forge_planning_scope(rm.project_id,m.project_id,m.group_id) ORDER BY m.data->>'due_date',m.id")
        .bind(&ids).fetch(&mut *db);
    while let Some((id, value)) = ms.try_next().await.map_err(internal)? {
        size += value.to_string().len();
        if size > crate::repository::LIST_LIMIT as usize {
            return Err(crate::v4::json::limit());
        }
        result
            .entry(id)
            .or_default()
            .milestones
            .push(milestones::body(app, project, value));
    }
    Ok(result)
}
pub(super) async fn resolve_milestones(
    db: &mut PgConnection,
    project: Uuid,
    titles: &Option<Vec<String>>,
    ids: &Option<Vec<i64>>,
) -> WebResult<Option<Vec<i64>>> {
    if titles.is_none() && ids.is_none() {
        return Ok(None);
    }
    let titles = titles.as_deref().unwrap_or(&[]);
    let ids = ids.as_deref().unwrap_or(&[]);
    let found:Vec<(i64,String)>=sqlx::query_as("SELECT id,title FROM project_milestones WHERE project_id=$1 AND (title=ANY($2) OR id=ANY($3)) ORDER BY id FOR KEY SHARE")
        .bind(project).bind(titles).bind(ids).fetch_all(db).await.map_err(internal)?;
    let by_id: HashSet<_> = found.iter().map(|v| v.0).collect();
    let by_title: HashSet<_> = found.iter().map(|v| v.1.as_str()).collect();
    if !titles.iter().all(|v| by_title.contains(v.as_str()))
        || !ids.iter().all(|i| by_id.contains(i))
    {
        return Err(bad_request("Unknown project milestone"));
    }
    Ok(Some(found.into_iter().map(|v| v.0).collect()))
}
pub(super) async fn set_milestones(
    db: &mut PgConnection,
    project: Uuid,
    release: Uuid,
    ids: Option<Vec<i64>>,
) -> WebResult<()> {
    if let Some(ids) = ids {
        sqlx::query("DELETE FROM release_milestones WHERE release_id=$1")
            .bind(release)
            .execute(&mut *db)
            .await
            .map_err(internal)?;
        sqlx::query("INSERT INTO release_milestones(project_id,release_id,milestone_id) SELECT $1,$2,unnest($3::bigint[])")
            .bind(project).bind(release).bind(ids).execute(db).await.map_err(internal)?;
    }
    Ok(())
}
async fn writing(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    tag: &str,
) -> WebResult<(Writer, Release, Transaction<'static, Postgres>)> {
    let writer = Writer::load(app, headers, id).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    writer
        .check(&mut tx, tag)
        .await
        .map_err(super::WriteFailure::http)?;
    let release = lookup(&mut tx, writer.repo.id, tag, true).await?;
    Ok((writer, release, tx))
}
async fn touch(db: &mut PgConnection, id: Uuid) -> WebResult<()> {
    sqlx::query("UPDATE project_releases SET updated_at=now() WHERE id=$1")
        .bind(id)
        .execute(db)
        .await
        .map_err(internal)?;
    Ok(())
}
async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, tag)): Path<(String, String)>,
    OriginalUri(uri): OriginalUri,
    Query(q): Query<Pagination>,
) -> WebResult<Response> {
    let page = q.validate()?;
    let (_, project) = readable_project(&app, &headers, &id).await?;
    let mut tx = issues::snapshot(&app.db).await?;
    let release = lookup(&mut tx, project.id, &tag, false).await?;
    let total: i64 = sqlx::query_scalar("SELECT count(*) FROM release_links WHERE release_id=$1")
        .bind(release.id)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let links:Vec<Link>=sqlx::query_as(&format!("SELECT {COLUMNS} FROM release_links WHERE release_id=$1 ORDER BY id DESC LIMIT $2 OFFSET $3"))
        .bind(release.id).bind(i64::from(page.size)).bind(page.offset() as i64).fetch_all(&mut *tx).await.map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    page.response(
        &app.origin,
        &uri,
        links
            .iter()
            .map(|l| l.json(&app, &project, &tag))
            .collect::<WebResult<Vec<_>>>()?,
        total as u64,
    )
}
async fn one(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, tag, key)): Path<(String, String, i64)>,
) -> WebResult<Json<Value>> {
    let (_, project) = readable_project(&app, &headers, &id).await?;
    let mut db = app.db.acquire().await.map_err(internal)?;
    let release = lookup(&mut db, project.id, &tag, false).await?;
    Ok(Json(
        lookup_link(&mut db, release.id, key)
            .await?
            .json(&app, &project, &tag)?,
    ))
}
async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, tag)): Path<(String, String)>,
    Json(fields): Json<Fields>,
) -> WebResult<(StatusCode, Json<Value>)> {
    Ok((
        StatusCode::CREATED,
        Json(create_link(&app, &headers, &id, &tag, fields).await?.0),
    ))
}

pub(in crate::v4) async fn create_link(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    tag: &str,
    fields: Fields,
) -> WebResult<(Value, Option<String>)> {
    let (writer, release, mut tx) = writing(app, headers, id, tag).await?;
    fields.validate(true)?;
    let key = insert(&mut tx, release.id, &fields).await?;
    touch(&mut tx, release.id).await?;
    let data = lookup_link(&mut tx, release.id, key)
        .await?
        .published(app, &writer.project, tag)?;
    tx.commit().await.map_err(internal)?;
    Ok(data)
}
async fn edit(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, tag, key)): Path<(String, String, i64)>,
    Json(f): Json<Fields>,
) -> WebResult<Json<Value>> {
    Ok(Json(edit_link(&app, &headers, &id, &tag, key, f).await?.0))
}

pub(in crate::v4) async fn update_link_by_id(
    app: &App,
    headers: &HeaderMap,
    key: i64,
    fields: Option<Fields>,
) -> WebResult<(Value, Option<String>)> {
    let (project, tag) = link_location(app, key).await?;
    let id = project.to_string();
    if let Some(fields) = fields.filter(|f| !f.is_empty()) {
        return edit_link(app, headers, &id, &tag, key, fields).await;
    }

    // ID-only GraphQL updates return the current link without touching
    // the release. Use the same authorization and tag checks as a write.
    let (writer, release, mut tx) = writing(app, headers, &id, &tag).await?;
    let link = lookup_link(&mut tx, release.id, key).await?;
    let data = link.published(app, &writer.project, &tag)?;
    tx.commit().await.map_err(internal)?;
    Ok(data)
}

async fn edit_link(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    tag: &str,
    key: i64,
    f: Fields,
) -> WebResult<(Value, Option<String>)> {
    let (writer, release, mut tx) = writing(app, headers, id, tag).await?;
    f.validate(false)?;
    let saved:Link=sqlx::query_as(&format!("UPDATE release_links SET name=coalesce($3,name),url=coalesce($4,url),link_type=coalesce($5,link_type),filepath=CASE WHEN $6 THEN $7 ELSE filepath END WHERE release_id=$1 AND id=$2 RETURNING {COLUMNS}"))
        .bind(release.id).bind(key).bind(f.name).bind(f.url).bind(f.link_type).bind(f.direct_asset_path.is_some()).bind(f.direct_asset_path.flatten()).fetch_optional(&mut *tx).await.map_err(db_error)?.ok_or_else(missing)?;
    touch(&mut tx, release.id).await?;
    let data = saved.published(app, &writer.project, tag)?;
    tx.commit().await.map_err(internal)?;
    Ok(data)
}
async fn delete(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, tag, key)): Path<(String, String, i64)>,
) -> WebResult<Json<Value>> {
    Ok(Json(delete_link(&app, &headers, &id, &tag, key).await?.0))
}

pub(in crate::v4) async fn delete_link_by_id(
    app: &App,
    headers: &HeaderMap,
    key: i64,
) -> WebResult<(Value, Option<String>)> {
    let (project, tag) = link_location(app, key).await?;
    delete_link(app, headers, &project.to_string(), &tag, key).await
}

async fn link_location(app: &App, key: i64) -> WebResult<(i64, String)> {
    sqlx::query_as(
        "SELECT p.api_id, r.tag_name FROM release_links l
         JOIN project_releases r ON r.id=l.release_id JOIN forge_projects p ON p.id=r.project_id
         WHERE l.id=$1",
    )
    .bind(key)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)
}

async fn delete_link(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    tag: &str,
    key: i64,
) -> WebResult<(Value, Option<String>)> {
    let (writer, release, mut tx) = writing(app, headers, id, tag).await?;
    let deleted: Link = sqlx::query_as(&format!(
        "DELETE FROM release_links WHERE release_id=$1 AND id=$2 RETURNING {COLUMNS}"
    ))
    .bind(release.id)
    .bind(key)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    touch(&mut tx, release.id).await?;
    let data = deleted.published(app, &writer.project, tag)?;
    tx.commit().await.map_err(internal)?;
    Ok(data)
}
async fn download(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, tag, file)): Path<(String, String, String)>,
) -> WebResult<Response> {
    let (project, _) = readable_release_repository(&app, &headers, &id).await?;
    destination(&app, &headers, project.id, &tag, &file).await
}
async fn latest_download(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((id, file)): Path<(String, String)>,
) -> WebResult<Response> {
    let (project, _) = readable_release_repository(&app, &headers, &id).await?;
    if !valid_path(&format!("/{file}")) {
        return Err(missing());
    }
    let tag = latest_tag(&app.db, project.id).await?;
    let mut target = api_download_url(&app, &project, &tag, &file)?;
    append_latest_query(&mut target, &uri);
    // Keep credentials on the incoming origin for the tagged download request.
    let location = &target[url::Position::BeforePath..];
    Ok((
        StatusCode::FOUND,
        [
            (header::LOCATION, location),
            (header::REFERRER_POLICY, "no-referrer"),
        ],
    )
        .into_response())
}
async fn destination(
    app: &App,
    headers: &HeaderMap,
    project: Uuid,
    tag: &str,
    file: &str,
) -> WebResult<Response> {
    let url = link_target(&app.db, project, tag, file).await?;
    let target = Url::parse(&url).map_err(internal)?;
    if target.origin() != app.origin.origin()
        && (headers.contains_key("private-token") || headers.contains_key("job-token"))
    {
        // Some HTTP clients resend custom token headers on cross-origin redirect.
        return Ok((
            StatusCode::MULTIPLE_CHOICES,
            [(header::REFERRER_POLICY, "no-referrer")],
            Json(json!({"url":url})),
        )
            .into_response());
    }
    Ok((
        StatusCode::FOUND,
        [
            (header::LOCATION, target.as_str()),
            (header::REFERRER_POLICY, "no-referrer"),
        ],
    )
        .into_response())
}

pub(super) async fn link_target(
    db: &sqlx::PgPool,
    project: Uuid,
    tag: &str,
    file: &str,
) -> WebResult<String> {
    sqlx::query_scalar(
        "SELECT l.url FROM release_links l JOIN project_releases r ON r.id=l.release_id
         WHERE r.project_id=$1 AND r.tag_name=$2 AND l.filepath=$3",
    )
    .bind(project)
    .bind(tag)
    .bind(format!("/{file}"))
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)
}
