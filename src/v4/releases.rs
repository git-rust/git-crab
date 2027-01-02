mod assets;
pub(crate) mod import;
pub(super) mod web_assets;
mod webhook;
use super::{
    Pagination, Project, VISIBLE_PROJECTS, bad_request, ci_visibility::Level, find_from, issues,
    open_repository, refs, repository_for, viewer,
};
use crate::{
    App,
    access::{Permission, WebError, WebResult, authenticated_v4, internal, lock_token, missing},
    protection::tags::Policy,
    push_access,
    repository::Repo,
    reviews,
};
pub(super) use assets::{
    Fields as AssetFields, NewAssets, create_link, delete_link_by_id, update_link_by_id,
};
use axum::{
    Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Response},
    routing::get,
};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::PgConnection;
use std::{borrow::Cow, collections::HashMap, fs::File};
use uuid::Uuid;
pub(crate) use web_assets::routes as web_asset_routes;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .merge(assets::routes())
        .route("/groups/{id}/releases", get(group_list))
        .route("/projects/{id}/releases", get(list).post(create))
        .route(
            "/projects/{id}/releases/{tag}",
            get(one).put(edit).delete(remove),
        )
        .route("/projects/{id}/releases/permalink/latest", get(latest))
        .route(
            "/projects/{id}/releases/permalink/latest/assets/links",
            get(latest),
        )
        .route(
            "/projects/{id}/releases/permalink/latest/assets/links/{link}",
            get(latest),
        )
}

const FIELDS: &str = "r.id,r.api_id,r.tag_name,r.name,r.description,r.author,a.api_id AS author_id,r.created_at,r.released_at,r.commit_sha";
const FROM: &str = "FROM project_releases r LEFT JOIN accounts a ON a.username=r.author";
#[derive(sqlx::FromRow)]
struct Release {
    id: Uuid,
    api_id: i64,
    tag_name: String,
    name: String,
    description: String,
    author: Option<String>,
    author_id: Option<i64>,
    created_at: DateTime<Utc>,
    released_at: DateTime<Utc>,
    commit_sha: String,
}
#[derive(Serialize)]
struct ReleaseView<'a> {
    tag_name: &'a str,
    name: &'a str,
    description: &'a str,
    #[serde(skip_serializing_if = "Option::is_none")]
    author: Option<Value>,
    created_at: DateTime<Utc>,
    released_at: DateTime<Utc>,
    upcoming_release: bool,
    commit: &'a Value,
    #[serde(skip_serializing_if = "Option::is_none")]
    commit_path: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    tag_path: Option<String>,
    _links: Value,
    assets: Value,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    milestones: Vec<Value>,
}
impl Release {
    fn include_html(&self, project: &Project, result: &mut PublishedRelease) {
        result.data["description_html"] =
            Value::String(super::web_repository::markdown::render_with_uploads(
                &self.description,
                Some(project.api_id),
            ));
    }

    fn view(
        &self,
        app: &App,
        project: &Project,
        commits: &HashMap<String, Value>,
        related: assets::Related,
    ) -> WebResult<PublishedRelease> {
        let url = web_assets::release_url(app, project, Some(&self.tag_name))?;
        let project_path = format!("{}/{}", project.owner, project.name);
        let sources = release_sources(app, &project_path, &self.tag_name)?;
        let code_path = |kind: &str, target: &str| -> WebResult<Option<String>> {
            if !project.code_visible() {
                return Ok(None);
            }
            let url = super::web_repository::stock_shell::with_path(
                &app.origin,
                project_path.split('/').chain(["-", kind, target]),
            )?;
            Ok(Some(url.path().to_owned()))
        };
        let view = ReleaseView {
            assets: json!({"count":sources.len()+related.links.len(),"sources":sources,"links":related.links}),
            milestones: related.milestones,
            tag_name: &self.tag_name,
            name: &self.name,
            description: &self.description,
            author: self
                .author_id
                .zip(self.author.as_deref())
                .map(|(id, name)| super::profiles::basic(app, id, name)),
            created_at: self.created_at,
            released_at: self.released_at,
            upcoming_release: self.released_at > Utc::now(),
            commit: commits
                .get(&self.commit_sha)
                .ok_or_else(|| internal("release commit not found"))?,
            commit_path: code_path("commit", &self.commit_sha)?,
            tag_path: code_path("tags", &self.tag_name)?,
            _links: json!({"self":url.as_str()}),
        };
        Ok(PublishedRelease {
            id: self.id,
            data: serde_json::to_value(view).map_err(internal)?,
            paths: related.paths,
            editable: false,
        })
    }
    async fn detail(
        &self,
        app: &App,
        project: &Project,
        repo: &Repo,
        db: &mut PgConnection,
    ) -> WebResult<PublishedRelease> {
        let commits = refs::commits(repo, std::slice::from_ref(&self.commit_sha)).await?;
        let mut related = assets::related(app, project, db, std::slice::from_ref(self)).await?;
        self.view(
            app,
            project,
            &commits,
            related.remove(&self.id).unwrap_or_default(),
        )
    }
}

