mod files;
pub(super) mod graphql;
pub(crate) mod import;
mod notes;
pub(super) use notes::award_target;
mod project;
pub(crate) mod receive;
mod web;

use super::{
    Pagination, bad_request,
    files::edit::oid,
    input::{NestedInput, WriteResult},
    issues::{forbidden, snapshot, validate_text},
    profiles, require_unmodified_since, viewer,
};
use crate::{
    App,
    access::{Permission, WebError, WebResult, authenticated_v4, internal, lock_token, missing},
    projects::git,
    repository::Repo,
};
use axum::{
    Extension, Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode, Uri, header},
    response::{IntoResponse, Response},
    routing::get,
};
use chrono::{DateTime, Utc};
use files::{FileChange, Files, InitialFile, MAX_CONTENT, file_path};
use project::Scope as ProjectScope;
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::PgConnection;
use std::fs::{File, TryLockError};
use uuid::Uuid;

const MAIN: &str = "refs/heads/main";
const PREPARED: &str = "refs/forge/snippet-prepared";
pub(super) fn routes() -> Router<App> {
    Router::new()
        .route(
            "/snippets",
            get(list).layer(Extension(Scope::Own)).post(create),
        )
        .route(
            "/snippets/public",
            get(list).layer(Extension(Scope::Public)),
        )
        .route("/snippets/all", get(list).layer(Extension(Scope::All)))
        .route(
            "/snippets/{id}",
            get(show)
                .put(edit)
                .delete(remove)
                .layer(Extension(GlobalApi)),
        )
        .route("/snippets/{id}/raw", get(raw).layer(Extension(GlobalApi)))
        .route(
            "/snippets/{id}/files/{reference}/{path}/raw",
            get(raw_file).layer(Extension(GlobalApi)),
        )
        .route(
            "/projects/{project}/snippets",
            get(list_project).post(create_project),
        )
        .route(
            "/projects/{project}/snippets/{id}",
            get(show).put(edit).delete(remove),
        )
        .route("/projects/{project}/snippets/{id}/raw", get(raw))
        .route(
            "/projects/{project}/snippets/{id}/user_agent_detail",
            get(user_agent_detail),
        )
        .merge(notes::routes())
        .route(
            "/projects/{project}/snippets/{id}/files/{reference}/{path}/raw",
            get(raw_file),
        )
}

pub(super) async fn can_create(db: &mut PgConnection, id: Uuid) -> WebResult<bool> {
    let enabled: bool = sqlx::query_scalar(
        "SELECT snippets_access_level <> 'disabled' FROM forge_projects WHERE id=$1",
    )
    .bind(id)
    .fetch_one(&mut *db)
    .await
    .map_err(internal)?;
    Ok(enabled && super::lifecycle::is_writable(db, id).await?)
}

pub(crate) fn web_routes() -> Router<App> {
    Router::new()
        .route("/snippets/{id}/raw", get(raw))
        .route("/-/snippets/{id}/raw", get(raw))
        .route("/-/snippets/{id}/raw/{reference}/{*path}", get(raw_file))
        .route("/{owner}/{project}/-/snippets/{id}/raw", get(raw))
        .route(
            "/{owner}/{project}/-/snippets/{id}/raw/{reference}/{*path}",
            get(raw_file),
        )
        .route(
            "/snippets/{id}/raw/{reference}/{*path}",
            get(legacy_raw_file),
        )
        .layer(axum::middleware::from_fn(super::query_token::extract))
        .merge(web::routes())
}

#[derive(Deserialize)]
struct Route {
    id: i64,
    owner: Option<String>,
    project: Option<String>,
    reference: Option<String>,
    path: Option<String>,
}
impl Route {
    fn project_path(&self) -> Option<String> {
        self.project.as_ref().map(|name| match &self.owner {
            Some(owner) => format!("{owner}/{name}"),
            None => name.clone(),
        })
    }
}

#[derive(Clone, Copy)]
struct GlobalApi;

#[derive(Clone, Copy, PartialEq, Eq)]
enum LookupScope<'a> {
    Personal,
    GlobalApi,
    Project(&'a str),
}

impl<'a> LookupScope<'a> {
    fn for_route(project: Option<&'a str>, global: bool) -> Self {
        match (global, project) {
            (true, _) => Self::GlobalApi,
            (false, Some(project)) => Self::Project(project),
            (false, None) => Self::Personal,
        }
    }

