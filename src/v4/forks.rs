mod web;
use super::{Project, ProjectQuery, bad_request, find, groups, issues, project_page_sql};
use crate::{
    App,
    access::{WebError, WebResult, authenticated_v4, identify_v4, internal, missing},
    project_contribution,
    projects::{creation_namespace, validate_branch, validate_project},
};
use axum::{
    Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, Method, StatusCode, header},
    response::{IntoResponse, Redirect, Response},
    routing::get,
};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::PgConnection;
use std::{fs, path::Path as FsPath};
use uuid::Uuid;
pub(super) use web::settings;

pub(crate) const STAGING: &str = ".forge-fork-staging";

pub(crate) fn browser_routes() -> Router<App> {
    Router::new()
        .route("/{owner}/{project}/-/forks", get(browser_page))
        .route("/{owner}/{project}/-/forks/new", get(browser_page))
        .route(
            "/{owner}/{project}/-/remove_fork",
            axum::routing::post(web::remove_fork),
        )
}

async fn browser_page(
    State(app): State<App>,
    Path((owner, name)): Path<(String, String)>,
    OriginalUri(uri): OriginalUri,
    method: Method,
    headers: HeaderMap,
) -> WebResult<Response> {
    let path = format!("{owner}/{name}");
    let (project, repo) = match super::readable_repository(&app, &headers, &path).await {
        Ok(repository) => repository,
        Err(error) => {
            return crate::web::repository_route_login(&app, &headers, &method, &uri, &path, error)
                .await;
        }
    };
    let new = uri.path().ends_with("/new");
    if new {
        if repo.actor.is_empty() {
            return Ok(crate::sessions::redirect_to_login(&app, &uri));
        }
        super::contribution_project(&app, &repo.actor, &path).await?;
    }
    if repo.commit(None).await?.is_none() {
        return Err(missing());
    }
    if project.owner != owner || project.name != name {
        let suffix = if new { "/new" } else { "" };
        let mut canonical = format!("/{}/{}/-/forks{suffix}", project.owner, project.name);
        if let Some(query) = uri.query() {
            canonical.push('?');
            canonical.push_str(query);
        }
        let mut response = Redirect::temporary(&canonical).into_response();
        response
            .headers_mut()
            .insert(header::CACHE_CONTROL, "no-store".parse().unwrap());
        return Ok(response);
    }
    // Release the source repository permit before reading fork commit titles.
    let actor = repo.actor.clone();
    drop(repo);
    web::render(&app, &headers, &uri, &project, &actor, new).await
}

pub(crate) fn prepared(storage: &FsPath, id: Uuid) -> std::path::PathBuf {
    storage.join(STAGING).join(format!("prepared-{id}"))
}

/// Share the staging area with other writers. Server startup waits for this lock before cleanup.
pub(crate) fn share_staging(storage: &FsPath) -> anyhow::Result<fs::File> {
    use anyhow::Context;

    let stage = storage.join(STAGING);
    fs::create_dir_all(&stage)?;
    let guard = fs::File::open(stage)?;
    guard
        .try_lock_shared()
        .context("server startup is recovering storage; retry import")?;
    Ok(guard)
}

pub(crate) async fn clean_staging(db: &sqlx::PgPool, storage: &FsPath) -> anyhow::Result<()> {
    let root = storage.join(STAGING);
    fs::create_dir_all(&root)?;
    for entry in fs::read_dir(root)? {
        let entry = entry?;
        let name = entry.file_name();
        let name = name.to_string_lossy();
        if !entry.file_type()?.is_dir() {
            continue;
        }
        let remove = if let Some(id) = name
            .strip_prefix("prepared-")
            .and_then(|id| Uuid::parse_str(id).ok())
        {
            // A process may die after parking a complete copy but before its SQL insert commits.
            !sqlx::query_scalar::<_, bool>(
                "SELECT EXISTS(SELECT FROM forge_projects p JOIN project_forks f
                ON f.project_id=p.id WHERE p.id=$1 AND NOT p.ready)",
            )
            .bind(id)
            .fetch_one(db)
            .await?
        } else {
            name.starts_with("copy-") || name.starts_with("compare-") || name.starts_with("review-")
        };
        if remove {
            fs::remove_dir_all(entry.path())?;
        }
    }
    Ok(())
}