fn release_sources(app: &App, path: &str, tag: &str) -> WebResult<Vec<Value>> {
    super::archive::FORMATS
        .iter()
        .map(|format| {
            let url = super::archive::release_url(app, path, tag, format)?;
            Ok(json!({"format":format,"url":url.as_str()}))
        })
        .collect()
}

async fn lookup(db: &mut PgConnection, project: Uuid, tag: &str, lock: bool) -> WebResult<Release> {
    let lock = if lock { " FOR UPDATE OF r" } else { "" };
    sqlx::query_as(&format!(
        "SELECT {FIELDS} {FROM} WHERE r.project_id=$1 AND r.tag_name=$2{lock}"
    ))
    .bind(project)
    .bind(tag)
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)
}
async fn level<'c>(db: impl sqlx::PgExecutor<'c>, id: Uuid) -> WebResult<Level> {
    sqlx::query_scalar("SELECT releases_access_level FROM forge_projects WHERE id=$1")
        .bind(id)
        .fetch_optional(db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)
}

fn permits(level: Level, member: bool) -> bool {
    level == Level::Enabled || (level == Level::Private && member)
}

async fn visible_project(app: &App, headers: &HeaderMap, id: &str) -> WebResult<(String, Project)> {
    let actor = viewer(app, headers).await?;
    let project = find_from(app, &actor, id, VISIBLE_PROJECTS).await?;
    Ok((actor, project))
}

pub(super) async fn check_read(app: &App, project: &Project) -> WebResult<bool> {
    Ok(permits(
        level(&app.db, project.id).await?,
        project
            .direct_level
            .max(project.group_level)
            .is_some_and(|level| level >= 10),
    ))
}

async fn readable_project(
    app: &App,
    headers: &HeaderMap,
    id: &str,
) -> WebResult<(String, Project)> {
    let (actor, project) = visible_project(app, headers, id).await?;
    if !check_read(app, &project).await? {
        return Err(issues::forbidden());
    }
    Ok((actor, project))
}

async fn readable_release_repository(
    app: &App,
    headers: &HeaderMap,
    id: &str,
) -> WebResult<(Project, Repo)> {
    let (actor, project) = readable_project(app, headers, id).await?;
    if !project.code_visible() {
        return Err(issues::forbidden());
    }
    open_repository(app, actor, project)
}

#[derive(Deserialize)]
struct DetailQuery {
    #[serde(default, deserialize_with = "super::boolean")]
    include_html_description: bool,
}

async fn one(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, tag)): Path<(String, String)>,
    Query(query): Query<DetailQuery>,
) -> WebResult<Json<Value>> {
    let (project, repo) = readable_release_repository(&app, &headers, &id).await?;
    let mut tx = issues::snapshot(&app.db).await?;
    let release = lookup(&mut tx, project.id, &tag, false).await?;
    let mut result = release.detail(&app, &project, &repo, &mut tx).await?;
    tx.commit().await.map_err(internal)?;
    if query.include_html_description {
        release.include_html(&project, &mut result);
    }
    Ok(Json(result.data))
}

#[derive(Deserialize)]
struct LatestPath {
    id: String,
    link: Option<String>,
}

async fn latest(
    State(app): State<App>,
    headers: HeaderMap,
    Path(LatestPath { id, link }): Path<LatestPath>,
    OriginalUri(uri): OriginalUri,
) -> WebResult<Response> {
    let (project, _) = readable_release_repository(&app, &headers, &id).await?;
    let tag = latest_tag(&app.db, project.id).await?;
    let mut url = app.origin.clone();
    url.path_segments_mut()
        .map_err(|_| internal("invalid origin"))?
        .clear()
        .extend([
            "api",
            "v4",
            "projects",
            &project.api_id.to_string(),
            "releases",
            &tag,
        ]);
    if link.is_some() || uri.path().ends_with("/assets/links") {
        url.path_segments_mut()
            .map_err(|_| internal("invalid origin"))?
            .extend(["assets", "links"])
            .extend(link);
    }
    append_latest_query(&mut url, &uri);
    Ok((StatusCode::FOUND, [(header::LOCATION, url.as_str())]).into_response())
}

async fn latest_tag(db: &sqlx::PgPool, project: Uuid) -> WebResult<String> {
    sqlx::query_scalar(
        "SELECT tag_name FROM project_releases WHERE project_id=$1 ORDER BY released_at DESC,tag_name LIMIT 1",
    )
    .bind(project)
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)
}