    async fn project(
        self,
        db: &mut PgConnection,
        actor: &str,
        id: i64,
    ) -> WebResult<Option<ProjectScope>> {
        match self {
            Self::Personal => Ok(None),
            Self::Project(project) => ProjectScope::load(db, actor, Some(project)).await,
            Self::GlobalApi => {
                let number: Option<i64> = sqlx::query_scalar(
                    "SELECT project_id FROM snippets WHERE id=$1 AND project_id IS NOT NULL",
                )
                .bind(id)
                .fetch_optional(&mut *db)
                .await
                .map_err(internal)?;
                match number {
                    Some(number) => ProjectScope::load(db, actor, Some(&number.to_string()))
                        .await
                        .map_err(|error| {
                            if error.0 == StatusCode::FORBIDDEN {
                                missing()
                            } else {
                                error
                            }
                        }),
                    None => Ok(None),
                }
            }
        }
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Access {
    Read,
    Edit,
    Remove,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Create {
    title: String,
    description: Option<String>,
    visibility: Option<String>,
    files: Option<Vec<InitialFile>>,
    file_name: Option<String>,
    content: Option<String>,
}

#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct Edit {
    title: Option<String>,
    description: Option<String>,
    visibility: Option<String>,
    files: Option<Vec<FileChange>>,
    file_name: Option<String>,
    content: Option<String>,
}

#[derive(sqlx::FromRow)]
struct Snippet {
    id: i64,
    repo_id: Uuid,
    owner: String,
    author_id: i64,
    title: String,
    description: Option<String>,
    visibility: String,
    file_paths: Vec<String>,
    head: String,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
}

#[derive(sqlx::FromRow)]
struct ListedSnippet {
    author_name: String,
    #[sqlx(flatten)]
    snippet: Snippet,
    project_api_id: Option<i64>,
    project_path: Option<String>,
    project_id: Option<Uuid>,
    project_level: Option<i32>,
}

impl Snippet {
    fn json(&self, app: &App, project: Option<(i64, &str)>) -> WebResult<Value> {
        let project_path = project.map(|(_, path)| path);
        let url = snippet_url(app, project_path, self.id)?;
        let git = http_git_url(app, project_path, self.id)?;
        let files = self
            .file_paths
            .iter()
            .map(|path| {
                Ok(json!({"path": path,"raw_url": raw_url(app,project_path,self.id,"main",path)?.as_str()}))
            })
            .collect::<WebResult<Vec<Value>>>()?;
        Ok(json!({
            "id": self.id, "title": self.title, "description": self.description,
            "visibility": self.visibility, "author": profiles::basic(app, self.author_id, &self.owner),
            "project_id": project.map(|(id, _)| id), "created_at": self.created_at, "updated_at": self.updated_at,
            "file_name": self.file_paths.first(), "web_url": url.as_str(),
            "raw_url": format!("{url}/raw"), "http_url_to_repo": git.as_str(),
            "ssh_url_to_repo": ssh_git_url(app,project_path,self.id), "files": files,
            "imported": false, "imported_from": "none"
        }))
    }
}

fn ssh_git_url(app: &App, project: Option<&str>, id: i64) -> Option<String> {
    let ssh = app.ssh_info.as_ref()?;
    let host = app.origin.host()?;
    let prefix = project.map_or_else(String::new, |path| format!("{path}/"));
    Some(format!(
        "ssh://git@{host}:{}/{prefix}snippets/{id}.git",
        ssh.port
    ))
}

fn snippet_url(app: &App, project: Option<&str>, id: i64) -> WebResult<url::Url> {
    let path = match project {
        Some(path) => format!("{path}/-/snippets/{id}"),
        None => format!("-/snippets/{id}"),
    };
    app.origin.join(&path).map_err(internal)
}

fn http_git_url(app: &App, project: Option<&str>, id: i64) -> WebResult<url::Url> {
    let path = match project {
        Some(path) => format!("{path}/snippets/{id}.git"),
        None => format!("snippets/{id}.git"),
    };
    app.origin.join(&path).map_err(internal)
}

fn raw_url(
    app: &App,
    project: Option<&str>,
    id: i64,
    reference: &str,
    path: &str,
) -> WebResult<url::Url> {
    let mut url = snippet_url(app, project, id)?;
    url.path_segments_mut()
        .map_err(|_| internal("invalid public origin"))?
        .extend(["raw", reference])
        .extend(path.split('/'));
    Ok(url)
}

async fn legacy_raw_file(
    State(app): State<App>,
    Path((id, reference, path)): Path<(i64, String, String)>,
) -> WebResult<Response> {
    file_path(&path)?;
    let target = raw_url(&app, None, id, &reference, &path)?;
    Ok((
        StatusCode::MOVED_PERMANENTLY,
        [(header::LOCATION, target.as_str())],
    )
        .into_response())
}

async fn load(
    db: &mut PgConnection,
    id: i64,
    actor: &str,
    project: Option<&ProjectScope>,
    access: Access,
    author_only: bool,
) -> WebResult<Snippet> {
    let snippet: Snippet = sqlx::query_as(
        "SELECT s.*, a.api_id AS author_id FROM snippets s
        JOIN accounts a ON a.username=s.owner
        WHERE s.id=$1 AND s.project_id IS NOT DISTINCT FROM $3
        AND (s.owner=$2 OR s.visibility='public' OR (s.visibility='internal' AND forge_can_read_internal($2))
            OR $4>=10 OR (s.project_id IS NULL AND EXISTS(
                SELECT FROM accounts WHERE username=$2 AND instance_admin)))",
    )
    .bind(id)
    .bind(actor)
    .bind(project.map(|project| project.api_id))
    .bind(project.map_or(0, |project| project.level))
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    authorize_change(&snippet, actor, project, access, author_only)?;
    Ok(snippet)
}

fn authorize_change(
    snippet: &Snippet,
    actor: &str,
    project: Option<&ProjectScope>,
    access: Access,
    author_only: bool,
) -> WebResult<()> {
    if access == Access::Read {
        return Ok(());
    }
    let is_author = snippet.owner == actor;
    if !is_author && (author_only || project.is_none()) {
        return Err(missing());
    }
    if let Some(project) = project
        && project.level < 40
        && !(is_author && (access == Access::Edit || project.level >= 20))
    {
        return Err(forbidden());
    }
    Ok(())
}

fn metadata(
    title: Option<&str>,
    description: Option<&str>,
    visibility: Option<&str>,
) -> WebResult<()> {
    if let Some(title) = title {
        validate_text(title, 255, true)?;
    }
    if let Some(description) = description {
        validate_text(description, 1024 * 1024, false)?;
    }
    if visibility.is_some_and(|level| !matches!(level, "private" | "internal" | "public")) {
        return Err(bad_request("Unsupported snippet visibility"));
    }
    Ok(())
}

async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    NestedInput(body): NestedInput<Create>,
) -> WebResult<(StatusCode, Json<Value>)> {
    create_in(&app, &headers, None, body).await
}

async fn create_project(
    State(app): State<App>,
    headers: HeaderMap,
    Path(project): Path<String>,
    NestedInput(body): NestedInput<Create>,
) -> WebResult<(StatusCode, Json<Value>)> {
    create_in(&app, &headers, Some(&project), body).await
}

async fn create_in(
    app: &App,
    headers: &HeaderMap,
    route: Option<&str>,
    body: Create,
) -> WebResult<(StatusCode, Json<Value>)> {
    let (actor, digest) = authenticated_v4(&app.db, headers).await?;
    if let Some(project) = ProjectScope::load(
        &mut *app.db.acquire().await.map_err(internal)?,
        &actor,
        route,
    )
    .await?
    {
        if project.level < 20 {
            return Err(forbidden());
        }
        if body.visibility.is_none() {
            return Err(bad_request("Project snippets require visibility"));
        }
    }
    metadata(
        Some(&body.title),
        body.description.as_deref(),
        body.visibility.as_deref(),
    )?;
    let files = match (body.files, body.file_name, body.content) {
        (Some(files), None, None) => files,
        (None, Some(file_path), Some(content)) => vec![InitialFile { file_path, content }],
        _ => {
            return Err(bad_request(
                "Supply snippet files or a file name and content",
            ));
        }
    };
    let files = Files::create(files)?;

    let repo_id = Uuid::new_v4();
    let mut repo = Repo::authorized(app, actor.clone(), repo_id, Permission::Manage)?;
    let staged = tempfile::Builder::new()
        .prefix(".snippet-")
        .tempdir_in(&*app.repos)
        .map_err(internal)?;
    let result = git()
        .args(["init", "--bare", "--template=", "--initial-branch=main"])
        .arg(staged.path())
        .output()
        .await
        .map_err(internal)?;
    if !result.status.success() {
        return Err(internal(String::from_utf8_lossy(&result.stderr)));
    }
    let destination = std::mem::replace(&mut repo.path, staged.path().to_owned());
    let identity = crate::commit_identity::load(&app.db, &actor)
        .await
        .map_err(internal)?;
    let (head, paths) = files.commit(&identity, &repo, None).await?;
    repo.read(&["update-ref", MAIN, &head], 128).await?;

    let mut tx = app.db.begin().await.map_err(internal)?;
    lock_token(&mut tx, &actor, &digest).await?;
    let project = project_write(&mut tx, &actor, route).await?;
    if project.as_ref().is_some_and(|project| project.level < 20) {
        return Err(forbidden());
    }
    let id = sqlx::query_scalar(
        "INSERT INTO snippets(repo_id,owner,title,description,visibility,file_paths,head,project_id)
         VALUES($1,$2,$3,$4,$5,$6,$7,$8) RETURNING id",
    )
    .bind(repo_id)
    .bind(&actor)
    .bind(body.title)
    .bind(body.description)
    .bind(body.visibility.as_deref().unwrap_or("internal"))
    .bind(paths)
    .bind(head)
    .bind(project.as_ref().map(|project| project.api_id))
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    let data = load(&mut tx, id, &actor, project.as_ref(), Access::Read, false)
        .await?
        .json(app, project.as_ref().map(ProjectScope::location))?;
    tokio::fs::rename(staged.path(), destination)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, Json(data)))
}