#[derive(Deserialize)]
#[serde(untagged)]
enum Namespace {
    Id(i64),
    Path(String),
}

#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Input {
    // The CE client sends the source ID in both the URL and the JSON body.
    id: Option<String>,
    namespace_id: Option<i64>,
    namespace_path: Option<String>,
    namespace: Option<Namespace>,
    name: Option<String>,
    path: Option<String>,
    description: Option<String>,
    visibility: Option<String>,
    branches: Option<String>,
}

fn conflict() -> WebError {
    WebError(StatusCode::CONFLICT, "Project path is already in use")
}

struct Request {
    actor: String,
    credential: [u8; 32],
    parent: Uuid,
    namespace_id: Option<i64>,
    namespace_path: String,
    name: String,
    path: String,
    description: String,
    branch: Option<String>,
    head: String,
}

#[derive(sqlx::FromRow)]
struct Reservation {
    id: Uuid,
    ready: bool,
    matches: bool,
}

impl Request {
    // The same checks run before copying and while publishing. Holding the namespace
    // lock and the account row lock orders publication with transfers and revocations.
    async fn authorize(&self, conn: &mut PgConnection) -> WebResult<String> {
        groups::lock(conn).await?;
        crate::access::lock_token(conn, &self.actor, &self.credential).await?;
        project_contribution::access(conn, &self.actor, self.parent, true)
            .await?
            .ok_or_else(missing)?;
        creation_namespace(conn, &self.actor, self.namespace_id, &self.namespace_path).await
    }

    async fn reservation(
        &self,
        conn: &mut PgConnection,
        owner: &str,
    ) -> WebResult<Option<Reservation>> {
        let row: Option<Reservation> = sqlx::query_as(
            "SELECT p.id,p.ready,coalesce(f.parent_id=$3 AND f.creator=$4 AND f.selected_branch IS NOT DISTINCT FROM $5
              AND coalesce(p.display_name,p.name)=$6 AND p.description=$7,false) AS matches
             FROM forge_projects p LEFT JOIN project_forks f ON f.project_id=p.id WHERE p.owner=$1 AND p.name=$2 FOR UPDATE OF p")
            .bind(owner).bind(&self.path).bind(self.parent).bind(&self.actor).bind(&self.branch)
            .bind(&self.name).bind(&self.description).fetch_optional(conn).await.map_err(internal)?;
        if row.as_ref().is_some_and(|r| !r.matches || r.ready) {
            return Err(conflict());
        }
        Ok(row)
    }

    async fn copy(&self, app: &App) -> WebResult<tempfile::TempDir> {
        let permit = app
            .transfers
            .clone()
            .try_acquire_owned()
            .map_err(|_| WebError(StatusCode::SERVICE_UNAVAILABLE, "Repository is busy"))?;
        let source = app
            .repos
            .join(format!("{}.git", self.parent))
            .canonicalize()
            .map_err(internal)?;
        if let Some(branch) = &self.branch {
            let status = crate::projects::git()
                .arg("--git-dir")
                .arg(&source)
                .args([
                    "show-ref",
                    "--verify",
                    "--quiet",
                    &format!("refs/heads/{branch}"),
                ])
                .status()
                .await
                .map_err(internal)?;
            if !status.success() {
                return Err(missing());
            }
        }
        let stage = tempfile::Builder::new()
            .prefix("copy-")
            .tempdir_in(app.repos.join(STAGING))
            .map_err(internal)?;
        crate::import::copy_refs(&source, stage.path(), &self.head, self.branch.as_deref())
            .await
            .map_err(internal)?;
        // Move the guard into the blocking worker so cancellation cannot remove files under its feet.
        tokio::task::spawn_blocking(move || {
            let _permit = permit;
            crate::lfs::import::copy_fork(&source, stage.path())?;
            Ok::<_, anyhow::Error>(stage)
        })
        .await
        .map_err(internal)?
        .map_err(internal)
    }