fn forwarded_query_pairs(
    uri: &axum::http::Uri,
) -> impl Iterator<Item = (Cow<'_, str>, Cow<'_, str>)> {
    url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes()).filter(|(key, _)| {
        !matches!(
            key.as_ref(),
            "order_by" | "private_token" | "access_token" | "job_token"
        )
    })
}

fn append_latest_query(url: &mut url::Url, uri: &axum::http::Uri) {
    for (key, value) in forwarded_query_pairs(uri) {
        url.query_pairs_mut().append_pair(&key, &value);
    }
}
#[derive(Deserialize)]
struct GroupQuery {
    #[serde(flatten)]
    page: Pagination,
    sort: Option<String>,
    #[serde(default, deserialize_with = "super::boolean")]
    simple: bool,
}

#[derive(sqlx::FromRow)]
struct GroupRelease {
    project_number: i64,
    #[sqlx(flatten)]
    release: Release,
}

async fn group_list(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(id): Path<String>,
    Query(query): Query<GroupQuery>,
) -> WebResult<Response> {
    let actor = viewer(&app, &headers).await?;
    let page = query.page.validate()?;
    let direction = match query.sort.as_deref() {
        None | Some("desc") => "DESC",
        Some("asc") => "ASC",
        _ => return Err(bad_request("Use asc or desc")),
    };
    let mut tx = issues::snapshot(&app.db).await?;
    let group = super::groups::planning(&mut tx, &actor, &id).await?;
    // Apply the same restrictions as readable_release_repository before counting or paging.
    let scope = format!(
        "{FROM} JOIN forge_visible_projects($1) p ON p.id=r.project_id
        JOIN forge_projects x ON x.id=p.id WHERE forge_project_in_group(p.id,$2)
        AND forge_repository_code_readable(p.id,$1)
        AND (x.releases_access_level='enabled' OR
          (x.releases_access_level='private' AND greatest(p.direct_level,p.group_level)>=10))"
    );
    let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) {scope}"))
        .bind(&actor)
        .bind(group.id)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let rows: Vec<GroupRelease> = sqlx::query_as(&format!(
        "SELECT {FIELDS},p.api_id AS project_number {scope}
         ORDER BY r.released_at {direction},r.api_id {direction} LIMIT $3 OFFSET $4"
    ))
    .bind(&actor)
    .bind(group.id)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    let mut result = vec![Value::Null; rows.len()];
    let mut projects: HashMap<i64, Vec<(usize, Release)>> = HashMap::new();
    for (index, row) in rows.into_iter().enumerate() {
        let r = row.release;
        if query.simple {
            result[index] = json!({"name":r.name,"tag_name":r.tag_name,"description":r.description,
                "created_at":r.created_at,"released_at":r.released_at,"upcoming_release":r.released_at>Utc::now()});
        } else {
            projects
                .entry(row.project_number)
                .or_default()
                .push((index, r));
        }
    }
    // Batch Git and asset reads by repository, preserving the global release order.
    for (number, rows) in projects {
        let project =
            super::find_from_connection(&mut *tx, &actor, &number.to_string(), VISIBLE_PROJECTS)
                .await?;
        let (project, repo) = open_repository(&app, actor.clone(), project)?;
        let (indexes, releases): (Vec<_>, Vec<_>) = rows.into_iter().unzip();
        let mut related = assets::related(&app, &project, &mut tx, &releases).await?;
        let ids: Vec<_> = releases.iter().map(|r| r.commit_sha.clone()).collect();
        let commits = refs::commits(&repo, &ids).await?;
        for (index, r) in indexes.into_iter().zip(releases) {
            let view = r.view(
                &app,
                &project,
                &commits,
                related.remove(&r.id).unwrap_or_default(),
            )?;
            result[index] = view.data;
        }
    }
    tx.commit().await.map_err(internal)?;
    page.response(&app.origin, &uri, result, total as u64)
}

#[derive(Deserialize)]
struct QueryList {
    #[serde(default, deserialize_with = "super::boolean")]
    include_html_description: bool,
    #[serde(flatten)]
    page: Pagination,
    order_by: Option<String>,
    sort: Option<String>,
    updated_before: Option<DateTime<Utc>>,
    updated_after: Option<DateTime<Utc>>,
}
async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(id): Path<String>,
    Query(q): Query<QueryList>,
) -> WebResult<Response> {
    let page = q.page.validate()?;
    let field = match q.order_by.as_deref() {
        None | Some("released_at") => "r.released_at",
        Some("created_at") => "r.created_at",
        _ => return Err(bad_request("Unsupported release order")),
    };
    let dir = match q.sort.as_deref() {
        None | Some("desc") => "DESC",
        Some("asc") => "ASC",
        _ => return Err(bad_request("Use asc or desc")),
    };
    let (total, _, rows) = read_page(
        &app,
        &headers,
        &id,
        &ReleaseFilter {
            order: &format!("{field} {dir}"),
            include_html_description: q.include_html_description,
            updated_before: q.updated_before,
            updated_after: q.updated_after,
            ..Default::default()
        },
        |_| {
            let start = page.offset() as i64;
            (start, start + i64::from(page.size))
        },
    )
    .await?;
    page.response(
        &app.origin,
        &uri,
        rows.into_iter().map(|r| r.data).collect::<Vec<_>>(),
        total as u64,
    )
}