pub(super) fn repository_lock(repo: &Repo, write: bool) -> WebResult<File> {
    let file = File::open(&repo.path).map_err(|error| {
        if error.kind() == std::io::ErrorKind::NotFound {
            missing()
        } else {
            internal(error)
        }
    })?;
    let result = if write {
        file.try_lock()
    } else {
        file.try_lock_shared()
    };
    result.map_err(|error| match error {
        TryLockError::WouldBlock => WebError(
            StatusCode::SERVICE_UNAVAILABLE,
            "Snippet repository is busy",
        ),
        TryLockError::Error(error) => internal(error),
    })?;
    Ok(file)
}

async fn blob(repo: &Repo, sha: &str, path: &str) -> WebResult<Vec<u8>> {
    repo.read(
        &["cat-file", "blob", &format!("{sha}:{path}")],
        MAX_CONTENT as u64,
    )
    .await
}

async fn edit(
    State(app): State<App>,
    headers: HeaderMap,
    Path(params): Path<Route>,
    global: Option<Extension<GlobalApi>>,
    NestedInput(body): NestedInput<Edit>,
) -> WriteResult<Json<Value>> {
    let route = params.project_path();
    let scope = LookupScope::for_route(route.as_deref(), global.is_some());
    match edit_in(&app, &headers, params.id, scope, body).await {
        Ok(value) => Ok(Json(value)),
        Err(WebError(status @ StatusCode::UNPROCESSABLE_ENTITY, message)) => {
            Err((status, Json(json!({"message":{"error":message}}))).into())
        }
        Err(error) => Err(error.into()),
    }
}