    async fn publish(&self, app: &App) -> WebResult<i64> {
        let mut tx = app.db.begin().await.map_err(internal)?;
        let owner = self.authorize(&mut tx).await?;
        let pending = self.reservation(&mut tx, &owner).await?;
        tx.commit().await.map_err(internal)?;
        let existing = match &pending {
            Some(row) => {
                app.repos
                    .join(format!("{}.git", row.id))
                    .try_exists()
                    .map_err(internal)?
                    || prepared(&app.repos, row.id)
                        .try_exists()
                        .map_err(internal)?
            }
            None => false,
        };
        let stage = if existing {
            None
        } else {
            Some(self.copy(app).await?)
        };
        let mut tx = app.db.begin().await.map_err(internal)?;
        let owner = self.authorize(&mut tx).await?;
        let id = match self.reservation(&mut tx, &owner).await? {
            Some(r) => r.id,
            None => {
                crate::v4::admin_accounts::require_project_creation(&mut tx, &owner, None).await?;
                let inherited = sqlx::query_scalar(
                    "SELECT shared_runners_enabled FROM forge_projects WHERE id=$1",
                )
                .bind(self.parent)
                .fetch_one(&mut *tx)
                .await
                .map_err(internal)?;
                let shared =
                    groups::shared_runners::for_new_project(&mut tx, &owner, Some(inherited))
                        .await?;
                let id = Uuid::new_v4();
                sqlx::query("INSERT INTO forge_projects(id,owner,name,display_name,description,default_branch,shared_runners_enabled) VALUES($1,$2,$3,$4,$5,$6,$7)")
                    .bind(id).bind(&owner).bind(&self.path).bind(&self.name).bind(&self.description).bind(&self.head).bind(shared)
                    .execute(&mut *tx).await.map_err(groups::route_error)?;
                sqlx::query("INSERT INTO project_forks(project_id,parent_id,creator,selected_branch) VALUES($1,$2,$3,$4)")
                    .bind(id).bind(self.parent).bind(&self.actor).bind(&self.branch).execute(&mut *tx).await.map_err(internal)?;
                id
            }
        };
        let destination = app.repos.join(format!("{id}.git"));
        let parked = prepared(&app.repos, id);
        if !destination.try_exists().map_err(internal)? && !parked.try_exists().map_err(internal)? {
            let staged = stage
                .as_ref()
                .ok_or_else(|| internal("missing staged fork"))?;
            fs::rename(staged.path(), &parked).map_err(internal)?;
            fs::File::open(app.repos.join(STAGING))
                .and_then(|dir| dir.sync_all())
                .map_err(internal)?;
        }
        // The committed receipt owns this exact snapshot. A retry can use the
        // parked or final location even if the source branch moved or was deleted.
        tx.commit().await.map_err(internal)?;
        let mut tx = app.db.begin().await.map_err(internal)?;
        let owner = self.authorize(&mut tx).await?;
        if self
            .reservation(&mut tx, &owner)
            .await?
            .is_none_or(|row| row.id != id)
        {
            return Err(conflict());
        }
        if !destination.try_exists().map_err(internal)? {
            fs::rename(&parked, &destination).map_err(internal)?;
        }
        fs::File::open(&*app.repos)
            .and_then(|dir| dir.sync_all())
            .map_err(internal)?;
        let number =
            sqlx::query_scalar("UPDATE forge_projects SET ready=true WHERE id=$1 RETURNING api_id")
                .bind(id)
                .fetch_one(&mut *tx)
                .await
                .map_err(internal)?;
        tx.commit().await.map_err(internal)?;
        Ok(number)
    }
}