#[derive(Default)]
pub(super) struct ReleaseFilter<'a> {
    pub(super) tag: Option<String>,
    pub(super) order: &'a str,
    pub(super) updated_before: Option<DateTime<Utc>>,
    pub(super) updated_after: Option<DateTime<Utc>>,
    pub(super) edit_links: bool,
    pub(super) include_html_description: bool,
}

pub(super) struct PublishedRelease {
    pub(super) id: Uuid,
    pub(super) data: Value,
    // GraphQL exposes directAssetPath separately from the REST representation.
    pub(super) paths: HashMap<i64, String>,
    pub(super) editable: bool,
}

// REST uses offsets and CE uses cursors. Both must count and read the same snapshot.
pub(super) async fn read_page(
    app: &App,
    headers: &HeaderMap,
    path: &str,
    filter: &ReleaseFilter<'_>,
    window: impl FnOnce(i64) -> (i64, i64),
) -> WebResult<(i64, i64, Vec<PublishedRelease>)> {
    let (project, repo) = readable_release_repository(app, headers, path).await?;
    let policy = if filter.edit_links && repo.permission >= Permission::Write {
        let mut db = app.db.acquire().await.map_err(internal)?;
        if super::lifecycle::is_writable(&mut db, project.id).await? {
            Some(Policy::load(&repo.path).map_err(internal)?)
        } else {
            None
        }
    } else {
        None
    };
    let mut tx = issues::snapshot(&app.db).await?;
    const WHERE: &str = "WHERE r.project_id=$1 AND ($2::text IS NULL OR r.tag_name=$2)
        AND ($3::timestamptz IS NULL OR r.updated_at<=$3)
        AND ($4::timestamptz IS NULL OR r.updated_at>=$4)";
    let total: i64 =
        sqlx::query_scalar(&format!("SELECT count(*) FROM project_releases r {WHERE}"))
            .bind(project.id)
            .bind(&filter.tag)
            .bind(filter.updated_before)
            .bind(filter.updated_after)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
    let (start, end) = window(total);
    let releases: Vec<Release> = sqlx::query_as(&format!(
        "SELECT {FIELDS} {FROM} {WHERE} ORDER BY {},r.tag_name LIMIT $5 OFFSET $6",
        filter.order
    ))
    .bind(project.id)
    .bind(&filter.tag)
    .bind(filter.updated_before)
    .bind(filter.updated_after)
    .bind(end - start)
    .bind(start)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    let mut related = assets::related(app, &project, &mut tx, &releases).await?;
    tx.commit().await.map_err(internal)?;
    let ids: Vec<_> = releases.iter().map(|r| r.commit_sha.clone()).collect();
    let commits = refs::commits(&repo, &ids).await?;
    let mut rows = Vec::with_capacity(releases.len());
    for r in releases {
        let mut view = r.view(
            app,
            &project,
            &commits,
            related.remove(&r.id).unwrap_or_default(),
        )?;
        if filter.include_html_description {
            r.include_html(&project, &mut view);
        }
        view.editable = policy
            .as_ref()
            .is_some_and(|p| p.can_create(r.tag_name.as_bytes(), repo.permission.level()));
        rows.push(view);
    }
    Ok((total, start, rows))
}

struct Writer {
    project: Project,
    repo: Repo,
    digest: [u8; 32],
    guard: File,
}
impl Writer {
    async fn load(app: &App, headers: &HeaderMap, id: &str) -> WebResult<Self> {
        let (actor, digest) = authenticated_v4(&app.db, headers).await?;
        let (project, repo) = repository_for(app, actor, id).await?;
        if repo.permission < Permission::Write || !check_read(app, &project).await? {
            return Err(issues::forbidden());
        }
        let guard = File::open(&repo.path).map_err(internal)?;
        guard
            .try_lock_shared()
            .map_err(|_| WebError(StatusCode::CONFLICT, "Repository is busy; retry"))?;
        Ok(Self {
            project,
            repo,
            digest,
            guard,
        })
    }
    async fn lock_write(&self, db: &mut PgConnection) -> WebResult<Permission> {
        let level =
            push_access::lock_level(db, self.repo.id, &self.repo.actor, self.repo.permission)
                .await?;
        lock_token(db, &self.repo.actor, &self.digest).await?;
        Ok(level)
    }