async fn edit_in(
    app: &App,
    headers: &HeaderMap,
    id: i64,
    scope: LookupScope<'_>,
    body: Edit,
) -> WebResult<Value> {
    let (actor, digest) = authenticated_v4(&app.db, headers).await?;
    metadata(
        body.title.as_deref(),
        body.description.as_deref(),
        body.visibility.as_deref(),
    )?;
    let legacy = body.file_name.is_some() || body.content.is_some();
    if body.files.is_some() && legacy {
        return Err(bad_request("Use either files or legacy snippet fields"));
    }
    if body.files.is_none()
        && !legacy
        && body.title.is_none()
        && body.description.is_none()
        && body.visibility.is_none()
    {
        return Err(bad_request("Supply fields to update"));
    }
    let (repo, _project_lock) = mutation_repository(app, &actor, id, scope, Access::Edit).await?;
    let _guard = repository_lock(&repo, true)?;
    let identity = crate::commit_identity::load(&app.db, &actor)
        .await
        .map_err(internal)?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    lock_token(&mut tx, &actor, &digest).await?;
    let project = scope.project(&mut tx, &actor, id).await?;
    let mut snippet = load(
        &mut tx,
        id,
        &actor,
        project.as_ref(),
        Access::Edit,
        scope == LookupScope::GlobalApi,
    )
    .await?;
    if let Some(project) = &project {
        project.writable(&mut tx).await?;
    }
    let changes = body.files.unwrap_or_default();
    if legacy || !changes.is_empty() {
        let mut files = Files::load(&repo, &snippet.head).await?;
        if legacy {
            files.apply_legacy(body.file_name, body.content)?;
        } else {
            files.apply(changes)?;
        }
        let (head, paths) = files.commit(&identity, &repo, Some(&snippet.head)).await?;
        // SQL publishes the new head. This private ref keeps it reachable if
        // the process exits before the next Git upload publishes main.
        repo.read(&["update-ref", PREPARED, &head], 128).await?;
        snippet.head = head;
        snippet.file_paths = paths;
    }
    sqlx::query(
        "UPDATE snippets SET title=coalesce($2,title),description=coalesce($3,description),
         visibility=coalesce($4,visibility),file_paths=$5,head=$6,updated_at=clock_timestamp()
         WHERE id=$1",
    )
    .bind(id)
    .bind(body.title)
    .bind(body.description)
    .bind(body.visibility)
    .bind(snippet.file_paths)
    .bind(snippet.head)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    let data = load(&mut tx, id, &actor, project.as_ref(), Access::Read, false)
        .await?
        .json(app, project.as_ref().map(ProjectScope::location))?;
    tx.commit().await.map_err(internal)?;
    Ok(data)
}