pub(super) async fn create(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    Query(query): Query<Input>,
    body: Option<Json<Input>>,
) -> WebResult<(StatusCode, Json<Value>)> {
    let (actor, credential) = authenticated_v4(&app.db, &headers).await?;
    let source = super::contribution_project(&app, &actor, &id).await?;
    for supplied in [
        query.id.as_deref(),
        body.as_ref().and_then(|input| input.id.as_deref()),
    ]
    .into_iter()
    .flatten()
    {
        if supplied != id && supplied.parse::<i64>().ok() != Some(source.api_id) {
            return Err(bad_request("Source project does not match the URL"));
        }
    }
    let input = match body {
        None => query,
        Some(Json(body)) => Input {
            id: body.id,
            namespace_id: body.namespace_id.or(query.namespace_id),
            namespace_path: body.namespace_path.or(query.namespace_path),
            namespace: body.namespace.or(query.namespace),
            name: body.name.or(query.name),
            path: body.path.or(query.path),
            description: body.description.or(query.description),
            visibility: body.visibility.or(query.visibility),
            branches: body.branches.or(query.branches),
        },
    };
    if input
        .visibility
        .as_deref()
        .is_some_and(|v| !matches!(v, "private" | "internal" | "public"))
    {
        return Err(bad_request("Invalid visibility"));
    }
    let (namespace_id, namespace_path) =
        match (input.namespace_id, input.namespace_path, input.namespace) {
            (Some(n), None, None) | (None, None, Some(Namespace::Id(n))) => {
                (Some(n), String::new())
            }
            (None, Some(s), None) => (None, s),
            (None, None, Some(Namespace::Path(s))) => (s.parse().ok(), s),
            (None, None, None) => (None, actor.clone()),
            _ => return Err(bad_request("Supply one destination namespace")),
        };
    let branch = input.branches.filter(|s| !s.is_empty());
    if let Some(b) = &branch {
        validate_branch(b).await?;
    }
    let request = Request {
        parent: source.id,
        credential,
        namespace_id,
        namespace_path,
        name: input.name.unwrap_or(source.display_name),
        path: input.path.unwrap_or(source.name),
        description: input.description.unwrap_or(source.description),
        head: branch.clone().unwrap_or(source.default_branch),
        branch,
        actor,
    };
    validate_project(&request.path, &request.name, &request.description)?;
    let number = request.publish(&app).await?;
    let project = find(&app, &request.actor, &number.to_string()).await?;
    Ok((
        StatusCode::CREATED,
        Json(detail(&app, &request.actor, &project).await?),
    ))
}

pub(super) async fn detail(app: &App, actor: &str, project: &Project) -> WebResult<Value> {
    let mut value = super::project_summary::full(app, actor, project).await?;
    let parent: Option<(i64, String, String, String, bool)> = sqlx::query_as(
        "SELECT p.api_id,p.owner,p.name,coalesce(p.display_name,p.name),f.copied_repository
         FROM project_forks f JOIN forge_projects p ON p.id=f.parent_id AND p.ready
         LEFT JOIN project_access a ON a.id=p.id AND a.actor=$2
         WHERE f.project_id=$1 AND (p.visibility='public' OR a.id IS NOT NULL)",
    )
    .bind(project.id)
    .bind(actor)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?;
    if let Some((id, owner, path, name, copied)) = parent {
        // A link alone must not overwrite an existing import on the full project.
        if actor.is_empty() {
            value["import_status"] = json!(if copied { "finished" } else { "none" });
        }
        let full = format!("{owner}/{path}");
        value["forked_from_project"] = json!({"id":id,"name":name,"path":path,"path_with_namespace":full,"web_url":format!("{}{full}",app.origin)});
    }
    Ok(value)
}