    fn allows_tag(&self, tag: &str, level: Permission) -> WebResult<bool> {
        Ok(Policy::load(&self.repo.path)
            .map_err(internal)?
            .can_create(tag.as_bytes(), level.level()))
    }

    async fn check_project(&self, db: &mut PgConnection) -> Result<Permission, WriteFailure> {
        let permission = self.lock_write(db).await.map_err(WriteFailure::Access)?;
        if !permits(level(&mut *db, self.repo.id).await?, true) {
            return Err(WriteFailure::Access(issues::forbidden()));
        }
        Ok(permission)
    }

    fn check_tag(&self, tag: &str, permission: Permission) -> Result<(), WriteFailure> {
        if !self.allows_tag(tag, permission)? {
            return Err(WriteFailure::ProtectedTag);
        }
        Ok(())
    }

    async fn check(&self, db: &mut PgConnection, tag: &str) -> Result<(), WriteFailure> {
        self.check_tag(tag, self.check_project(db).await?)
    }
}
#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Changes {
    pub(super) milestones: Option<Vec<String>>,
    pub(super) milestone_ids: Option<Vec<i64>>,
    pub(super) name: Option<String>,
    pub(super) description: Option<String>,
    pub(super) released_at: Option<DateTime<Utc>>,
}
impl Changes {
    fn validate(&self) -> WebResult<()> {
        if let Some(n) = &self.name {
            issues::validate_text(n, 255, true)?;
        }
        if let Some(d) = &self.description {
            issues::validate_text(d, 65536, false)?;
        }
        Ok(())
    }

    fn validate_edit(&self) -> Result<(), WriteFailure> {
        self.validate()?;
        if self.name.is_none()
            && self.description.is_none()
            && self.released_at.is_none()
            && self.milestones.is_none()
            && self.milestone_ids.is_none()
        {
            return Err(WriteFailure::Empty);
        }
        Ok(())
    }
}
#[derive(Deserialize)]
pub(super) struct NewRelease {
    pub(super) tag_name: String,
    #[serde(rename = "ref")]
    pub(super) source: Option<String>,
    pub(super) tag_message: Option<String>,
    #[serde(default)]
    pub(super) assets: NewAssets,
    #[serde(flatten)]
    pub(super) changes: Changes,
}
impl NewRelease {
    fn validate(&self) -> WebResult<()> {
        self.changes.validate()?;
        self.assets.validate()
    }
}
async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Json(input): Json<NewRelease>,
) -> WebResult<(StatusCode, Json<Value>)> {
    input.validate()?;
    let writer = Writer::load(&app, &headers, &id).await?;
    let result = create_release(&app, &writer, input)
        .await
        .map_err(WriteFailure::http)?;
    Ok((StatusCode::CREATED, Json(result.data)))
}

pub(super) async fn create_for_graphql(
    app: &App,
    headers: &HeaderMap,
    path: &str,
    input: NewRelease,
) -> Result<(Project, PublishedRelease), WriteFailure> {
    let writer = Writer::load(app, headers, path)
        .await
        .map_err(WriteFailure::Access)?;
    let _state = super::lifecycle::lock(app, writer.repo.id, false)
        .await
        .map_err(WriteFailure::Access)?;
    input.validate()?;
    let mut row = create_release(app, &writer, input).await?;
    row.editable = true;
    Ok((writer.project, row))
}