#[derive(Clone, Copy)]
enum Scope {
    Own,
    Public,
    All,
    Project,
}

#[derive(Deserialize)]
struct Filter {
    #[serde(flatten)]
    paging: Pagination,
    created_after: Option<DateTime<Utc>>,
    created_before: Option<DateTime<Utc>>,
}

async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    Extension(scope): Extension<Scope>,
    OriginalUri(uri): OriginalUri,
    Query(filter): Query<Filter>,
) -> WebResult<Response> {
    let actor = authenticated_v4(&app.db, &headers).await?.0;
    list_in(&app, &actor, &uri, filter, scope, None).await
}

async fn list_project(
    State(app): State<App>,
    headers: HeaderMap,
    Path(project): Path<String>,
    OriginalUri(mut uri): OriginalUri,
    Query(mut filter): Query<Filter>,
) -> WebResult<Response> {
    let actor = authenticated_v4(&app.db, &headers).await?.0;
    // CE uses the default size for negatives and caps oversized pages.
    // Leave zero to normal validation and use the effective size in links.
    if let Some(size) = &mut filter.paging.per_page
        && let Ok(requested) = size.parse::<i128>()
        && !(0..=100).contains(&requested)
    {
        *size = if requested < 0 { "20" } else { "100" }.into();
        let mut query = url::form_urlencoded::Serializer::new(String::new());
        for (key, value) in url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes())
        {
            query.append_pair(&key, if key == "per_page" { size } else { &value });
        }
        uri = format!("{}?{}", uri.path(), query.finish())
            .parse()
            .map_err(internal)?;
    }
    list_in(&app, &actor, &uri, filter, Scope::Project, Some(&project)).await
}

async fn list_in(
    app: &App,
    actor: &str,
    uri: &Uri,
    filter: Filter,
    scope: Scope,
    route: Option<&str>,
) -> WebResult<Response> {
    let (page, rows, counts) = page_rows(app, actor, filter, scope, route, None).await?;
    let data = rows
        .iter()
        .map(|row| {
            row.snippet
                .json(app, row.project_api_id.zip(row.project_path.as_deref()))
        })
        .collect::<WebResult<Vec<Value>>>()?;
    page.response(&app.origin, uri, data, counts.total as u64)
}

#[derive(sqlx::FromRow)]
struct Counts {
    total: i64,
    private: i64,
    internal: i64,
    public: i64,
}