/// Both ends must still be readable. Following only parent links costs at most
/// the sum of their ancestry depths, even for networks with many siblings.
pub(super) async fn comparison_member(
    app: &App,
    project: Uuid,
    actor: &str,
    number: i64,
) -> WebResult<Uuid> {
    sqlx::query_scalar(
        "SELECT target.id FROM forge_projects target JOIN forge_projects src ON src.id=$2
         WHERE target.api_id=$3 AND target.id<>src.id
           AND forge_repository_code_readable(src.id,$1)
           AND forge_repository_code_readable(target.id,$1)
           AND forge_same_fork_network(src.id,target.id)",
    )
    .bind(actor)
    .bind(project)
    .bind(number)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?
    .ok_or_else(|| bad_request("Choose an accessible project in the same fork network"))
}

pub(super) async fn list(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Query(q): Query<ProjectQuery>,
) -> WebResult<Response> {
    let actor = super::viewer(&app, &headers).await?;
    let page = q.pagination.validate()?;
    let sort = q.order()?;
    let search = q.search.as_deref().unwrap_or("");
    let mut tx = app.db.begin().await.map_err(internal)?;
    sqlx::query("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    let parent =
        super::find_from_connection(&mut *tx, &actor, &id, super::VISIBLE_PROJECTS).await?;
    let filter = "FROM forge_visible_projects($1) p JOIN project_forks f ON f.project_id=p.id WHERE f.parent_id=$2
        AND (NOT $3 OR p.role='owner') AND ($4='' OR strpos(lower(p.name),lower($4))>0 OR strpos(lower(p.display_name),lower($4))>0)";
    let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) {filter}"))
        .bind(&actor)
        .bind(parent.id)
        .bind(q.owned)
        .bind(search)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let rows: Vec<Project> = sqlx::query_as(&project_page_sql(filter, sort, "LIMIT $5 OFFSET $6"))
        .bind(&actor)
        .bind(parent.id)
        .bind(q.owned)
        .bind(search)
        .bind(i64::from(page.size))
        .bind(page.offset() as i64)
        .fetch_all(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    page.response(
        &app.origin,
        &uri,
        super::project_summary::page(&app, &actor, &rows, q.simple || actor.is_empty()).await?,
        total as u64,
    )
}

async fn owned_namespace(conn: &mut PgConnection, project: Uuid, actor: &str) -> WebResult<i64> {
    let (role, namespace): (String, i64) =
        sqlx::query_as("SELECT role,namespace_id FROM project_access WHERE actor=$1 AND id=$2")
            .bind(actor)
            .bind(project)
            .fetch_optional(conn)
            .await
            .map_err(internal)?
            .ok_or_else(missing)?;
    if role != "owner" {
        return Err(issues::forbidden());
    }
    Ok(namespace)
}

pub(crate) async fn check_links(
    conn: &mut PgConnection,
    children: &[Uuid],
    parents: &[Uuid],
    actor: &str,
) -> WebResult<()> {
    use std::collections::{HashMap, HashSet};
    if children.is_empty() {
        return Ok(());
    }
    let rows:Vec<(Uuid,String,i64)>=sqlx::query_as(
        "SELECT id,role,namespace_id FROM project_access WHERE actor=$1 AND (id=ANY($2) OR id=ANY($3))")
        .bind(actor).bind(children).bind(parents).fetch_all(&mut *conn).await.map_err(internal)?;
    let grants: HashMap<_, _> = rows
        .into_iter()
        .map(|(id, role, ns)| (id, (role, ns)))
        .collect();
    let mut namespaces = HashSet::new();
    for child in children {
        let (role, ns) = grants.get(child).ok_or_else(missing)?;
        if role != "owner" {
            return Err(issues::forbidden());
        }
        namespaces.insert(*ns);
    }
    let namespaces: Vec<_> = namespaces.into_iter().collect();
    let permitted = crate::projects::creation_permissions(conn, actor, &namespaces).await?;
    for ns in namespaces {
        if !permitted.get(&ns).copied().ok_or_else(missing)? {
            return Err(WebError(
                StatusCode::FORBIDDEN,
                "Project creation is restricted in this group",
            ));
        }
    }
    if parents.iter().any(|id| !grants.contains_key(id)) {
        return Err(missing());
    }
    Ok(())
}

// The caller holds groups::lock for the whole graph update.
async fn insert_link(
    conn: &mut PgConnection,
    child: Uuid,
    parent: Uuid,
    actor: &str,
) -> WebResult<u64> {
    let cycle: bool = sqlx::query_scalar(
        "WITH RECURSIVE ancestors(id) AS (VALUES($1::uuid)
        UNION SELECT f.parent_id FROM project_forks f JOIN ancestors a ON a.id=f.project_id)
        SELECT EXISTS(SELECT FROM ancestors WHERE id=$2)",
    )
    .bind(parent)
    .bind(child)
    .fetch_one(&mut *conn)
    .await
    .map_err(internal)?;
    if cycle {
        return Err(bad_request("The link would create a cycle"));
    }
    let linked = sqlx::query(
        "INSERT INTO project_forks(project_id,parent_id,creator,copied_repository)
        VALUES($1,$2,$3,false) ON CONFLICT(project_id) DO NOTHING",
    )
    .bind(child)
    .bind(parent)
    .bind(actor)
    .execute(&mut *conn)
    .await
    .map_err(internal)?
    .rows_affected();
    Ok(linked)
}