async fn create_release(
    app: &App,
    writer: &Writer,
    input: NewRelease,
) -> Result<PublishedRelease, WriteFailure> {
    let repo = &writer.repo;
    let full = refs::write::new_name(repo, "refs/tags/", &input.tag_name).await?;
    {
        let mut tx = app.db.begin().await.map_err(internal)?;
        writer.check(&mut tx, &input.tag_name).await?;
        let duplicate: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT FROM project_releases WHERE project_id=$1 AND tag_name=$2)",
        )
        .bind(repo.id)
        .bind(&input.tag_name)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
        assets::resolve_milestones(
            &mut tx,
            repo.id,
            &input.changes.milestones,
            &input.changes.milestone_ids,
        )
        .await?;
        if duplicate {
            return Err(WebError(StatusCode::CONFLICT, "Release already exists").into());
        }
        tx.commit().await.map_err(internal)?;
    }
    let existing = reviews::object(repo, &full).await?;
    let (oid, sha) = if let Some(oid) = existing {
        let sha = repo
            .output(
                &["rev-parse", "--verify", &format!("{oid}^{{commit}}")],
                128,
            )
            .await?
            .ok_or(bad_request("Release tag must point to a commit"))?;
        (
            oid,
            String::from_utf8(sha).map_err(internal)?.trim().to_owned(),
        )
    } else {
        let source = input.source.as_deref().ok_or(WriteFailure::MissingRef)?;
        let sha = refs::write::source_commit(repo, source).await?;
        let oid = if let Some(message) = input
            .tag_message
            .as_deref()
            .filter(|m| !m.trim().is_empty())
        {
            refs::write::annotated(repo, &input.tag_name, &sha, message).await?
        } else {
            sha.clone()
        };
        // Creating a user-visible tag uses the same Git hooks and live credentials as push.
        if let Err(error) =
            refs::write::publish(app, repo, writer.digest, &full, refs::write::ZERO, &oid).await
        {
            // Concurrent creation of the same tag is harmless if it names the requested object.
            if reviews::object(repo, &full).await?.as_ref() != Some(&oid) {
                return Err(error.into());
            }
        }
        (oid, sha)
    };
    let id = Uuid::new_v4();
    sqlx::query("INSERT INTO release_pin_journal(release_id,project_id) VALUES($1,$2)")
        .bind(id)
        .bind(repo.id)
        .execute(&app.db)
        .await
        .map_err(internal)?;
    let result = store_release(app, writer, &input, id, &full, &oid, &sha).await;
    if result.is_err() {
        retire_pending(app, repo, id).await;
    }
    result
}

async fn store_release(
    app: &App,
    writer: &Writer,
    input: &NewRelease,
    id: Uuid,
    full: &str,
    oid: &str,
    sha: &str,
) -> Result<PublishedRelease, WriteFailure> {
    let repo = &writer.repo;
    let mut tx = app.db.begin().await.map_err(internal)?;
    writer.check(&mut tx, &input.tag_name).await?;
    let inserted=sqlx::query("INSERT INTO project_releases(id,project_id,tag_name,name,description,author,commit_sha,released_at)
        VALUES($1,$2,$3,$4,$5,$6,$7,coalesce($8,now())) ON CONFLICT(project_id,tag_name) DO NOTHING")
        .bind(id).bind(repo.id).bind(&input.tag_name).bind(input.changes.name.as_deref().unwrap_or(&input.tag_name)).bind(input.changes.description.as_deref().unwrap_or(""))
        .bind(&repo.actor).bind(sha).bind(input.changes.released_at).execute(&mut *tx).await.map_err(internal)?;
    if inserted.rows_affected() == 0 {
        return Err(WebError(StatusCode::CONFLICT, "Release already exists").into());
    }
    super::ci_catalog::publish_release(&mut tx, repo, id, &input.tag_name, sha).await?;
    let milestones = assets::resolve_milestones(
        &mut tx,
        repo.id,
        &input.changes.milestones,
        &input.changes.milestone_ids,
    )
    .await?;
    assets::set_milestones(&mut tx, repo.id, id, milestones).await?;
    for fields in &input.assets.links {
        assets::insert(&mut tx, id, fields).await?;
    }
    let transaction = format!(
        "start\nverify {full} {oid}\ncreate refs/forge/releases/{id} {oid}\nprepare\ncommit\n"
    );
    let command = reviews::git_with_locks([writer.guard.try_clone().map_err(internal)?]);
    if !reviews::run_ref_transaction(repo, &transaction, command).await? {
        return Err(WebError(StatusCode::CONFLICT, "Tag changed during release creation").into());
    }
    sqlx::query("DELETE FROM release_pin_journal WHERE release_id=$1")
        .bind(id)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    let release = lookup(&mut tx, repo.id, &input.tag_name, false).await?;
    let result = release.detail(app, &writer.project, repo, &mut tx).await?;
    webhook::emit(
        app,
        &mut tx,
        repo,
        &release,
        "create",
        Some(&result.data["commit"]),
    )
    .await?;
    tx.commit().await.map_err(internal)?;
    Ok(result)
}
async fn edit(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, tag)): Path<(String, String)>,
    Json(changes): Json<Changes>,
) -> WebResult<Json<Value>> {
    changes.validate_edit().map_err(WriteFailure::http)?;
    let writer = Writer::load(&app, &headers, &id).await?;
    edit_release(&app, &writer, &tag, changes)
        .await
        .map(|row| Json(row.data))
        .map_err(WriteFailure::http)
}

pub(super) enum WriteFailure {
    Access(WebError),
    ProtectedTag,
    MissingRef,
    MissingTag,
    MissingRelease,
    Empty,
    Other(WebError),
}