async fn page_rows(
    app: &App,
    actor: &str,
    filter: Filter,
    scope: Scope,
    route: Option<&str>,
    visibility: Option<&str>,
) -> WebResult<(super::Page, Vec<ListedSnippet>, Counts)> {
    let page = filter.paging.validate()?;
    let mut tx = snapshot(&app.db).await?;
    let project = ProjectScope::load(&mut tx, actor, route).await?;
    let project_id = project.as_ref().map(|project| project.id);
    let scope = match scope {
        Scope::Own => "own",
        Scope::Public => "public",
        Scope::All => "all",
        Scope::Project => "project",
    };
    let projects_sql = "WITH visible_projects AS (
        SELECT p.id,p.api_id,p.owner||'/'||p.name AS path,
            coalesce(greatest(p.direct_level,p.group_level),0) AS level
        FROM forge_visible_projects($1) p JOIN forge_projects settings ON settings.id=p.id
        WHERE settings.snippets_access_level='enabled'
            OR (settings.snippets_access_level='private'
                AND greatest(p.direct_level,p.group_level)>=10)
    )";
    let filter_sql = "FROM snippets s JOIN accounts a ON a.username=s.owner
        LEFT JOIN visible_projects p ON p.api_id=s.project_id
        WHERE (s.project_id IS NULL OR p.id IS NOT NULL)
        AND ($2::timestamptz IS NULL OR s.created_at >= $2)
        AND ($3::timestamptz IS NULL OR s.created_at <= $3)
        AND (CASE $5::text
            WHEN 'own' THEN s.owner=$1
            WHEN 'public' THEN s.project_id IS NULL AND s.visibility='public'
            WHEN 'all' THEN s.owner=$1 OR s.visibility='public' OR
                (s.visibility='internal' AND forge_can_read_internal($1)) OR p.level>=10
                OR (s.project_id IS NULL AND EXISTS(
                    SELECT FROM accounts WHERE username=$1 AND instance_admin))
            ELSE p.id=$4 AND (s.owner=$1 OR s.visibility='public' OR
                 (s.visibility='internal' AND forge_can_read_internal($1)) OR p.level>=10)
        END)";
    let counts = sqlx::query_as(&format!(
        "{projects_sql} SELECT count(*) AS total,
        count(*) FILTER(WHERE s.visibility='private') AS private,
        count(*) FILTER(WHERE s.visibility='internal') AS internal,
        count(*) FILTER(WHERE s.visibility='public') AS public {filter_sql}"
    ))
    .bind(actor)
    .bind(filter.created_after)
    .bind(filter.created_before)
    .bind(project_id)
    .bind(scope)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    let rows: Vec<ListedSnippet> = sqlx::query_as(&format!(
        "{projects_sql} SELECT s.id,s.repo_id,s.owner,s.title,s.description,s.visibility,
            s.file_paths,s.head,s.created_at,s.updated_at,
            a.api_id AS author_id,coalesce(a.display_name,a.username) AS author_name,
            p.id AS project_id,p.api_id AS project_api_id,p.path AS project_path,p.level AS project_level
        {filter_sql} AND ($6::text IS NULL OR s.visibility::text=$6) ORDER BY s.id DESC LIMIT $7 OFFSET $8"
    ))
    .bind(actor)
    .bind(filter.created_after)
    .bind(filter.created_before)
    .bind(project_id)
    .bind(scope)
    .bind(visibility)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok((page, rows, counts))
}

async fn lookup(
    app: &App,
    actor: &str,
    id: i64,
    scope: LookupScope<'_>,
    access: Access,
) -> WebResult<(Option<ProjectScope>, Snippet)> {
    if scope == LookupScope::Personal {
        let snippet = load(
            &mut *app.db.acquire().await.map_err(internal)?,
            id,
            actor,
            None,
            access,
            false,
        )
        .await?;
        return Ok((None, snippet));
    }
    let mut tx = snapshot(&app.db).await?;
    let project = scope.project(&mut tx, actor, id).await?;
    let snippet = load(
        &mut tx,
        id,
        actor,
        project.as_ref(),
        access,
        scope == LookupScope::GlobalApi,
    )
    .await?;
    tx.commit().await.map_err(internal)?;
    Ok((project, snippet))
}