pub(super) async fn link(
    State(app): State<App>,
    Path((child, parent)): Path<(String, String)>,
    headers: HeaderMap,
) -> WebResult<(StatusCode, Json<Value>)> {
    let actor = identify_v4(&app.db, &headers).await?;
    let child = find(&app, &actor, &child).await?;
    let parent = find(&app, &actor, &parent).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock(&mut tx).await?;
    if child.id == parent.id {
        return Err(bad_request("A project cannot fork itself"));
    }
    check_links(&mut tx, &[child.id], &[parent.id], &actor).await?;
    let linked = insert_link(&mut tx, child.id, parent.id, &actor).await?;
    if linked == 0 {
        return Err(WebError(
            StatusCode::CONFLICT,
            "Project already has an upstream",
        ));
    }
    tx.commit().await.map_err(internal)?;
    let project = find(&app, &actor, &child.api_id.to_string()).await?;
    Ok((
        StatusCode::CREATED,
        Json(detail(&app, &actor, &project).await?),
    ))
}

pub(super) async fn unlink(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
) -> WebResult<StatusCode> {
    let actor = identify_v4(&app.db, &headers).await?;
    let project = find(&app, &actor, &id).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock(&mut tx).await?;
    owned_namespace(&mut tx, project.id, &actor).await?;
    let detached:Vec<Uuid> = sqlx::query_scalar("DELETE FROM project_forks f USING forge_projects p WHERE p.id=f.project_id AND p.ready AND (f.project_id=$1 OR f.parent_id=$1) RETURNING f.project_id")
        .bind(project.id).fetch_all(&mut *tx).await.map_err(internal)?;
    if !detached.is_empty() {
        sqlx::query("WITH RECURSIVE affected(id) AS (SELECT unnest($1::uuid[]) UNION
             SELECT f.project_id FROM project_forks f JOIN affected a ON f.parent_id=a.id)
             UPDATE review_sources s SET detached=true FROM reviews r WHERE r.id=s.review_id AND NOT s.detached
             AND (s.source_project_id IN(SELECT id FROM affected) OR r.project_id IN(SELECT id FROM affected))
             AND NOT forge_same_fork_network(s.source_project_id,r.project_id)")
            .bind(&detached).execute(&mut *tx).await.map_err(internal)?;
    }
    tx.commit().await.map_err(internal)?;
    Ok(if detached.is_empty() {
        StatusCode::NOT_MODIFIED
    } else {
        StatusCode::NO_CONTENT
    })
}