impl WriteFailure {
    fn http(self) -> WebError {
        match self {
            Self::Access(error) | Self::Other(error) => error,
            Self::ProtectedTag => WebError(StatusCode::FORBIDDEN, "Protected tag access required"),
            Self::MissingRef => WebError(
                StatusCode::UNPROCESSABLE_ENTITY,
                "A ref is required to create a release tag",
            ),
            Self::MissingTag | Self::MissingRelease => missing(),
            Self::Empty => bad_request("Supply release fields to edit"),
        }
    }

    pub(super) fn graphql_message(self, protected_tag: &'static str) -> WebResult<&'static str> {
        match self {
            Self::Access(error) => Err(error),
            Self::ProtectedTag => Ok(protected_tag),
            Self::MissingRef => Ok("Ref is not specified"),
            Self::MissingTag => Ok("Tag does not exist"),
            Self::MissingRelease => Ok("Release does not exist"),
            Self::Empty => Ok("params is empty"),
            Self::Other(error) if error.0.is_client_error() => Ok(error.1),
            Self::Other(error) => Err(error),
        }
    }
}

impl From<WebError> for WriteFailure {
    fn from(error: WebError) -> Self {
        Self::Other(error)
    }
}

async fn lock_release(
    db: &mut PgConnection,
    project: Uuid,
    tag: &str,
) -> Result<Release, WriteFailure> {
    lookup(db, project, tag, true).await.map_err(|error| {
        if error.0 == StatusCode::NOT_FOUND {
            WriteFailure::MissingRelease
        } else {
            error.into()
        }
    })
}

pub(super) async fn edit_for_graphql(
    app: &App,
    headers: &HeaderMap,
    path: &str,
    tag: &str,
    changes: Changes,
) -> Result<(Project, PublishedRelease), WriteFailure> {
    let writer = Writer::load(app, headers, path)
        .await
        .map_err(WriteFailure::Access)?;
    let _state = super::lifecycle::lock(app, writer.repo.id, false)
        .await
        .map_err(WriteFailure::Access)?;
    changes.validate_edit()?;
    let mut row = edit_release(app, &writer, tag, changes).await?;
    row.editable = true;
    Ok((writer.project, row))
}

async fn edit_release(
    app: &App,
    writer: &Writer,
    tag: &str,
    changes: Changes,
) -> Result<PublishedRelease, WriteFailure> {
    let mut tx = app.db.begin().await.map_err(internal)?;
    writer.check(&mut tx, tag).await?;
    let full = format!("refs/tags/{tag}");
    let oid = reviews::object(&writer.repo, &full)
        .await?
        .ok_or(WriteFailure::MissingTag)?;
    let release = lock_release(&mut tx, writer.repo.id, tag).await?;
    let _tag = crate::review_sources::guard_refs(&writer.repo.path, &[(&full, Some(&oid))]).await?;
    let milestones = assets::resolve_milestones(
        &mut tx,
        writer.repo.id,
        &changes.milestones,
        &changes.milestone_ids,
    )
    .await?;
    assets::set_milestones(&mut tx, writer.repo.id, release.id, milestones).await?;
    sqlx::query("UPDATE project_releases SET name=coalesce($2,name),description=coalesce($3,description),released_at=coalesce($4,released_at),updated_at=now() WHERE id=$1")
        .bind(release.id).bind(changes.name).bind(changes.description).bind(changes.released_at).execute(&mut *tx).await.map_err(internal)?;
    let saved = lookup(&mut tx, writer.repo.id, tag, false).await?;
    let result = saved
        .detail(app, &writer.project, &writer.repo, &mut tx)
        .await?;
    webhook::emit(
        app,
        &mut tx,
        &writer.repo,
        &saved,
        "update",
        Some(&result.data["commit"]),
    )
    .await?;
    tx.commit().await.map_err(internal)?;
    Ok(result)
}
async fn remove(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, tag)): Path<(String, String)>,
) -> WebResult<Json<Value>> {
    let (_, row) = remove_release(&app, &headers, &id, &tag, DeleteApi::Rest)
        .await
        .map_err(WriteFailure::http)?;
    Ok(Json(row.data))
}

pub(super) enum DeleteApi {
    Rest,
    Graphql,
}