async fn project_write(
    db: &mut PgConnection,
    actor: &str,
    route: Option<&str>,
) -> WebResult<Option<ProjectScope>> {
    let project = ProjectScope::load(db, actor, route).await?;
    if let Some(project) = &project {
        project.writable(db).await?;
    }
    Ok(project)
}

async fn mutation_repository(
    app: &App,
    actor: &str,
    id: i64,
    scope: LookupScope<'_>,
    access: Access,
) -> WebResult<(Repo, Option<File>)> {
    let (project, snippet) = lookup(app, actor, id, scope, access).await?;
    let project_lock = match (scope, project) {
        (LookupScope::GlobalApi, Some(project)) => {
            Some(super::lifecycle::lock(app, project.id, false).await?)
        }
        _ => None,
    };
    let repo = Repo::authorized(app, actor.to_owned(), snippet.repo_id, Permission::Manage)?;
    Ok((repo, project_lock))
}

async fn remove(
    State(app): State<App>,
    headers: HeaderMap,
    Path(params): Path<Route>,
    global: Option<Extension<GlobalApi>>,
) -> WebResult<StatusCode> {
    let route = params.project_path();
    let scope = LookupScope::for_route(route.as_deref(), global.is_some());
    remove_in(&app, &headers, params.id, scope).await
}

async fn remove_in(
    app: &App,
    headers: &HeaderMap,
    id: i64,
    scope: LookupScope<'_>,
) -> WebResult<StatusCode> {
    let (actor, digest) = authenticated_v4(&app.db, headers).await?;
    let (repo, _project_lock) = mutation_repository(app, &actor, id, scope, Access::Remove).await?;
    let _guard = repository_lock(&repo, true)?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    lock_token(&mut tx, &actor, &digest).await?;
    let project = scope.project(&mut tx, &actor, id).await?;
    let snippet = load(
        &mut tx,
        id,
        &actor,
        project.as_ref(),
        Access::Remove,
        scope == LookupScope::GlobalApi,
    )
    .await?;
    if let Some(project) = &project {
        project.writable(&mut tx).await?;
    }
    require_unmodified_since(headers, snippet.updated_at)?;
    sqlx::query("DELETE FROM snippets WHERE id=$1")
        .bind(id)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    // The committed row owns visibility and backup registration. If interrupted
    // here the directory is unregistered, just like a rolled-back creation.
    if let Err(error) = tokio::fs::remove_dir_all(&repo.path).await
        && error.kind() != std::io::ErrorKind::NotFound
    {
        eprintln!("Snippet {id} storage cleanup: {error}");
    }
    Ok(StatusCode::NO_CONTENT)
}

fn read_error(error: WebError, message: &'static str) -> WebError {
    if error.0 == StatusCode::NOT_FOUND {
        WebError(StatusCode::NOT_FOUND, message)
    } else {
        error
    }
}

async fn show(
    State(app): State<App>,
    headers: HeaderMap,
    Path(params): Path<Route>,
    global: Option<Extension<GlobalApi>>,
) -> WebResult<Json<Value>> {
    let actor = viewer(&app, &headers).await?;
    let route = params.project_path();
    let scope = LookupScope::for_route(route.as_deref(), global.is_some());
    let (project, snippet) = lookup(&app, &actor, params.id, scope, Access::Read)
        .await
        .map_err(|error| read_error(error, "404 Snippet Not Found"))?;
    Ok(Json(snippet.json(
        &app,
        project.as_ref().map(ProjectScope::location),
    )?))
}

async fn user_agent_detail(
    State(app): State<App>,
    headers: HeaderMap,
    Path((project, id)): Path<(String, i64)>,
) -> WebResult<StatusCode> {
    let (admin, mut tx) = super::admin_accounts::admin_actor(&app, &headers)
        .await
        .map_err(super::project_error)?;
    let scope = ProjectScope::load(&mut tx, &admin, Some(&project))
        .await
        .map_err(super::project_error)?;
    load(&mut tx, id, &admin, scope.as_ref(), Access::Read, false)
        .await
        .map_err(|error| read_error(error, "404 Snippet Not Found"))?;
    // As with issues, GitCrab does not collect user-agent details for snippets.
    Err(WebError(
        StatusCode::NOT_FOUND,
        "404 UserAgentDetail Not Found",
    ))
}