pub(super) async fn remove_release(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    tag: &str,
    api: DeleteApi,
) -> Result<(Project, PublishedRelease), WriteFailure> {
    let writer = Writer::load(app, headers, id)
        .await
        .map_err(WriteFailure::Access)?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    let permission = writer.check_project(&mut tx).await?;
    // GraphQL reports a missing release even when its tag remains protected.
    // REST checks the tag first and keeps returning 403 in that case.
    let release = match api {
        DeleteApi::Graphql => {
            let release = lock_release(&mut tx, writer.repo.id, tag).await?;
            writer.check_tag(tag, permission)?;
            release
        }
        DeleteApi::Rest => {
            writer.check_tag(tag, permission)?;
            lock_release(&mut tx, writer.repo.id, tag).await?
        }
    };
    sqlx::query("INSERT INTO release_pin_journal(release_id,project_id) VALUES($1,$2)")
        .bind(release.id)
        .bind(writer.repo.id)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    sqlx::query("DELETE FROM project_releases WHERE id=$1")
        .bind(release.id)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    // Keep the release identity, but omit links removed by the cascade.
    let response = release
        .detail(app, &writer.project, &writer.repo, &mut tx)
        .await?;
    webhook::emit(
        app,
        &mut tx,
        &writer.repo,
        &release,
        "delete",
        Some(&response.data["commit"]),
    )
    .await?;
    tx.commit().await.map_err(internal)?;
    retire_pending(app, &writer.repo, release.id).await;
    Ok((writer.project, response))
}

// The caller holds the exclusive repository lock and has recorded the tag
// deletion receipt in this transaction. A later release must survive replay.
pub(crate) async fn remove_for_deleted_tag(
    app: &App,
    tx: &mut PgConnection,
    repo: &Repo,
    tag: &str,
    deleted_at: DateTime<Utc>,
) -> anyhow::Result<Option<Uuid>> {
    let Some(release) = sqlx::query_as::<_, Release>(&format!(
        "SELECT {FIELDS} {FROM} WHERE r.project_id=$1 AND r.tag_name=$2 AND r.created_at<=$3
         FOR UPDATE OF r",
    ))
    .bind(repo.id)
    .bind(tag)
    .bind(deleted_at)
    .fetch_optional(&mut *tx)
    .await?
    else {
        return Ok(None);
    };
    sqlx::query("DELETE FROM project_releases WHERE id=$1")
        .bind(release.id)
        .execute(&mut *tx)
        .await?;
    sqlx::query("INSERT INTO release_pin_journal(release_id,project_id) VALUES($1,$2)")
        .bind(release.id)
        .bind(repo.id)
        .execute(&mut *tx)
        .await?;
    webhook::emit(app, tx, repo, &release, "delete", None)
        .await
        .map_err(|error| anyhow::anyhow!("create release webhook: {}", error.1))?;
    Ok(Some(release.id))
}

async fn discard(repo: &Repo, id: Uuid) -> WebResult<()> {
    let name = format!("refs/forge/releases/{id}");
    if let Some(oid) = reviews::object(repo, &name).await?
        && !reviews::ref_transaction(
            repo,
            &format!("start\ndelete {name} {oid}\nprepare\ncommit\n"),
        )
        .await?
    {
        return Err(internal("could not retire unused release reference"));
    }
    Ok(())
}
// The SQL journal covers the interval between PostgreSQL and Git commits. A release
// ID is unique across retries, so cleanup can never remove another release's pin.
async fn finish(db: &sqlx::PgPool, repo: &Repo, id: Uuid) -> WebResult<()> {
    let mut tx = db.begin().await.map_err(internal)?;
    let pending =
        sqlx::query("SELECT release_id FROM release_pin_journal WHERE release_id=$1 FOR UPDATE")
            .bind(id)
            .fetch_optional(&mut *tx)
            .await
            .map_err(internal)?;
    if pending.is_some() {
        discard(repo, id).await?;
        sqlx::query("DELETE FROM release_pin_journal WHERE release_id=$1")
            .bind(id)
            .execute(&mut *tx)
            .await
            .map_err(internal)?;
    }
    tx.commit().await.map_err(internal)
}
pub(crate) async fn retire_pending(app: &App, repo: &Repo, id: Uuid) {
    if let Err(e) = finish(&app.db, repo, id).await {
        eprintln!("Release {id}: pin cleanup deferred: {}", e.1);
    }
}
pub(crate) async fn recover(app: &App) -> anyhow::Result<()> {
    let rows: Vec<(Uuid,String,Uuid)> = sqlx::query_as(
        "SELECT p.id,p.owner,j.release_id FROM release_pin_journal j JOIN forge_projects p ON p.id=j.project_id ORDER BY p.id")
        .fetch_all(&app.db).await?;
    let mut previous = None;
    for (project, owner, id) in rows {
        let repo = Repo::for_import(project, app.repos.join(format!("{project}.git")), owner);
        if previous != Some(project) {
            // Fence children that inherited a shared flock from a previous server.
            let path = repo.path.clone();
            tokio::task::spawn_blocking(move || File::open(path)?.lock()).await??;
            previous = Some(project);
        }
        finish(&app.db, &repo, id)
            .await
            .map_err(|e| anyhow::anyhow!("{}", e.1))?;
    }
    Ok(())
}