async fn raw(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(params): Path<Route>,
    global: Option<Extension<GlobalApi>>,
) -> WebResult<Response> {
    download(&app, &headers, &uri, params, false, global.is_some()).await
}

async fn raw_file(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(params): Path<Route>,
    global: Option<Extension<GlobalApi>>,
) -> WebResult<Response> {
    download(&app, &headers, &uri, params, true, global.is_some()).await
}

async fn download(
    app: &App,
    headers: &HeaderMap,
    uri: &Uri,
    params: Route,
    per_file: bool,
    global: bool,
) -> WebResult<Response> {
    let actor = viewer(app, headers).await?;
    let route = params.project_path();
    let scope = LookupScope::for_route(route.as_deref(), global);
    let api = uri.path().starts_with("/api/v4/");
    let failure = |error, message| {
        if api {
            read_error(error, message)
        } else {
            error
        }
    };
    let snippet = match lookup(app, &actor, params.id, scope, Access::Read).await {
        Err(error) if error.0 == StatusCode::NOT_FOUND && actor.is_empty() && !api => {
            // The raw route only needs its path after sign-in.
            return Ok(crate::sessions::redirect_to_login(
                app,
                &uri.path().parse().map_err(internal)?,
            ));
        }
        result => {
            result
                .map_err(|error| failure(error, "404 Snippet Not Found"))?
                .1
        }
    };
    let file = if per_file {
        Some(
            params
                .reference
                .as_deref()
                .zip(params.path.as_deref())
                .ok_or_else(missing)?,
        )
    } else {
        None
    };
    let repo = Repo::authorized(app, actor, snippet.repo_id, Permission::Read)?;
    let (reference, path) =
        file.unwrap_or(("main", snippet.file_paths.first().ok_or_else(missing)?));
    file_path(path)?;
    let commit = match reference {
        "main" | "HEAD" | MAIN => &snippet.head,
        sha if sha.len() == 40 && sha.bytes().all(|byte| byte.is_ascii_hexdigit()) => {
            let (status, _) = repo
                .run(
                    git(),
                    &["merge-base", "--is-ancestor", sha, &snippet.head],
                    128,
                )
                .await?;
            if !status.success() {
                return Err(failure(missing(), "404 Reference Not Found"));
            }
            sha
        }
        _ => return Err(failure(missing(), "404 Reference Not Found")),
    };
    let bytes = blob(&repo, commit, path)
        .await
        .map_err(|error| failure(error, "404 File Not Found"))?;
    Ok((
        [
            (header::CONTENT_TYPE, "text/plain; charset=utf-8"),
            (header::CONTENT_DISPOSITION, "attachment"),
            (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
            (header::CACHE_CONTROL, "private, no-store"),
        ],
        bytes,
    )
        .into_response())
}

async fn for_git(app: &App, id: i64, actor: &str, project: Option<&str>) -> WebResult<Snippet> {
    lookup(
        app,
        actor,
        id,
        LookupScope::for_route(project, false),
        Access::Read,
    )
    .await
    .map(|(_, snippet)| snippet)
    .map_err(|error| {
        if actor.is_empty() && matches!(error.0, StatusCode::NOT_FOUND | StatusCode::FORBIDDEN) {
            WebError(StatusCode::UNAUTHORIZED, "Credentials required")
        } else {
            error
        }
    })
}

pub(crate) async fn git_read(
    app: &App,
    id: i64,
    actor: &str,
    project: Option<&str>,
) -> WebResult<(Uuid, File)> {
    let snippet = for_git(app, id, actor, project).await?;
    let repo = Repo::for_import(
        snippet.repo_id,
        app.repos.join(format!("{}.git", snippet.repo_id)),
        actor.to_owned(),
    );
    let guard = repository_lock(&repo, false)?;
    let snippet = for_git(app, id, actor, project).await?;
    let current = repo.read(&["rev-parse", "--verify", MAIN], 128).await?;
    if oid(&current)? == snippet.head {
        return Ok((repo.id, guard));
    }
    drop(guard);
    let guard = repository_lock(&repo, true)?;
    let snippet = for_git(app, id, actor, project).await?;
    repo.read(&["update-ref", MAIN, &snippet.head], 128).await?;
    Ok((repo.id, guard))
}
